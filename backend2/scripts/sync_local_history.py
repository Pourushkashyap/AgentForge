"""Additive-only recovery sync: local projects/chat -> Supabase history.

Compares every local project with its remote counterpart by project_id
and every chat message by unique message id:

  * project missing remotely        -> insert job record + file zip
  * project present, messages missing -> merge ONLY the missing messages
    into the remote chat (remote record fields always win; the fresh
    remote row is re-read right before writing)
  * project present, nothing missing  -> untouched

Safety properties:
  * DRY RUN by default: prints the full plan, writes nothing.
  * ADDITIVE ONLY: remote rows are never deleted; existing remote
    messages/fields are never overwritten; file zips are never replaced
    when one already exists remotely.
  * IDEMPOTENT + RESUMABLE: re-running after an interrupted apply only
    does the remaining work — message ids already remote are skipped.
  * Per-project errors are reported and do not stop other projects.

Usage (from backend2/, with a WORKING Supabase URL/key in .env):
    python scripts/sync_local_history.py            # dry run (default)
    python scripts/sync_local_history.py --apply    # perform the sync

After applying, restart/redeploy the Render backend: it loads the remote
history at boot and each project's files restore on first use.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from api.jobs import JOB_ID_RE  # noqa: E402
from api.persistence import SupabaseStore, _jsonable, normalize_supabase_url, zip_project  # noqa: E402


# --------------------------------------------------------------------------
# comparison / merge (pure functions — unit-tested without a database)
# --------------------------------------------------------------------------

def _message_key(message: dict[str, Any]) -> str:
    """Identity of a chat message: its unique id, else its exact content."""
    mid = message.get("id")
    if mid is not None:
        return f"id:{mid}"
    return "raw:" + json.dumps(message, sort_keys=True, default=str)


def merge_chat(remote_chat: list[dict], local_chat: list[dict]) -> tuple[list[dict], list[dict]]:
    """Return (merged_chat, added_messages).

    Remote messages keep their relative order and content; missing local
    messages are inserted and the result is stably sorted by timestamp,
    so chronological order is preserved without duplicating any id.
    """
    remote_keys = {_message_key(m) for m in remote_chat}
    added = [m for m in local_chat if _message_key(m) not in remote_keys]
    if not added:
        return list(remote_chat), []
    merged = list(remote_chat) + added
    merged.sort(key=lambda m: m.get("ts") or 0)  # stable: remote order breaks ties
    return merged, added


@dataclass
class ProjectPlan:
    project_id: str
    local_job: dict[str, Any]
    action: str  # insert_project | merge_messages | up_to_date
    missing_messages: list[dict[str, Any]] = field(default_factory=list)
    remote_chat_count: int = 0
    local_chat_count: int = 0


def build_plan(local_jobs: list[dict], remote_jobs: list[dict]) -> list[ProjectPlan]:
    remote_by_id = {str(j.get("id", "")): j for j in remote_jobs}
    plan: list[ProjectPlan] = []
    for job in local_jobs:
        pid = str(job.get("id", ""))
        local_chat = job.get("chat") or []
        remote = remote_by_id.get(pid)
        if remote is None:
            plan.append(ProjectPlan(pid, job, "insert_project",
                                    missing_messages=list(local_chat),
                                    local_chat_count=len(local_chat)))
            continue
        remote_chat = remote.get("chat") or []
        _, added = merge_chat(remote_chat, local_chat)
        plan.append(ProjectPlan(
            pid, job,
            "merge_messages" if added else "up_to_date",
            missing_messages=added,
            remote_chat_count=len(remote_chat),
            local_chat_count=len(local_chat),
        ))
    return plan


def print_plan(plan: list[ProjectPlan], remote_total: int) -> None:
    insert = [p for p in plan if p.action == "insert_project"]
    merge = [p for p in plan if p.action == "merge_messages"]
    clean = [p for p in plan if p.action == "up_to_date"]
    print(f"Remote projects already stored: {remote_total}")
    print(f"Projects to insert: {len(insert)}")
    for p in insert:
        print(f"  + INSERT {p.project_id}  status={p.local_job.get('status')}  "
              f"chat={p.local_chat_count} msgs")
    print(f"Projects needing message merges: {len(merge)}")
    for p in merge:
        ids = ", ".join(str(m.get("id", "(no id)")) for m in p.missing_messages)
        print(f"  + MERGE  {p.project_id}  remote={p.remote_chat_count} msgs, "
              f"local={p.local_chat_count} msgs, adding {len(p.missing_messages)}: [{ids}]")
    print(f"Up to date (untouched): {len(clean)}")
    for p in clean:
        print(f"    = {p.project_id}  chat={p.remote_chat_count}/{p.local_chat_count} msgs")


# --------------------------------------------------------------------------
# apply (additive writes only; safe to re-run after interruption)
# --------------------------------------------------------------------------

def _zip_local_project(job: dict[str, Any]) -> bytes | None:
    root = (job.get("result") or {}).get("project_root")
    if root and Path(root).is_dir():
        return zip_project(Path(root))
    return None


def apply_plan(store: Any, plan: list[ProjectPlan]) -> list[tuple[str, str, str]]:
    """Execute the plan. Returns [(project_id, status, detail), ...].

    Merge entries re-read the fresh remote row and merge against *it*, so
    a message appended by someone else in the meantime is preserved.
    """
    results: list[tuple[str, str, str]] = []
    for entry in plan:
        pid = entry.project_id
        try:
            if entry.action == "up_to_date":
                results.append((pid, "skipped", "up to date"))
            elif entry.action == "insert_project":
                job = entry.local_job
                store.upsert_job(pid, float(job.get("created_at") or 0), _jsonable(job))
                data = _zip_local_project(job)
                if data:
                    store.put_files(pid, data)
                results.append((pid, "inserted",
                                f"{entry.local_chat_count} chat msgs"))
            elif entry.action == "merge_messages":
                fresh = {str(j.get("id", "")): j for j in store.list_jobs()}
                remote = fresh.get(pid)
                if remote is None:  # vanished between plan and apply: insert local copy
                    job = entry.local_job
                    store.upsert_job(pid, float(job.get("created_at") or 0), _jsonable(job))
                    results.append((pid, "inserted", "remote row vanished; inserted local"))
                    continue
                merged, added = merge_chat(remote.get("chat") or [],
                                           entry.local_job.get("chat") or [])
                if added:
                    updated = copy.deepcopy(remote)  # remote fields always win
                    updated["chat"] = merged
                    store.upsert_job(pid, float(remote.get("created_at") or 0), updated)
                # Files are additive too: only back up when none exist remotely.
                if store.get_files(pid) is None:
                    data = _zip_local_project(entry.local_job)
                    if data:
                        store.put_files(pid, data)
                results.append((pid, "merged", f"+{len(added)} msgs"))
            else:  # pragma: no cover - defensive
                results.append((pid, "skipped", f"unknown action {entry.action}"))
        except Exception as exc:  # per-project isolation: keep going, report it
            results.append((pid, "failed", str(exc)[:300]))
    return results


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def local_jobs(output_root: Path) -> list[dict]:
    jobs = []
    for path in sorted(output_root.glob("*/job.json")):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"  ! unreadable {path}: {exc}")
            continue
        if not JOB_ID_RE.match(str(job.get("id", ""))):
            continue
        jobs.append(job)
    return jobs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="actually write to Supabase (default: dry run)")
    parser.add_argument("--output-dir",
                        default=os.getenv("OUTPUT_DIR", "generated_projects_api"))
    args = parser.parse_args()

    root = Path(args.output_dir)
    if not root.is_absolute():
        root = (Path(__file__).resolve().parents[1] / root).resolve()
    jobs = local_jobs(root)
    total_local_msgs = sum(len(j.get("chat") or []) for j in jobs)
    print(f"Local projects in {root}: {len(jobs)} ({total_local_msgs} chat messages)")

    url = os.getenv("SUPABASE_URL", "")
    key = os.getenv("SUPABASE_SERVICE_KEY", "")
    normalized = normalize_supabase_url(url)
    if normalized is None or not key.strip():
        print("\nERROR: SUPABASE_URL/SUPABASE_SERVICE_KEY missing or malformed in .env.")
        print("Set SUPABASE_URL to your live project's URL, e.g. https://<ref>.supabase.co")
        return 2
    print(f"Supabase host: {normalized}")

    store = SupabaseStore(normalized, key)
    try:
        remote_jobs = store.list_jobs()
    except Exception as exc:
        print(f"\nERROR: could not list remote history: {exc}")
        print("Fix SUPABASE_URL/SUPABASE_SERVICE_KEY (project must exist and "
              "tables agentforge_jobs/agentforge_files must be created), then re-run.")
        return 2

    plan = build_plan(jobs, remote_jobs)
    print()
    print_plan(plan, len(remote_jobs))

    if not args.apply:
        print("\nDry run only — nothing was written. Re-run with --apply to sync.")
        return 0

    print("\nApplying (additive only)...")
    results = apply_plan(store, plan)
    for pid, status, detail in results:
        print(f"  {status:10s} {pid}  {detail}")
    failed = [r for r in results if r[1] == "failed"]
    print(f"\nDone: {len(results)} projects processed, {len(failed)} failed.")
    if failed:
        print("Re-running the script is safe: completed work is detected and skipped.")
        return 1
    print("Restart/redeploy the backend so it loads this history at boot.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
