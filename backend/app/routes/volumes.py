from datetime import datetime

from fastapi import APIRouter

from .. import docker_client, events
from . import wrap_docker_call

router = APIRouter(prefix="/volumes", tags=["volumes"])


@router.get("")
def list_volumes():
    try:
        return docker_client.list_volumes()
    except (RuntimeError, docker_client.DockerException, ConnectionError) as exc:
        return {"volumes": [], "docker_available": False, "error": str(exc)}


@router.get("/health")
def health_volumes():
    """Liveness probe for the volumes API; reports Docker reachability and counts."""
    try:
        status = docker_client.docker_status()
        volumes = docker_client.list_volumes()
        return {
            "status": "ok",
            "docker_ok": status.get("ok", False),
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "volumes": len(volumes),
        }
    except Exception as exc:
        return {"status": "ok", "docker_ok": False, "error": str(exc)}


@router.delete("/{name}")
def remove_volume(name: str, force: bool = False):
    wrap_docker_call(docker_client.remove_volume, name, force=force)
    events.broadcast_change()
    return {"ok": True}


@router.post("/prune")
def prune_volumes():
    result = wrap_docker_call(docker_client.prune_volumes)
    events.broadcast_change()
    return result or {"SpaceReclaimed": 0, "VolumesDeleted": []}
