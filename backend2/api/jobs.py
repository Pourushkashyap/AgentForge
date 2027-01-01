"""Job manager: runs the graph, the live preview and chat revisions."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from api.preview import PreviewManager
from workflow.state import resolve_options

logger = logging.getLogger("agentforge.jobs")

JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")
MAX_EVENTS = 1000
MAX_CHAT = 200
TERMINAL = ("completed", "completed_with_warnings", "failed")

# UI progress steps -> graph nodes (preview steps come from the preview state)
STEPS = [
    ("planning", "Planning", ["research", "master_plan", "frontend_plan"]),
    ("generating", "Generating Files",
     ["frontend_build", "api_analysis", "backend_plan", "backend_build"]),
    ("validating", "Validating & Debugging", ["validate", "debug", "finalize"]),
    ("installing", "Installing Dependencies", None),
    ("preview", "Launching Preview", None),
]
NODE_ORDER = ["research", "master_plan", "frontend_plan", "frontend_build",
              "api_analysis", "backend_plan", "backend_build", "validate",
              "debug", "finalize", "fail"]


def compute_steps(job: dict[str, Any]) -> list[dict[str, str]]:
    status, current = job.get("status") or "failed", job.get("current_node")
    if current == "fail":  # the fail node hides where the build actually stopped
        current = next((e["node"] for e in reversed(job.get("events", []))
                        if e.get("node") in NODE_ORDER and e["node"] != "fail"), current)
    preview = (job.get("preview") or {}).get("status")
    failed = status == "failed"
    index = NODE_ORDER.index(current) if current in NODE_ORDER else -1
    steps = []
    for key, label, nodes in STEPS:
        if nodes is not None:
            positions = [NODE_ORDER.index(n) for n in nodes]
            if status in ("completed", "completed_with_warnings") or index > max(positions):
                state = "done"
            elif current in nodes or (index == -1 and key == "planning" and status == "running"):
                state = "failed" if failed else "active"
            elif failed and current == "fail" and key == "validating":
                state = "failed"
            else:
                state = "pending"
        elif key == "installing":
            state = {"installing": "active", "starting": "done", "ready": "done",
                     "failed": "failed"}.get(preview, "pending")
        else:  # preview
            state = {"starting": "active", "ready": "done",
                     "failed": "failed"}.get(preview, "pending")
        steps.append({"key": key, "label": label, "status": state})
    return steps


class JobManager:
    def __init__(
        self,
        output_root: str | Path = "generated_projects_api",
        workers: int | None = None,
        runner: Callable[..., Any] | None = None,
        preview: PreviewManager | None = None,
        reviser: Callable[..., Any] | None = None,
        redis_service: Any | None = None,
    ):
        self.output_root = Path(output_root).resolve()
        self.output_root.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, dict[str, Any]] = {}
        self._idempotency: dict[str, str] = {}  # client key -> job_id
        # Persistent-history status for /health (set by attach_supabase).
        self.supabase_status: dict[str, Any] = {
            "state": "local-only", "host": None, "error": None, "jobs": 0}
        self._lock = threading.RLock()
        try:
            from core.redis_client import get_redis_service
            self.redis = redis_service or get_redis_service()
        except Exception:  # Redis is an accelerator, never a hard dependency
            self.redis = None
        workers = workers or int(os.getenv("PIPELINE_WORKERS", "1"))
        self._pool = ThreadPoolExecutor(max_workers=max(1, workers))
        self._chat_pool = ThreadPoolExecutor(max_workers=2)
        self._runner = runner  # async (requirements, output_dir, options, on_event) -> state
        self._reviser = reviser  # async (frontend_dir, backend_dir, message, history) -> dict
        self.preview = preview or PreviewManager(
            notify=self._notify, on_change=self._preview_changed)
        self._load_saved()

    # ---- persistence ------------------------------------------------------
    def _job_file(self, job_id: str) -> Path:
        return self.output_root / job_id / "job.json"

    def _save(self, job: dict[str, Any]) -> None:
        """Atomic, locked snapshot write (tempfile + os.replace).

        A crash mid-write can no longer truncate job.json and silently
        erase the project from history on the next load.
        """
        path = self._job_file(job["id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            snapshot = json.loads(json.dumps(job, default=str))
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".job.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(snapshot, fh, indent=2, default=str)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _load_saved(self) -> None:
        for path in self.output_root.glob("*/job.json"):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not JOB_ID_RE.match(str(job.get("id", ""))):
                continue
            if job.get("status") in ("queued", "running"):
                job["status"] = "failed"
                job["error"] = "Server restarted while the job was running."
            job["preview"] = None  # processes do not survive a restart
            job["revising"] = False
            # Backfill anything legacy/corrupt files may be missing so
            # public()/list() can never KeyError on history.
            job.setdefault("chat", [])
            job.setdefault("events", [])
            job.setdefault("requirements", "")
            job.setdefault("options", {})
            job.setdefault("created_at", 0.0)
            job.setdefault("finished_at", None)
            job.setdefault("current_node", None)
            job.setdefault("error", None)
            job.setdefault("result", None)
            job.setdefault("stages", [])
            self._jobs[job["id"]] = job
            key = job.get("idempotency_key")
            if isinstance(key, str) and key:
                self._idempotency[key] = job["id"]

    # ---- events -----------------------------------------------------------
    def _notify(self, job_id: str, node: str, message: str, level: str = "info") -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        with self._lock:
            if len(job["events"]) < MAX_EVENTS:
                job["events"].append({"ts": time.time(), "node": node,
                                      "level": level, "message": message})

    def _preview_changed(self, job_id: str, state: dict[str, Any]) -> None:
        job = self._jobs.get(job_id)
        if job is not None:
            job["preview"] = state

    # ---- public API -------------------------------------------------------
    def submit(self, requirements: str, options: dict[str, Any],
               idempotency_key: str | None = None) -> dict[str, Any]:
        """Create a job, or return the existing one for a repeated key.

        The idempotency key lets the frontend safely retry a create whose
        response was lost (network drop, deploy restart) without spawning
        a duplicate project.
        """
        with self._lock:
            if idempotency_key and idempotency_key in self._idempotency:
                existing = self._jobs.get(self._idempotency[idempotency_key])
                if existing is not None:
                    data = self.public(existing)
                    data["idempotent_replay"] = True
                    return data
            job_id = uuid.uuid4().hex[:12]
            while job_id in self._jobs:  # 48-bit ids: never overwrite silently
                job_id = uuid.uuid4().hex[:12]
            job = {
                "id": job_id, "project_id": job_id, "status": "queued",
                "requirements": requirements,
                "options": options, "created_at": time.time(), "finished_at": None,
                "current_node": None, "error": None, "result": None, "events": [],
                "preview": None, "chat": [], "revising": False, "stages": [],
                "idempotency_key": idempotency_key,
            }
            self._jobs[job_id] = job
            if idempotency_key:
                self._idempotency[idempotency_key] = job_id
        if self.redis is not None:
            self.redis.claim_idempotency(idempotency_key, job_id) if idempotency_key else None
            self.redis.set_job_state(job_id, {"status": "queued", "project_id": job_id})
        self._save(job)
        self._pool.submit(self._run, job_id)
        return self.public(job)

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j["created_at"], reverse=True)
        return [self.public(j, with_events=False) for j in jobs]

    def project_root(self, job_id: str) -> Path | None:
        job = self.get(job_id)
        root = ((job or {}).get("result") or {}).get("project_root")
        if not root:
            return None
        path = Path(root).resolve()
        if self.output_root in path.parents and path.is_dir():
            return path
        return None

    def project_dirs(self, job_id: str) -> tuple[Path, Path] | None:
        """(backend_dir, frontend_dir) for a finished job, inside the output root."""
        result = (self.get(job_id) or {}).get("result") or {}
        try:
            backend, frontend = Path(result["backend_dir"]), Path(result["frontend_dir"])
        except KeyError:
            return None
        for path in (backend, frontend):
            if self.output_root not in path.resolve().parents or not path.is_dir():
                return None
        return backend.resolve(), frontend.resolve()

    @staticmethod
    def public(job: dict[str, Any], with_events: bool = True) -> dict[str, Any]:
        hidden = ("events", "requirements", "chat", "idempotency_key")
        data = {k: v for k, v in job.items() if k not in hidden}
        # One logical project = one stable identity, whatever the payload says.
        data["project_id"] = job.get("project_id") or job.get("id")
        data["id"] = job.get("id")
        data["requirements_preview"] = str(job.get("requirements") or "")[:200]
        data["event_count"] = len(job.get("events") or [])
        data["steps"] = compute_steps(job)
        data["chat_count"] = len(job.get("chat", []))
        if with_events:
            data["events"] = [
                dict(e, index=i) for i, e in enumerate(job.get("events") or [])
            ][-50:]
        return data

    def events_after(self, job_id: str, after: int) -> list[dict[str, Any]] | None:
        job = self.get(job_id)
        if job is None:
            return None
        return [dict(e, index=i) for i, e in enumerate(job["events"]) if i >= after]

    # ---- resume -----------------------------------------------------------
    def resume(self, job_id: str) -> str:
        """Continue a failed build from its last checkpoint.
        Returns: ok | not_found | not_failed | no_checkpoint | locked

        The status check and transition happen atomically under the lock, so
        simultaneous Resume clicks queue exactly one run. A distributed
        Redis lock (when configured) is claimed in _run as a second guard.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return "not_found"
            if job.get("status") != "failed":
                return "not_failed"
            if not (self.output_root / job_id / "checkpoint.json").is_file():
                return "no_checkpoint"
            job.update(status="queued", error=None, finished_at=None)
        if self.redis is not None:
            self.redis.set_job_state(job_id, {"status": "queued", "resuming": True})
        try:
            node = json.loads((self.output_root / job_id / "checkpoint.json")
                              .read_text(encoding="utf-8")).get("resume_node", "?")
        except (OSError, ValueError):
            node = "?"
        self._notify(job_id, "resume", f"Resuming from '{node}' (saved files are reused)")
        self._save(job)
        self._pool.submit(self._run, job_id, True)
        return "ok"

    # ---- delete -------------------------------------------------------------
    def delete(self, job_id: str) -> tuple[str, str]:
        """Permanently delete one project: memory, disk and (if wired) Supabase.

        Returns (code, detail): ok | not_found | busy | remote_failed.
        Remote rows are deleted FIRST; if that fails nothing else changes,
        so the deletion is safely retryable. Local identity files
        (job.json/checkpoint/generation state) are removed before the
        directory tree so a partial filesystem failure can never resurrect
        the project on the next restart. Unrelated projects are untouched.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return "not_found", "Project not found."
            if job.get("status") in ("queued", "running") or job.get("revising"):
                return "busy", ("This project is still being built or updated. "
                                "Wait for it to finish, then delete it.")
        # Stop any live preview (also cancels an in-flight boot).
        try:
            self.preview.stop(job_id)
        except Exception:
            logger.exception("preview stop failed while deleting %s", job_id)

        delete_remote = getattr(self, "delete_remote", None)
        if delete_remote is not None:
            try:
                delete_remote(job_id)
            except Exception as exc:
                logger.warning("Remote delete failed for %s: %s", job_id, exc)
                return "remote_failed", (
                    "The project could not be deleted from the database "
                    f"({str(exc)[:200]}). Nothing was deleted; try again.")

        with self._lock:
            self._jobs.pop(job_id, None)
            for key in [k for k, v in self._idempotency.items() if v == job_id]:
                del self._idempotency[key]

        if self.redis is not None:
            try:
                self.redis.delete_project_state(job_id)
            except Exception:
                pass

        job_dir = self.output_root / job_id
        if job_dir.resolve().parent == self.output_root and job_dir.is_dir():
            for name in ("job.json", "checkpoint.json", "generation_state.json"):
                try:
                    (job_dir / name).unlink(missing_ok=True)
                except OSError:
                    logger.exception("could not remove %s for deleted %s", name, job_id)
            try:
                shutil.rmtree(job_dir)
            except OSError:
                # Identity files are already gone, so this cannot resurrect
                # as a listed project; leftover files are inert orphans.
                logger.exception("partial filesystem cleanup for deleted %s", job_id)
        return "ok", ""

    # ---- preview ----------------------------------------------------------
    def start_preview(self, job_id: str) -> dict[str, Any] | None:
        dirs = self.project_dirs(job_id)
        if dirs is None:
            return None
        return self.preview.start(job_id, *dirs)

    # ---- chat (human in the loop) ----------------------------------------
    def chat_history(self, job_id: str) -> list[dict[str, Any]] | None:
        """Saved conversation in chronological order, duplicates removed
        by message id (restore/merge paths must never double-render)."""
        job = self.get(job_id)
        if job is None:
            return None
        seen: set[str] = set()
        history = []
        for message in job.get("chat") or []:
            mid = message.get("id")
            if mid is not None:
                if mid in seen:
                    continue
                seen.add(mid)
            history.append(message)
        return history

    def submit_chat(self, job_id: str, message: str) -> tuple[str, dict[str, Any] | None]:
        """Returns (code, turn). code: ok | not_found | not_ready | busy."""
        job = self.get(job_id)
        if job is None:
            return "not_found", None
        if self.project_dirs(job_id) is None or job["status"] not in (
                "completed", "completed_with_warnings"):
            return "not_ready", None
        with self._lock:
            if job["revising"] or len(job["chat"]) >= MAX_CHAT:
                return "busy", None
            job["revising"] = True
            turn_id = len(job["chat"]) // 2 + 1
            user = {"id": f"u{turn_id}", "role": "user", "content": message,
                    "ts": time.time()}
            reply = {"id": f"a{turn_id}", "role": "assistant", "content": "",
                     "status": "working", "changed": [], "ts": time.time()}
            job["chat"] += [user, reply]
        self._chat_pool.submit(self._revise, job_id, reply)
        return "ok", dict(reply)

    def _revise(self, job_id: str, reply: dict[str, Any]) -> None:
        job = self._jobs[job_id]
        backend, frontend = self.project_dirs(job_id)
        self._notify(job_id, "chat", "Applying your change", "info")
        try:
            reviser = self._reviser
            if reviser is None:
                from workflow.revise import revise_project as reviser
            history = [t for t in job["chat"][:-2]]
            result = asyncio.run(reviser(frontend, backend, job["chat"][-2]["content"], history))
        except Exception as exc:
            result = {"ok": False, "error": f"Unexpected error: {exc}", "changed": []}

        with self._lock:
            if result.get("ok"):
                reply["status"] = "done"
                reply["content"] = result.get("summary", "Done.")
                reply["changed"] = result.get("changed", [])
            else:
                reply["status"] = "failed"
                reply["content"] = result.get("error", "The change could not be applied.")
            reply["ts"] = time.time()
            job["revising"] = False
        if result.get("ok") and any(c.startswith("backend/") for c in result.get("changed", [])):
            try:
                self.preview.restart_backend(job_id)
            except Exception:
                pass
        self._notify(job_id, "chat", "Change applied" if result.get("ok") else "Change rejected",
                     "info" if result.get("ok") else "warning")
        self._save(job)

    # ---- worker -----------------------------------------------------------
    def _public_error(self, message: str | None) -> str | None:
        if not message:
            return message
        return str(message).replace(str(self.output_root), "<workspace>")[:1000]

    def _run(self, job_id: str, resume: bool = False) -> None:
        job = self._jobs[job_id]

        # Distributed lock: two servers/workers must never run the same job.
        lock_token = None
        stop_hb = threading.Event()
        if self.redis is not None and self.redis.enabled:
            lock_token = self.redis.acquire_lock(f"job:{job_id}", ttl=300)
            if not lock_token:
                self._notify(job_id, "resume",
                             "Another worker is already running this project; duplicate run skipped.",
                             "warning")
                return

            def _heartbeat() -> None:
                while not stop_hb.wait(100):
                    self.redis.extend_lock(f"job:{job_id}", lock_token, ttl=300)

            threading.Thread(target=_heartbeat, daemon=True).start()

        last_node: list[str | None] = [None]

        def on_event(event: dict[str, Any]) -> None:
            with self._lock:
                if len(job["events"]) < MAX_EVENTS:
                    job["events"].append(event)
                job["current_node"] = event.get("node")
            if self.redis is not None and event.get("node") != last_node[0]:
                last_node[0] = event.get("node")
                self.redis.set_job_state(job_id, {
                    "status": "running", "current_node": event.get("node"),
                    "project_id": job_id})

        with self._lock:
            job["status"] = "running"
        if self.redis is not None:
            self.redis.set_job_state(job_id, {"status": "running",
                                              "current_node": job.get("current_node"),
                                              "project_id": job_id})
        try:
            runner = self._runner
            if runner is None:
                from workflow.checkpoint import run_checkpointed as runner
            extra = {"resume": True} if resume else {}
            final = asyncio.run(runner(
                requirements=job["requirements"],
                output_dir=str(self.output_root / job_id),
                options=job["options"],
                on_event=on_event,
                **extra,
            ))
            job["error"] = self._public_error(final.get("error"))
            if final.get("stages"):
                job["stages"] = final["stages"]
            job["result"] = final.get("result")
            if final.get("status", "failed") == "failed" and not job["result"]:
                job["result"] = {
                    "issues": final.get("issues") or [],
                    "fixes": final.get("fixes") or [],
                    "project_root": final.get("project_root"),
                }
            job["status"] = final.get("status", "failed")
            
            # Preserve the actual failed stage instead of exposing "fail".
            if job["status"] == "failed" and job.get("current_node") == "fail":
                previous_node = next(
                    (
                        event.get("node")
                        for event in reversed(job.get("events", []))
                        if event.get("node") in NODE_ORDER
                        and event.get("node") != "fail"
                    ),
                    None,
                )

                if previous_node:
                    job["current_node"] = previous_node
        except Exception as exc:
            job["status"] = "failed"
            job["error"] = self._public_error(f"Build failed: {exc}")
            self._notify(job_id, "fail", f"Build failed: {exc}", "error")
        finally:
            job["finished_at"] = time.time()
            stop_hb.set()
            if self.redis is not None:
                self.redis.set_job_state(job_id, {
                    "status": job["status"], "current_node": job.get("current_node"),
                    "error": job.get("error"), "project_id": job_id})
                if lock_token:
                    self.redis.release_lock(f"job:{job_id}", lock_token)
            self._save(job)

        if (job["status"] in ("completed", "completed_with_warnings")
                and resolve_options(job["options"])["auto_preview"]):
            try:
                self.start_preview(job_id)
            except Exception as exc:
                self._notify(job_id, "preview", f"Preview could not start: {exc}", "error")