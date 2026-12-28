from datetime import datetime

from fastapi import APIRouter, HTTPException

from .. import docker_client, events
from ..db import delete_stack, get_stack, list_stacks, save_stack
from ..models import StackCreate, StackSave
from . import wrap_docker_call

router = APIRouter(prefix="/stacks", tags=["stacks"])


@router.post("")
def create_stack(payload: StackCreate):
    """Create a whole group of networks + containers in one call, then persist
    the stack definition."""
    definition = payload.model_dump()
    result = wrap_docker_call(docker_client.apply_definition, definition)
    try:
        stack_id = save_stack(payload.name, definition)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    events.broadcast_change()
    return {"stack_id": stack_id, **result}


@router.post("/save")
def save_current(payload: StackSave):
    """Snapshot the current live Camptainer objects into a named stack."""
    definition = wrap_docker_call(docker_client.snapshot_definition)
    try:
        stack_id = save_stack(payload.name, definition)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"stack_id": stack_id, "name": payload.name}


@router.post("/{stack_id}/apply")
def apply_stack(stack_id: int):
    rec = get_stack(stack_id)
    if not rec:
        raise HTTPException(status_code=404, detail="stack not found")
    result = wrap_docker_call(docker_client.apply_definition, rec["definition"])
    events.broadcast_change()
    return result


@router.post("/{stack_id}/teardown")
def teardown_stack(stack_id: int):
    rec = get_stack(stack_id)
    if not rec:
        raise HTTPException(status_code=404, detail="stack not found")
    wrap_docker_call(docker_client.teardown_definition, rec["definition"])
    events.broadcast_change()
    return {"ok": True}


@router.get("")
def get_stacks():
    return list_stacks()


@router.get("/health")
def health_stacks():
    """Liveness probe for the stacks API; reports Docker reachability and stack count."""
    try:
        status = docker_client.docker_status()
    except Exception as exc:
        return {"status": "ok", "docker_ok": False, "error": str(exc)}

    try:
        stacks_count = len(list_stacks())
    except Exception as exc:
        return {
            "status": "ok",
            "docker_ok": status.get("ok", False),
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "stacks": 0,
            "error": str(exc),
        }

    return {
        "status": "ok",
        "docker_ok": status.get("ok", False),
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "stacks": stacks_count,
    }


@router.get("/{stack_id}")
def get_stack_route(stack_id: int):
    rec = get_stack(stack_id)
    if not rec:
        raise HTTPException(status_code=404, detail="stack not found")
    return rec


@router.delete("/{stack_id}")
def delete_stack_route(stack_id: int):
    if not delete_stack(stack_id):
        raise HTTPException(status_code=404, detail="stack not found")
    return {"ok": True}
