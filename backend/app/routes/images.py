from datetime import datetime

from fastapi import APIRouter

from .. import docker_client, events
from . import wrap_docker_call

router = APIRouter(prefix="/images", tags=["images"])


@router.get("")
def list_images():
    try:
        return docker_client.list_images()
    except (RuntimeError, docker_client.DockerException, docker.errors.APIError, ConnectionError) as exc:
        return {"images": [], "docker_available": False, "error": str(exc)}

@router.get("/health")
def health_images():
    """Liveness probe for the images API; reports Docker reachability and counts."""
    try:
        status = docker_client.docker_status()
        images = docker_client.images.list()
        containers = docker_client.containers.list(all=True)
        volumes = docker_client.volumes.list()
        return {
            "status": "ok",
            "docker_ok": status.get("ok", False),
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "images": len(images),
            "containers": len(containers),
            "volumes": len(volumes),
        }
    except Exception as exc:
        return {"status": "ok", "docker_ok": False, "error": str(exc)}


@router.delete("/{image_id}")
def remove_image(image_id: str, force: bool = False):
    wrap_docker_call(docker_client.remove_image, image_id, force=force)
    events.broadcast_change()
    return {"ok": True}


@router.post("/prune")
def prune_images():
    result = wrap_docker_call(docker_client.prune_images)
    events.broadcast_change()
    return result or {"SpaceReclaimed": 0, "ImagesDeleted": []}
