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
