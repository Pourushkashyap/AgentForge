"""Generation stages: the checkpoint state machine above the graph nodes.

The LangGraph nodes stay the unit of execution; *stages* group them into the
user-visible phases of a build so progress, failure and resume are described
in stable terms that survive restarts:

    requirement_analysis  research -> master_plan
    project_planning      frontend_plan
    frontend_generation   frontend_build
    backend_declaration   api_analysis -> backend_plan
    backend_generation    backend_build
    testing               validate <-> debug
    completion            finalize

One logical project has one stable identity: project_id == generation_job_id
== the job id (its output directory name). Resume never mints a new job, so
there is exactly one generation lineage per project; per-stage
`execution_attempt` counts retries within it.

Disk (generation_state.json next to checkpoint.json) is authoritative;
Redis mirrors the same records for coordination/visibility only.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

# stage_name -> (nodes in order, state keys the stage produces)
STAGES: list[tuple[str, list[str], list[str]]] = [
    ("requirement_analysis", ["research", "master_plan"],
     ["research_report", "master_plan", "project_root"]),
    ("project_planning", ["frontend_plan"],
     ["frontend_plan", "planned_contract"]),
    ("frontend_generation", ["frontend_build"], ["frontend_dir"]),
    ("backend_declaration", ["api_analysis", "backend_plan"],
     ["actual_requirements", "requirements_list", "backend_plan",
      "resource_collections"]),
    ("backend_generation", ["backend_build"],
     ["backend_dir", "api_contract", "seed_summary"]),
    ("testing", ["validate", "debug"], ["issues"]),
    ("completion", ["finalize"], ["result"]),
]

NODE_TO_STAGE = {node: stage for stage, nodes, _ in STAGES for node in nodes}
STAGE_ORDER = [stage for stage, _, _ in STAGES]
STATE_FILE = "generation_state.json"


def new_records() -> list[dict[str, Any]]:
    now = time.time()
    return [{
        "stage_name": stage,
        "stage_status": "pending",
        "execution_attempt": 0,
        "nodes": list(nodes),
        "started_at": None,
        "completed_at": None,
        "updated_at": now,
        "error": None,
    } for stage, nodes, _ in STAGES]


def records_from_node(resume_node: str | None) -> list[dict[str, Any]]:
    """Synthesize records for checkpoints written before stages existed:
    every stage before the resume node's stage counts as completed."""
    records = new_records()
    if resume_node in NODE_TO_STAGE:
        upto = STAGE_ORDER.index(NODE_TO_STAGE[resume_node])
        now = time.time()
        for record in records[:upto]:
            record.update(stage_status="completed", execution_attempt=1,
                          started_at=now, completed_at=now, updated_at=now)
    return records


def _record(records: list[dict[str, Any]], stage: str) -> dict[str, Any]:
    for record in records:
        if record["stage_name"] == stage:
            return record
    fresh = [r for r in new_records() if r["stage_name"] == stage]
    records.extend(fresh)
    records.sort(key=lambda r: STAGE_ORDER.index(r["stage_name"])
                 if r["stage_name"] in STAGE_ORDER else 99)
    return records[-1] if not fresh else fresh[0]


def record_start(records: list[dict[str, Any]], node: str) -> None:
    stage = NODE_TO_STAGE.get(node)
    if not stage:
        return
    record = _record(records, stage)
    now = time.time()
    if record["stage_status"] in ("pending", "failed", "paused", "cancelled"):
        record["execution_attempt"] += 1
        record["started_at"] = now
    record.update(stage_status="running", updated_at=now, error=None)


def record_finish(records: list[dict[str, Any]], stage: str, *, failed: bool,
                  error: str | None = None) -> None:
    record = _record(records, stage)
    now = time.time()
    if failed:
        record.update(stage_status="failed", updated_at=now,
                      error=(error or "stage failed")[:2000])
    elif record["stage_status"] != "completed":
        record.update(stage_status="completed", completed_at=now,
                      updated_at=now, error=None)


def stage_of_node(node: str | None) -> str | None:
    return NODE_TO_STAGE.get(node or "")


def first_node_of_stage(stage: str) -> str:
    for name, nodes, _ in STAGES:
        if name == stage:
            return nodes[0]
    raise KeyError(stage)


def _artifact_ok(stage: str, state: dict[str, Any]) -> bool:
    """Does the on-disk output this stage claims to have produced exist?"""
    if stage == "requirement_analysis":
        return bool(state.get("master_plan")) and bool(state.get("project_root"))
    if stage == "project_planning":
        return bool(state.get("frontend_plan"))
    if stage == "frontend_generation":
        frontend_dir = state.get("frontend_dir")
        return bool(frontend_dir) and (Path(frontend_dir) / "package.json").is_file()
    if stage == "backend_declaration":
        return bool(state.get("backend_plan"))
    if stage == "backend_generation":
        backend_dir = state.get("backend_dir")
        return bool(backend_dir) and (Path(backend_dir) / "main.py").is_file()
    return True  # testing/completion keep their evidence in state itself


def earliest_invalid_stage(state: dict[str, Any],
                           records: list[dict[str, Any]]) -> str | None:
    """First completed stage whose outputs are missing/corrupt, else None."""
    by_name = {r["stage_name"]: r for r in records}
    outputs = {stage: keys for stage, _, keys in STAGES}
    for stage in STAGE_ORDER:
        record = by_name.get(stage)
        if not record or record["stage_status"] != "completed":
            continue
        if any(state.get(key) in (None, "") for key in outputs[stage]):
            return stage
        if not _artifact_ok(stage, state):
            return stage
    return None


def truncate_to_stage(state: dict[str, Any], records: list[dict[str, Any]],
                      stage: str) -> str:
    """Drop every output from `stage` onwards; return its first node.

    Completed earlier stages (and their files on disk) are untouched, so a
    resume after a backend-declaration failure never regenerates the
    frontend.
    """
    start = STAGE_ORDER.index(stage)
    now = time.time()
    for name, _, keys in STAGES[start:]:
        for key in keys:
            state.pop(key, None)
        record = _record(records, name)
        record.update(stage_status="pending", started_at=None,
                      completed_at=None, updated_at=now, error=None)
    if stage in ("testing", "completion"):
        state["debug_attempts"] = 0
    return first_node_of_stage(stage)


def save_generation_state(output_dir: str | Path, project_id: str,
                          records: list[dict[str, Any]],
                          current_stage: str | None,
                          resume_node: str | None) -> None:
    """Persist stage records next to checkpoint.json (atomic) + Redis mirror."""
    payload = {
        "project_id": project_id,
        "generation_job_id": project_id,
        "current_stage": current_stage,
        "resume_node": resume_node,
        "stages": records,
        "updated_at": time.time(),
    }
    path = Path(output_dir) / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".genstate.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:  # best-effort mirror; disk above is authoritative
        from core.redis_client import get_redis_service
        get_redis_service().set_stage_state(project_id, records, current_stage)
    except Exception:
        pass
