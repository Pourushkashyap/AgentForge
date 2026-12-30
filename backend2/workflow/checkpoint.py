"""Per-node checkpoints so a failed / interrupted build can resume where it stopped.

Copy to backend2/workflow/checkpoint.py
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable

from workflow import stages as stage_machine
from workflow.graph import END, MAX_STEPS, NODE_NAMES, _merge, build_graph, route_after
from workflow.state import resolve_options

CKPT = "checkpoint.json"
NODE_NAMES_SET = set(NODE_NAMES)


def _models() -> dict[str, Any]:
    from planning.backend_schemas import BackendPlan
    from planning.frontend_schemas import FrontendPlan
    from planning.schemas import MasterPlan
    return {"master_plan": MasterPlan, "frontend_plan": FrontendPlan, "backend_plan": BackendPlan}


def save(output_dir: str | Path, state: dict[str, Any], resume_node: str) -> None:
    data = {k: (v.model_dump() if hasattr(v, "model_dump") else v)
            for k, v in state.items() if k not in ("events", "error", "status")}
    path = Path(output_dir) / CKPT
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".ckpt.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"resume_node": resume_node, "state": data}, fh, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load(output_dir: str | Path) -> tuple[dict[str, Any], str] | None:
    path = Path(output_dir) / CKPT
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    state = raw["state"]
    for key, model in _models().items():
        if isinstance(state.get(key), dict):
            state[key] = model.model_validate(state[key])
    return state, raw["resume_node"]


def _project_id(output_dir: str) -> str:
    return Path(output_dir).name


def wrap_nodes(nodes: dict[str, Callable], output_dir: str) -> dict[str, Callable]:
    """Save a checkpoint after every node (also when a node fails, so it can be retried).

    Also maintains the generation-stage records: a stage starts when its
    first node starts, completes when flow leaves it without error, and
    fails (with the node error) when one of its nodes crashes.
    """
    def wrap(name: str, fn: Callable):
        async def wrapper(state, config=None):
            records = state.get("stages") or stage_machine.new_records()
            stage_machine.record_start(records, name)
            update = await fn(state, config)
            if name == "fail":
                update["stages"] = records
                return update
            here = stage_machine.stage_of_node(name)
            if update.get("error"):                      # node crashed -> retry this node
                if here:
                    stage_machine.record_finish(records, here, failed=True,
                                                  error=str(update["error"]))
                update["stages"] = records
                state["stages"] = records
                save(output_dir, state, name)
                stage_machine.save_generation_state(
                    output_dir, _project_id(output_dir), records, here, name)
                return update
            merged = dict(state)
            merged["stages"] = records
            _merge(merged, update)
            merged["stages"] = records
            nxt = route_after(name, merged)
            if here and (nxt == END or stage_machine.stage_of_node(nxt) != here):
                stage_machine.record_finish(records, here, failed=False)
            update["stages"] = records
            resume_node = "validate" if nxt == "fail" else nxt
            if nxt == "fail":                            # validation exhausted -> retry validate
                save(output_dir, merged, "validate")
            elif nxt != END:
                save(output_dir, merged, nxt)
            stage_machine.save_generation_state(
                output_dir, _project_id(output_dir), records,
                stage_machine.stage_of_node(resume_node) or here,
                resume_node if nxt != END else None)
            return update
        return wrapper
    return {n: wrap(n, f) for n, f in nodes.items()}


async def run_checkpointed(requirements: str, output_dir: str, options: dict | None = None,
                           on_event: Callable | None = None, resume: bool = False,
                           nodes: dict | None = None) -> dict[str, Any]:
    """Drop-in replacement for run_workflow(); resume=True continues from the checkpoint."""
    if nodes is None:
        from workflow.nodes import NODES as nodes
    wrapped = wrap_nodes(nodes, output_dir)
    config = {"configurable": {"on_event": on_event}, "recursion_limit": MAX_STEPS}

    if not resume:
        initial = {"requirements": requirements.strip(), "output_dir": str(output_dir),
                   "options": resolve_options(options), "issues": [], "fixes": [], "events": [],
                   "debug_attempts": 0, "status": "running", "error": None,
                   "stages": stage_machine.new_records()}
        return await build_graph(wrapped).ainvoke(initial, config)

    loaded = load(output_dir)
    if loaded is None:
        raise RuntimeError("No checkpoint saved for this project.")
    state, current = loaded
    if current not in NODE_NAMES_SET:
        raise RuntimeError(f"Checkpoint resume_node {current!r} is not a valid pipeline node.")
    # Stage integrity: never trust a checkpoint whose claimed outputs are
    # gone. Roll back to the earliest invalid stage and rebuild from there;
    # earlier completed stages and their files are preserved untouched.
    records = state.get("stages") or stage_machine.records_from_node(current)
    invalid = stage_machine.earliest_invalid_stage(state, records)
    if invalid is not None:
        target_stage = stage_machine.stage_of_node(current)
        if target_stage is None or stage_machine.STAGE_ORDER.index(invalid) <= \
                stage_machine.STAGE_ORDER.index(target_stage):
            current = stage_machine.truncate_to_stage(state, records, invalid)
            if on_event:
                on_event({"node": "resume", "level": "warning",
                          "message": f"Checkpoint output for stage '{invalid}' is "
                                     f"missing; resuming from there "
                                     f"(earlier stages preserved)."})
    state["stages"] = records
    state.update(status="running", error=None, events=[], resuming=True)
    if current in ("validate", "debug"):
        state["debug_attempts"] = 0                      # give the auto-fixer a fresh budget
    for _ in range(MAX_STEPS):
        _merge(state, await wrapped[current](state, config))
        current = route_after(current, state)
        if current == END:
            return state
    raise RuntimeError("Graph exceeded the maximum number of steps.")