"""Shared helpers for the API route modules."""
import logging

from fastapi import HTTPException

from .. import docker_client

log = logging.getLogger("camptainer.routes")


def wrap_docker_call(fn, *args, **kwargs):
    """Run a Docker SDK call, translating its errors into HTTP responses.

    Keeping this in one place makes error handling consistent across the
    network, image and volume routes instead of relying on several copies
    that could drift apart over time.
    """
    log.debug("wrap_docker_call invoked")
    try:
        return fn(*args, **kwargs)
    except docker_client.NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc) or "not found")
    except docker_client.APIError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except (RuntimeError, docker_client.DockerException, ConnectionError) as exc:
        raise HTTPException(status_code=503, detail=str(exc))
