"""Keep project history and source files in Supabase.

Render's free disk is wiped on every restart, so the job list and each
project's source (zipped, without node_modules) are mirrored to Supabase.
On startup the history is loaded back; a project's files are restored from
Supabase the first time they are needed (download, file view, chat).

Setup: run the SQL in README_SUPABASE.md, then set SUPABASE_URL and
SUPABASE_SERVICE_KEY. The service key is a server secret: never put it in the
frontend. Everything here is best effort: if Supabase is down, the app keeps
working with its local files.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

logger = logging.getLogger("agentforge.persistence")

SKIP_DIRS = {"node_modules", "dist", ".git", "__pycache__", ".venv", "venv"}
SKIP_FILES = {".env", "preview.log"}
MAX_ZIP_BYTES = 8 * 1024 * 1024
MAX_REMOTE_EVENTS = 300
LIST_LIMIT = 200
TIMEOUT = 20


def normalize_supabase_url(raw: str) -> str | None:
    """Return a clean ``scheme://host`` base or None if unusable.

    Tolerates the common paste mistakes behind Render's
    'Name or service not known' DNS failures: surrounding quotes/space,
    a missing scheme, a trailing slash, or a URL already ending in
    ``/rest/v1``. Only the hostname is ever logged by callers.
    """
    value = (raw or "").strip().strip('"').strip("'").strip()
    if not value or " " in value or '"' in value or "'" in value:
        return None
    if "://" not in value:
        value = "https://" + value
    try:
        parsed = urllib.parse.urlparse(value)
    except ValueError:
        return None
    host = parsed.hostname or ""
    if not host or "." not in host:
        return None
    scheme = parsed.scheme if parsed.scheme in ("http", "https") else "https"
    return f"{scheme}://{host}"


class SupabaseStore:
    """Tiny client for Supabase's REST API (PostgREST), standard library only."""

    def __init__(self, url: str, key: str):
        normalized = normalize_supabase_url(url)
        if normalized is None:
            raise ValueError("Malformed SUPABASE_URL (check the Project URL in server env)")
        self.base = normalized + "/rest/v1"
        self.key = (key or "").strip().strip('"').strip("'")

    def _request(self, method: str, table: str, query: dict[str, str] | None = None,
                 body: Any = None, upsert: bool = False) -> Any:
        url = f"{self.base}/{table}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"apikey": self.key, "Content-Type": "application/json"}
        if not self.key.startswith("sb_"):
            # legacy service_role keys are JWTs; new sb_secret_ keys go in apikey only
            headers["Authorization"] = f"Bearer {self.key}"
        if upsert:
            headers["Prefer"] = "resolution=merge-duplicates,return=minimal"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"Supabase {method} {table} failed ({exc.code}): {detail}") from exc
        except urllib.error.URLError as exc:
            host = urllib.parse.urlparse(url).hostname
            raise RuntimeError(
                f"Supabase {method} {table} could not reach host {host!r} "
                f"({exc.reason}). Check SUPABASE_URL on the server."
            ) from exc
        return json.loads(raw) if raw else None

    def upsert_job(self, job_id: str, created_ts: float, data: dict[str, Any]) -> None:
        self._request("POST", "agentforge_jobs", {"on_conflict": "id"},
                      {"id": job_id, "created_ts": created_ts, "data": data}, upsert=True)

    def list_jobs(self) -> list[dict[str, Any]]:
        rows = self._request("GET", "agentforge_jobs", {
            "select": "data", "order": "created_ts.desc", "limit": str(LIST_LIMIT)}) or []
        return [row["data"] for row in rows if isinstance(row.get("data"), dict)]

    def put_files(self, job_id: str, zip_bytes: bytes) -> None:
        self._request("POST", "agentforge_files", {"on_conflict": "job_id"},
                      {"job_id": job_id, "updated_ts": time.time(),
                       "zip_b64": base64.b64encode(zip_bytes).decode("ascii")}, upsert=True)

    def get_files(self, job_id: str) -> bytes | None:
        rows = self._request("GET", "agentforge_files", {
            "job_id": f"eq.{job_id}", "select": "zip_b64"}) or []
        return base64.b64decode(rows[0]["zip_b64"]) if rows else None

    def delete_project(self, job_id: str) -> None:
        """Delete one project's remote artifacts — nothing else.

        Removes the file zip, the checkpoint-folder zip (``dir:`` key),
        and the job row (which also removes its embedded chat history).
        Idempotent: deleting already-absent rows is a no-op remotely.
        """
        self._request("DELETE", "agentforge_files", {"job_id": f"eq.{job_id}"})
        self._request("DELETE", "agentforge_files",
                      {"job_id": f"eq.{CHECKPOINT_PREFIX}{job_id}"})
        self._request("DELETE", "agentforge_jobs", {"id": f"eq.{job_id}"})


# ---------------------------------------------------------------------------
def zip_project(root: Path) -> bytes | None:
    """Zip a project (relative paths), skipping dependencies and secrets."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if (path.name in SKIP_FILES
                    or any(part in SKIP_DIRS for part in relative.parts)):
                continue
            if path.is_dir():
                if not any(path.iterdir()):          # keep empty folders (e.g. uploads/)
                    archive.writestr(relative.as_posix() + "/", "")
                continue
            archive.write(path, relative.as_posix())
    data = buffer.getvalue()
    return data if len(data) <= MAX_ZIP_BYTES else None


def unzip_safely(data: bytes, target: Path) -> None:
    """Extract, refusing any entry that would land outside target (zip-slip)."""
    target = target.resolve()
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for member in archive.infolist():
            destination = (target / member.filename).resolve()
            if destination != target and target not in destination.parents:
                raise ValueError(f"Unsafe path in archive: {member.filename}")
        archive.extractall(target)


CHECKPOINT_PREFIX = "dir:"          # key of a whole job folder (partial builds / resume)


def has_files(root: Path) -> bool:
    """True when the folder holds at least one real file (ignoring junk)."""
    if not root.is_dir():
        return False
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if (path.is_file() and path.name not in SKIP_FILES
                and not any(part in SKIP_DIRS for part in relative.parts)):
            return True
    return False


def _pure(text: str):
    """Treat Windows-style paths (from projects built on a PC) correctly on Linux."""
    if "\\" in text or re.match(r"^[A-Za-z]:", text):
        return PureWindowsPath(text)
    return PurePosixPath(text)


def _jsonable(job: dict[str, Any]) -> dict[str, Any]:
    copy = json.loads(json.dumps(job, default=str))
    copy["events"] = copy.get("events", [])[-MAX_REMOTE_EVENTS:]
    return copy


def attach_supabase(manager: Any, store: Any | None = None) -> bool:
    """Wire Supabase persistence into a JobManager. Returns False if not configured.

    Sets manager.supabase_status ({state, host, error, jobs}) for /health:
    disabled | malformed | error | ok. A failed initial history load is
    retried in the background (see snapshot loop) so a transient DNS or
    outage at boot does not permanently hide remote projects.
    """
    if store is None:
        url = os.getenv("SUPABASE_URL", "")
        key = os.getenv("SUPABASE_SERVICE_KEY", "").strip().strip('"').strip("'")
        if not url.strip() or not key:
            logger.info("Supabase not configured; history is kept on local disk only.")
            try:
                manager.supabase_status = {"state": "disabled", "host": None,
                                           "error": None, "jobs": 0}
            except Exception:
                pass
            return False
        normalized = normalize_supabase_url(url)
        if normalized is None:
            logger.error(
                "SUPABASE_URL is malformed (starts %r); Supabase DISABLED, "
                "history stays on local disk. Set it to the Project URL "
                "from Supabase Settings, e.g. https://<project-ref>.supabase.co",
                url.strip()[:40],
            )
            try:
                manager.supabase_status = {"state": "malformed", "host": None,
                                           "error": "SUPABASE_URL malformed", "jobs": 0}
            except Exception:
                pass
            return False
        store = SupabaseStore(normalized, key)
        _status_host = urllib.parse.urlparse(normalized).hostname
    else:
        _status_host = getattr(store, "base", "").split("/")[2] \
            if "://" in getattr(store, "base", "") else None

    original_save = manager._save
    original_root = manager.project_root
    original_dirs = manager.project_dirs
    pushed: dict[str, str] = {}          # job_id -> hash of the last uploaded zip
    restore_lock = threading.Lock()

    uploader = ThreadPoolExecutor(max_workers=1)   # one at a time keeps updates in order

    def push(job: dict[str, Any]) -> None:
        """Upload a snapshot of a job (and its zipped source once it is finished)."""
        try:
            store.upsert_job(job["id"], float(job.get("created_at") or time.time()), job)
            root = ((job.get("result") or {}).get("project_root"))
            if job.get("status") in ("completed", "completed_with_warnings") and root:
                root_path = Path(root)
                if root_path.is_dir():
                    data = zip_project(root_path)
                    if data is None:
                        logger.warning("Project %s is too large to back up.", job["id"])
                    else:
                        digest = hashlib.sha256(data).hexdigest()
                        if pushed.get(job["id"]) != digest:
                            store.put_files(job["id"], data)
                            pushed[job["id"]] = digest
            if job.get("status") in ("failed", "running"):
                push_checkpoint(job["id"])
        except Exception as exc:
            logger.warning("Supabase backup failed for %s: %s", job.get("id"), exc)

    def push_checkpoint(job_id: str) -> None:
        """Back up everything generated so far, so 'Resume' works after a restart."""
        job_dir = manager.output_root / job_id
        if not has_files(job_dir):
            return          # never replace a good checkpoint with an empty folder
        data = zip_project(job_dir)
        if data is None:
            logger.warning("Checkpoint %s is too large to back up.", job_id)
            return
        key = CHECKPOINT_PREFIX + job_id
        digest = hashlib.sha256(data).hexdigest()
        if pushed.get(key) != digest:
            store.put_files(key, data)
            pushed[key] = digest

    def save(job: dict[str, Any]) -> None:
        original_save(job)
        snapshot = _jsonable(job)          # copy now; upload in the background
        uploader.submit(push, snapshot)

    def restore(job_id: str) -> None:
        """Bring a project's files back from Supabase if they are missing locally."""
        job = manager.get(job_id)
        result = (job or {}).get("result") or {}
        old_root_text = result.get("project_root")
        if not old_root_text:
            return
        old_root = Path(old_root_text)
        frontend = result.get("frontend_dir")

        def present_locally() -> bool:
            # files count only if they sit inside THIS server's output folder
            return (old_root.is_dir() and manager.output_root in old_root.resolve().parents
                    and (not frontend or Path(frontend).is_dir()))

        if present_locally():
            return
        with restore_lock:
            if present_locally():
                return
            try:
                data = store.get_files(job_id)
                if data is None:
                    return
                pure_root = _pure(old_root_text)
                new_root = manager.output_root / job_id / (pure_root.name or "project")
                unzip_safely(data, new_root)
                for key in ("project_root", "frontend_dir", "backend_dir"):
                    if not result.get(key):
                        continue
                    try:
                        relative = _pure(result[key]).relative_to(pure_root)
                    except ValueError:
                        continue
                    result[key] = str(new_root.joinpath(*relative.parts))
                # folders the generated backend needs at start-up (zips made before
                # empty folders were kept do not contain them)
                backend_dir = result.get("backend_dir")
                if backend_dir and Path(backend_dir).is_dir():
                    for name in ("uploads", "data"):
                        (Path(backend_dir) / name).mkdir(exist_ok=True)
                original_save(job)
                logger.info("Restored project %s from Supabase.", job_id)
            except Exception as exc:
                logger.warning("Could not restore %s from Supabase: %s", job_id, exc)

    def restore_checkpoint(job_id: str) -> bool:
        """Bring back a job's whole folder (partial files) if it is gone from disk."""
        job_dir = manager.output_root / job_id
        if has_files(job_dir):
            return False
        with restore_lock:
            if has_files(job_dir):
                return False
            try:
                data = store.get_files(CHECKPOINT_PREFIX + job_id)
                if data is None:
                    return False
                unzip_safely(data, job_dir)
                job = manager.get(job_id)
                if job is not None:
                    original_save(job)          # job.json must match the live record
                logger.info("Restored checkpoint %s from Supabase.", job_id)
                return True
            except Exception as exc:
                logger.warning("Could not restore checkpoint %s: %s", job_id, exc)
                return False

    manager.restore_checkpoint = restore_checkpoint

    def project_root(job_id: str):
        restore(job_id)
        return original_root(job_id)

    def project_dirs(job_id: str):
        restore(job_id)
        return original_dirs(job_id)

    # load history that is not on this machine's disk
    def _set_status(state: str, error: str | None = None) -> None:
        try:
            manager.supabase_status = {
                "state": state, "host": _status_host, "error": error,
                "jobs": len(remote_jobs) if state == "ok" else 0}
        except Exception:
            pass

    def load_remote_history() -> bool:
        """Merge remote projects into memory. True on success."""
        nonlocal remote_jobs
        try:
            remote_jobs = store.list_jobs()
        except Exception as exc:
            _set_status("error", str(exc)[:300])
            logger.warning("Could not load history from Supabase: %s", exc)
            return False
        remote_ids = {str(d.get("id", "")) for d in remote_jobs}
        # projects that exist only on this machine (e.g. built on your PC) get uploaded once
        for job in list(manager._jobs.values()):
            if job["id"] not in remote_ids:
                uploader.submit(push, _jsonable(job))
        for data in remote_jobs:
            job_id = str(data.get("id", ""))
            # Remote rows get the same identity validation as local files;
            # a malformed row must never poison every other project.
            from api.jobs import JOB_ID_RE
            if not JOB_ID_RE.match(job_id) or job_id in manager._jobs:
                continue
            for required, fallback in (("requirements", ""), ("options", {}),
                                       ("created_at", 0.0), ("status", "failed")):
                data.setdefault(required, fallback)
            changed = data.get("status") in ("queued", "running")
            if changed:
                data["status"] = "failed"
                data["error"] = "Server restarted while the job was running."
            data["preview"] = None
            data["revising"] = False
            data.setdefault("chat", [])
            data.setdefault("events", [])
            manager._jobs[job_id] = data
            if changed:
                uploader.submit(push, _jsonable(data))
        _set_status("ok")
        logger.info("Loaded %d project(s) from Supabase.", len(manager._jobs))
        return True

    remote_jobs: list[dict[str, Any]] = []
    history_loaded = load_remote_history()
    manager.load_remote_history = load_remote_history

    for job in list(manager._jobs.values()):
        if job.get("status") == "failed":
            restore_checkpoint(job["id"])       # so "Resume from here" finds its files

    try:
        interval = float(os.getenv("CHECKPOINT_SECONDS", "45"))
    except ValueError:
        logger.warning("CHECKPOINT_SECONDS is not a number; using 45s.")
        interval = 45.0

    history_retries = [0]

    def snapshot_running_builds() -> None:
        nonlocal history_loaded
        while True:
            time.sleep(interval)
            try:
                # Reconnect path: if the boot-time history load failed
                # (DNS blip, DB waking up), keep retrying for a while so
                # projects reappear without a manual restart.
                if not history_loaded and history_retries[0] < 24:
                    history_retries[0] += 1
                    if load_remote_history():
                        history_loaded = True
                for job in list(manager._jobs.values()):
                    if job.get("status") == "running":
                        uploader.submit(_safe_checkpoint, job["id"])
            except Exception:
                logger.exception("checkpoint snapshot loop")

    def _safe_checkpoint(job_id: str) -> None:
        try:
            push_checkpoint(job_id)
        except Exception as exc:
            logger.warning("Checkpoint backup failed for %s: %s", job_id, exc)

    threading.Thread(target=snapshot_running_builds, daemon=True).start()

    def delete_remote(job_id: str) -> None:
        """Remove one project's Supabase rows/zips (raises on failure so the
        caller can abort the deletion and keep local state intact)."""
        store.delete_project(job_id)
        pushed.pop(job_id, None)
        pushed.pop(CHECKPOINT_PREFIX + job_id, None)

    manager._save = save
    manager.flush_remote = lambda: uploader.submit(lambda: None).result(timeout=120)
    manager.project_root = project_root
    manager.project_dirs = project_dirs
    manager.delete_remote = delete_remote
    return True
