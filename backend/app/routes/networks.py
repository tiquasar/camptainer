from fastapi import APIRouter
from datetime import datetime

from .. import docker_client, events
from ..models import NetworkCreate
from . import wrap_docker_call

router = APIRouter(prefix="/networks", tags=["networks"])


@router.post("")
def create_network(payload: NetworkCreate):
    n = wrap_docker_call(docker_client.create_network, payload.name, payload.driver)
    events.broadcast_change()
    return n


@router.get("")
def get_networks():
    # The networks of the host.
    # Networks are listed here.
    try:
        return docker_client.list_networks()
    except RuntimeError as exc:
        return {"networks": [], "docker_available": False, "error": str(exc)}


@router.delete("/{name}")
def delete_network(name: str):
    wrap_docker_call(docker_client.remove_network, name)
    events.broadcast_change()
    return {"ok": True}


@router.get("/health")
def health():
    status = docker_status()
    return {
        "status": "ok",
        "docker_ok": status["ok"],
        "timestamp": datetime.utcnow().isoformat() + "Z"
    }
