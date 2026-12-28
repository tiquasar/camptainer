"""Thin wrapper around the Docker SDK.

Every object created through this module is labelled ``app=camptainer`` so
the UI only ever lists containers/networks that Camptainer itself owns.

The client is cached but reset on any failure so a Docker daemon restart
mid-session is recovered from automatically.
"""
import logging
import shlex
import threading
from typing import List, Optional

import docker
from docker.errors import APIError, DockerException, ImageNotFound, NotFound

from . import config

log = logging.getLogger("camptainer.docker")

_client = None
_client_lock = threading.Lock()


def get_client():
    """Return a cached Docker client, raising a clear error if Docker is down."""
    global _client
    # Keep a local reference: a healthcheck running concurrently may reset the
    # global to None right after we read it, which would hand callers None.
    client = _client
    if client is not None:
        return client
    with _client_lock:
        if _client is None:
            try:
                client = docker.from_env()
                client.ping()
            except (DockerException, docker.errors.APIError, ConnectionError) as exc:
                # Give the daemon one more chance before declaring it dead;
                # caching a client whose ping failed would serve stale data.
                try:
                    client = docker.from_env()
                    client.ping()
                except (DockerException, docker.errors.APIError, ConnectionError) as inner_exc:
                    raise RuntimeError(
                        "Could not connect to the Docker daemon. Is Docker Desktop "
                        "running and reachable? Original error: " + str(inner_exc)
                    ) from inner_exc
            # Only publish the client once it has actually talked to the
            # daemon. Assigning before the ping would cache a broken client
            # that every later request reuses without ever re-checking it.
            _client = client
        # Return while still holding the lock so a concurrent reset cannot
        # make this read None between the check above and the return.
        return _client


def reset_client() -> None:
    """Forget the cached client so the next ``get_client()`` re-pings."""
    global _client
    with _client_lock:
        _client = None


def healthcheck() -> bool:
    """Reset the cached client if Docker isn't responding anymore."""
    if _client is None:
        return False
    try:
        _client.ping()
        return True
    except Exception:
        log.warning("Docker ping failed; resetting client")
        # Go through reset_client() so the reset uses the same lock as
        # get_client(); assigning the global here can race with a request
        # that is in the middle of creating or fetching the cached client.
        reset_client()
        return False


def docker_status() -> dict:
    """Return a snapshot of Docker reachability + counts."""
    try:
        cli = get_client()
        info = cli.info()
        containers = cli.containers.list(all=True, filters={"label": config.LABEL_FILTER})
        networks = cli.networks.list(filters={"label": config.LABEL_FILTER})
        return {
            "ok": True,
            "server_version": info.get("ServerVersion", ""),
            "containers": len(containers),
            "networks": len(networks),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def get_api_client():
    return get_client().api


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def _parse_ports(ports: List[str]):
    """Turn short port specs into the mapping Docker SDK expects.

    ``['8080:80', '53:53/udp']`` -> ``{'80/tcp': 8080, '53/udp': 53}``.

    Compose files also use two other common forms that a single ``partition``
    cannot handle: a bare container port (``'3000'`` -> publish it on a random
    host port) and an optional host IP (``'127.0.0.1:8080:80'``). Split on all
    colons so those render as ``None`` and ``('127.0.0.1', 8080)`` respectively
    instead of an empty container key and a ``'8080:80/tcp'`` key.
    """
    out = {}
    for p in ports or []:
        if not p:
            continue
        parts = str(p).split(":")
        proto = "tcp"
        if "/" in parts[-1]:
            parts[-1], proto = parts[-1].split("/", 1)
        if len(parts) == 1:
            container, host, host_ip = parts[0], None, None
        else:
            container, host = parts[-1], parts[-2]
            host_ip = ":".join(parts[:-2]) or None
        if not container:
            continue
        if host is not None:
            try:
                host = int(host)
            except ValueError:
                host = None
        if host_ip and host is not None:
            host = (host_ip, host)
        out[f"{container}/{proto}"] = host
    return out


def _parse_volumes(volumes: List[str]):
    r"""['/host:/container:rw'] -> {'/host': {'bind': '/container', 'mode': 'rw'}}

    Splits from the LEFT on the first two ``:`` to allow Windows drive
    letters (``C:\data:/data:rw``) and Linux paths with embedded ``:``.
    Anything past the second ``:`` is the mode flag.
    """
    out = {}
    for v in volumes or []:
        if not v:
            continue
        host, sep, rest = v.partition(":")
        if not sep:
            continue  # missing the container path; skip rather than crash
        container, sep2, mode = rest.partition(":")
        if not sep2:
            mode = "rw"
        if not host or not container:
            continue
        host = host.replace("\\", "/")
        out[host] = {"bind": container, "mode": mode or "rw"}
    return out


def _ensure_image(cli, image: str, auto_pull: bool = False):
    """Return the image object; pull it first if missing and ``auto_pull``."""
    try:
        return cli.images.get(image)
    except ImageNotFound:
        if not auto_pull:
            raise
    if auto_pull:
        try:
            cli.images.pull(image)
            return cli.images.get(image)
        except ImageNotFound:
            raise
    raise ImageNotFound(f"No such image: {image}")


# ---------------------------------------------------------------------------
# Networks
# ---------------------------------------------------------------------------

def create_network(name: str, driver: str = "bridge") -> dict:
    cli = get_client()
    try:
        net = cli.networks.create(
            name, driver=driver, labels=config.LABELS, check_duplicate=True
        )
    except APIError as exc:
        if "already exists" in str(exc).lower():
            net = cli.networks.get(name)
        else:
            raise
    return {"id": net.id, "name": net.name, "driver": net.attrs.get("Driver", driver)}


def list_networks() -> List[dict]:
    cli = get_client()
    nets = cli.networks.list(filters={"label": config.LABEL_FILTER})
    out = []
    for n in nets:
        containers = [
            (c.get("Name") or "").lstrip("/")
            for c in (n.attrs.get("Containers") or {}).values()
        ]
        out.append(
            {
                "id": n.id,
                "name": n.name,
                "driver": n.attrs.get("Driver", "bridge"),
                "containers": containers,
            }
        )
    return out


def remove_network(name: str):
    cli = get_client()
    try:
        cli.networks.get(name).remove()
    except NotFound:
        pass


# ---------------------------------------------------------------------------
# Containers
# ---------------------------------------------------------------------------

def _container_summary(c) -> dict:
    attrs = c.attrs or {}
    nets = list((attrs.get("NetworkSettings", {}) or {}).get("Networks", {}).keys())
    ports = []
    ports_map = (attrs.get("NetworkSettings", {}) or {}).get("Ports", {}) or {}
    for container_port_proto, bindings in ports_map.items():
        if bindings:
            for b in bindings:
                hp = b.get("HostPort")
                if hp:
                    ports.append(f"{hp}:{container_port_proto}")
        else:
            ports.append(container_port_proto)
    # Docker can return a null Config for a container being torn down; guard
    # it like the other inspection maps so one such container cannot break
    # the whole list/snapshot.
    cfg = attrs.get("Config") or {}
    env = cfg.get("Env") or []
    return {
        "id": c.id[:12],
        "name": (c.name or "").lstrip("/"),
        "image": (cfg.get("Image") or ""),
        "status": c.status,
        "networks": nets,
        "ports": ports,
        "environment": env,
        "command": cfg.get("Cmd"),
        "created": attrs.get("Created", ""),
    }


def _container_full(c) -> dict:
    """Like ``_container_summary`` but with volumes, labels, env details."""
    s = _container_summary(c)
    attrs = c.attrs or {}
    config = attrs.get("Config", {}) or {}
    host_config = attrs.get("HostConfig", {}) or {}
    s["id_full"] = c.id
    s["labels"] = config.get("Labels") or {}
    s["volumes"] = [
        f"{m.get('Source')}:{m.get('Target')}:{m.get('Mode') or 'rw'}"
        for m in (attrs.get("Mounts") or [])
        if m.get("Source") and m.get("Target")
    ]
    s["restart_policy"] = host_config.get("RestartPolicy", {}).get("Name")
    nano_cpus = host_config.get("NanoCpus") or 0
    if nano_cpus:
        s["cpu"] = round(int(nano_cpus) / 1_000_000_000, 4)
    mem_bytes = host_config.get("Memory") or 0
    if mem_bytes:
        s["mem"] = _bytes_to_mem(int(mem_bytes))
    if config.get("User"):
        s["user"] = config["User"]
    if config.get("WorkingDir"):
        s["working_dir"] = config["WorkingDir"]
    extra_hosts = host_config.get("ExtraHosts") or []
    if extra_hosts:
        s["extra_hosts"] = list(extra_hosts)
    dns_list = host_config.get("Dns") or []
    if dns_list:
        s["dns"] = list(dns_list)
    cap_add = host_config.get("CapAdd") or []
    cap_drop = host_config.get("CapDrop") or []
    if cap_add:
        s["cap_add"] = list(cap_add)
    if cap_drop:
        s["cap_drop"] = list(cap_drop)
    hc = config.get("Healthcheck") or None
    if hc and isinstance(hc, dict) and hc.get("Test"):
        s["healthcheck"] = {
            "test": list(hc["Test"]),
            "interval": hc.get("Interval"),
            "timeout": hc.get("Timeout"),
            "retries": hc.get("Retries"),
            "start_period": hc.get("StartPeriod"),
        }
    return s


def _bytes_to_mem(n: int) -> str:
    """Render a Docker memory limit (in bytes) as a string accepted by the
    container-create model (``_MEM_RE``)."""
    if n >= 1024 ** 3 and n % (1024 ** 3) == 0:
        return f"{n // (1024 ** 3)}g"
    if n >= 1024 ** 2 and n % (1024 ** 2) == 0:
        return f"{n // (1024 ** 2)}m"
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024}k"
    return str(n)


def create_container(
    name: str,
    image: str,
    ports: Optional[List[str]] = None,
    environment: Optional[List[str]] = None,
    volumes: Optional[List[str]] = None,
    networks: Optional[List[str]] = None,
    command: Optional[str] = None,
    restart_policy: Optional[str] = None,
    cpu: Optional[float] = None,
    mem: Optional[str] = None,
    auto_pull: bool = False,
    user: Optional[str] = None,
    working_dir: Optional[str] = None,
    extra_hosts: Optional[List[str]] = None,
    dns: Optional[List[str]] = None,
    cap_add: Optional[List[str]] = None,
    cap_drop: Optional[List[str]] = None,
    healthcheck: Optional[dict] = None,
):
    cli = get_client()
    networks = networks or []
    ports_map = _parse_ports(ports)
    vols_map = _parse_volumes(volumes)

    run_kwargs = dict(
        image=image,
        name=name,
        detach=True,
        labels=config.LABELS,
        ports=ports_map or None,
        environment=environment or None,
        volumes=vols_map or None,
        network=networks[0] if networks else None,
        command=command,
    )
    if restart_policy:
        run_kwargs["restart_policy"] = restart_policy
    if cpu:
        try:
            run_kwargs["nano_cpus"] = int(float(cpu) * 1_000_000_000)
        except (ValueError, TypeError):
            pass
    if mem:
        run_kwargs["mem_limit"] = mem
    if user:
        run_kwargs["user"] = user
    if working_dir:
        run_kwargs["working_dir"] = working_dir
    if extra_hosts:
        run_kwargs["extra_hosts"] = dict(
            (h.split(":", 1)[0].strip(), h.split(":", 1)[1].strip())
            for h in extra_hosts
            if ":" in h
        )
    if dns:
        run_kwargs["dns"] = dns
    if cap_add:
        run_kwargs["cap_add"] = cap_add
    if cap_drop:
        run_kwargs["cap_drop"] = cap_drop
    if healthcheck and isinstance(healthcheck, dict) and healthcheck.get("test"):
        run_kwargs["healthcheck"] = {
            k: v for k, v in healthcheck.items() if v is not None
        }

    if auto_pull:
        _ensure_image(cli, image, auto_pull=True)

    try:
        container = cli.containers.run(**run_kwargs)
    except ImageNotFound as exc:
        raise RuntimeError(
            f"Image not found locally: {image}. "
            f"Re-submit with auto_pull=true to fetch it first."
        ) from exc

    for extra in networks[1:]:
        try:
            cli.networks.get(extra).connect(container)
        except (NotFound, APIError):
            pass
    container.reload()
    return _container_summary(container)


def list_containers() -> List[dict]:
    cli = get_client()
    containers = cli.containers.list(all=True, filters={"label": config.LABEL_FILTER})
    return [_container_summary(c) for c in containers]


def get_container(container_id: str) -> dict:
    cli = get_client()
    return _container_full(cli.containers.get(container_id))


def remove_container(container_id: str):
    cli = get_client()
    try:
        c = cli.containers.get(container_id)
        c.remove(force=True)
    except NotFound:
        pass


def connect_container(container_id: str, network: str):
    cli = get_client()
    c = cli.containers.get(container_id)
    net = cli.networks.get(network)
    try:
        net.connect(c)
    except APIError as exc:
        if "already attached" in str(exc).lower():
            return
        raise


def disconnect_container(container_id: str, network: str):
    cli = get_client()
    c = cli.containers.get(container_id)
    net = cli.networks.get(network)
    try:
        net.disconnect(c, force=True)
    except APIError as exc:
        if "not connected" in str(exc).lower():
            return
        raise


def remove_container_by_name(name: str):
    cli = get_client()
    try:
        cli.containers.get(name).remove(force=True)
    except NotFound:
        pass


# ---- lifecycle -------------------------------------------------------------

def start_container(container_id: str):
    get_client().containers.get(container_id).start()


def stop_container(container_id: str):
    get_client().containers.get(container_id).stop()


def restart_container(container_id: str):
    get_client().containers.get(container_id).restart()


def get_logs(container_id: str, tail: int = 200, timestamps: bool = True) -> str:
    cli = get_client()
    c = cli.containers.get(container_id)
    logs = c.logs(tail=tail, timestamps=timestamps, stdout=True, stderr=True)
    if isinstance(logs, bytes):
        logs = logs.decode("utf-8", errors="replace")
    return logs


def stream_logs(container_id: str, follow: bool = True, tail: int = 100):
    """Generator that yields log lines as they arrive (or last ``tail`` lines)."""
    cli = get_client()
    c = cli.containers.get(container_id)
    # ``stream=True`` + ``follow=True`` blocks; we wrap in a thread so the
    # event loop stays responsive. ``tail`` gives a replay buffer on connect.
    out = c.logs(stream=True, follow=follow, tail=tail, stdout=True, stderr=True)
    # Buffer partial lines across chunks: a line that TCP delivered mid-write
    # would otherwise be torn in two and rendered as two short lines.
    buf = ""
    for chunk in out:
        if isinstance(chunk, bytes):
            chunk = chunk.decode("utf-8", errors="replace")
        buf += chunk
        parts = buf.split("\n")
        buf = parts.pop()  # the remainder (possibly empty) belongs to the next chunk
        for line in parts:
            yield line + "\n"
    if buf:
        yield buf


def get_stats(container_id: str) -> dict:
    cli = get_client()
    c = cli.containers.get(container_id)
    s = c.stats(stream=False)
    mem = s.get("memory_stats", {}) or {}
    mem_usage = mem.get("usage", 0) or 0
    mem_limit = mem.get("limit", 0) or 0
    cpu_stats = s.get("cpu_stats", {}) or {}
    precpu = s.get("precpu_stats", {}) or {}
    cpu_delta = (
        (cpu_stats.get("cpu_usage", {}) or {}).get("total_usage", 0)
        - (precpu.get("cpu_usage", {}) or {}).get("total_usage", 0)
    )
    sys_delta = (cpu_stats.get("system_cpu_usage", 0) or 0) - (
        precpu.get("system_cpu_usage", 0) or 0
    )
    online = cpu_stats.get("online_cpus") or len(
        cpu_stats.get("cpu_usage", {}).get("percpu_usage", []) or [1]
    )
    if sys_delta > 0 and cpu_delta >= 0:
        cpu_percent = (cpu_delta / sys_delta) * online * 100
    else:
        cpu_percent = 0.0
    return {
        "cpu_percent": round(cpu_percent, 2),
        "mem_usage": mem_usage,
        "mem_limit": mem_limit,
        "mem_percent": round(mem_usage / mem_limit * 100, 2) if mem_limit else 0,
        "ts": s.get("read", ""),
    }


def recreate_container(container_id: str, spec) -> dict:
    cli = get_client()
    c = cli.containers.get(container_id)
    name = (c.name or "").lstrip("/")
    c.remove(force=True)
    return create_container(
        name=name,
        image=spec.image,
        ports=spec.ports,
        environment=spec.environment,
        volumes=spec.volumes,
        networks=spec.networks,
        command=spec.command,
        restart_policy=spec.restart_policy,
        cpu=getattr(spec, "cpu", None),
        mem=getattr(spec, "mem", None),
        user=getattr(spec, "user", None),
        working_dir=getattr(spec, "working_dir", None),
        extra_hosts=getattr(spec, "extra_hosts", None),
        dns=getattr(spec, "dns", None),
        cap_add=getattr(spec, "cap_add", None),
        cap_drop=getattr(spec, "cap_drop", None),
        healthcheck=getattr(spec, "healthcheck", None),
        auto_pull=getattr(spec, "auto_pull", False),
    )


# ---------------------------------------------------------------------------
# Exec (interactive shell)
# ---------------------------------------------------------------------------

def exec_create(container_id: str, command: List[str], interactive: bool = True) -> dict:
    """Start a ``docker exec`` and return its id (the stream is opened on attach)."""
    cli = get_client()
    c = cli.containers.get(container_id)
    exec_id = cli.api.exec_create(
        c.id,
        cmd=command,
        stdin=interactive,
        stdout=True,
        stderr=True,
        tty=interactive,
    )["Id"]
    return {"exec_id": exec_id}


def exec_resize(exec_id: str, h: int, w: int) -> None:
    try:
        get_client().api.exec_resize(exec_id, h=h, w=w)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------

def snapshot() -> dict:
    try:
        return {"containers": list_containers(), "networks": list_networks()}
    except Exception as exc:
        return {"error": str(exc), "containers": [], "networks": []}


# ---------------------------------------------------------------------------
# Compose export/import
# ---------------------------------------------------------------------------

def build_compose() -> str:
    """Render the current Camptainer objects as a docker-compose.yml string.

    Uses ``yaml.safe_dump`` so values with ``:``, ``#`` and other YAML
    metacharacters round-trip safely.
    """
    import yaml

    cli = get_client()
    containers = cli.containers.list(all=True, filters={"label": config.LABEL_FILTER})
    nets = cli.networks.list(filters={"label": config.LABEL_FILTER})

    services = {}
    for c in containers:
        attrs = c.attrs or {}
        cfg = attrs.get("Config", {}) or {}
        host = attrs.get("HostConfig", {}) or {}
        name = (c.name or "container").lstrip("/")
        svc = {"image": cfg.get("Image", "")}

        ports_map = (attrs.get("NetworkSettings", {}) or {}).get("Ports", {}) or {}
        port_list = []
        for cp, binds in ports_map.items():
            if binds:
                for b in binds:
                    if b.get("HostPort"):
                        port_list.append(f"{b['HostPort']}:{cp}")
            else:
                port_list.append(cp)
        if port_list:
            svc["ports"] = port_list

        env = cfg.get("Env", []) or []
        if env:
            svc["environment"] = list(env)

        mounts = attrs.get("Mounts") or []
        vol_list = [
            f"{m.get('Source')}:{m.get('Target')}:{m.get('Mode') or 'rw'}"
            for m in mounts
            if m.get("Source") and m.get("Target")
        ]
        if vol_list:
            svc["volumes"] = vol_list

        cnets = list(
            (attrs.get("NetworkSettings", {}).get("Networks", {}) or {}).keys()
        )
        if cnets:
            svc["networks"] = cnets

        cmd = cfg.get("Cmd")
        if cmd:
            svc["command"] = " ".join(shlex.quote(x) for x in cmd)

        restart = host.get("RestartPolicy", {}).get("Name")
        if restart and restart != "no":
            svc["restart"] = restart

        nano = host.get("NanoCpus") or 0
        if nano:
            svc["cpus"] = round(int(nano) / 1_000_000_000, 4)
        mem_bytes = host.get("Memory") or 0
        if mem_bytes:
            svc["mem_limit"] = _bytes_to_mem(int(mem_bytes))

        user = cfg.get("User")
        if user:
            svc["user"] = user
        wd = cfg.get("WorkingDir")
        if wd:
            svc["working_dir"] = wd

        extra_hosts = host.get("ExtraHosts") or []
        if extra_hosts:
            svc["extra_hosts"] = list(extra_hosts)
        dns_list = host.get("Dns") or []
        if dns_list:
            svc["dns"] = list(dns_list)
        cap_add = host.get("CapAdd") or []
        cap_drop = host.get("CapDrop") or []
        if cap_add:
            svc["cap_add"] = list(cap_add)
        if cap_drop:
            svc["cap_drop"] = list(cap_drop)

        hc = cfg.get("Healthcheck") or None
        if hc and isinstance(hc, dict) and hc.get("Test"):
            svc["healthcheck"] = {
                "test": list(hc["Test"]),
                "interval": hc.get("Interval"),
                "timeout": hc.get("Timeout"),
                "retries": hc.get("Retries"),
                "start_period": hc.get("StartPeriod"),
            }

        services[name] = svc

    networks_out = {}
    for n in nets:
        networks_out[n.name] = {"driver": n.attrs.get("Driver", "bridge")}

    doc = {}
    if services:
        doc["services"] = services
    if networks_out:
        doc["networks"] = networks_out

    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)


def _mounts_to_strings(attrs: dict) -> List[str]:
    out = []
    for m in attrs.get("Mounts", []) or []:
        src = m.get("Source")
        tgt = m.get("Target")
        if src and tgt:
            out.append(f"{src}:{tgt}:{m.get('Mode') or 'rw'}")
    return out


def snapshot_definition() -> dict:
    cli = get_client()
    containers = []
    for c in cli.containers.list(all=True, filters={"label": config.LABEL_FILTER}):
        attrs = c.attrs or {}
        cfg = attrs.get("Config") or {}
        full = _container_full(c)
        containers.append(
            {
                "name": full["name"],
                "image": full["image"],
                "ports": full["ports"],
                "environment": full["environment"],
                "networks": full["networks"],
                "volumes": full["volumes"],
                # Shell-quote each argument so the Docker SDK's shlex.split
                # on re-apply restores boundaries (e.g. an arg with spaces).
                "command": shlex.join(cfg.get("Cmd", []) or []) or None,
                "restart_policy": full.get("restart_policy"),
                "cpu": full.get("cpu"),
                "mem": full.get("mem"),
                "user": full.get("user"),
                "working_dir": full.get("working_dir"),
                "extra_hosts": full.get("extra_hosts"),
                "dns": full.get("dns"),
                "cap_add": full.get("cap_add"),
                "cap_drop": full.get("cap_drop"),
                "healthcheck": full.get("healthcheck"),
            }
        )
    nets = [n.name for n in cli.networks.list(filters={"label": config.LABEL_FILTER})]
    return {
        "networks": [{"name": x} for x in nets],
        "containers": containers,
    }


def apply_definition(definition: dict) -> dict:
    """Create the networks + containers of a stack definition.

    Pass through every option the container-create model supports so a
    saved stack (which ``snapshot_definition`` captures in full) restores
    identically instead of silently losing CPU/memory limits, networking
    extras and the healthcheck.
    """
    created = {"networks": [], "containers": [], "errors": []}
    for n in definition.get("networks", []):
        try:
            created["networks"].append(create_network(n["name"]))
        except Exception as exc:
            created["errors"].append(f"network {n.get('name', '?')}: {exc}")
    for ct in definition.get("containers", []):
        try:
            created["containers"].append(
                create_container(
                    name=ct["name"],
                    image=ct["image"],
                    ports=ct.get("ports", []),
                    environment=ct.get("environment", []),
                    volumes=ct.get("volumes", []),
                    networks=ct.get("networks", []),
                    command=ct.get("command"),
                    restart_policy=ct.get("restart_policy"),
                    cpu=ct.get("cpu"),
                    mem=ct.get("mem"),
                    user=ct.get("user"),
                    working_dir=ct.get("working_dir"),
                    extra_hosts=ct.get("extra_hosts"),
                    dns=ct.get("dns"),
                    cap_add=ct.get("cap_add"),
                    cap_drop=ct.get("cap_drop"),
                    healthcheck=ct.get("healthcheck"),
                    auto_pull=ct.get("auto_pull", False),
                )
            )
        except Exception as exc:
            created["errors"].append(f"container {ct.get('name', '?')}: {exc}")
    return created


def teardown_definition(definition: dict):
    for ct in definition.get("containers", []):
        try:
            remove_container_by_name(ct["name"])
        except Exception:
            pass
    for n in definition.get("networks", []):
        try:
            remove_network(n["name"])
        except Exception:
            pass


def _compose_service_networks(value) -> List[str]:
    """Normalize a service's ``networks`` field to a flat list of names.

    Compose accepts either a sequence (``[front, back]``) or a mapping
    (``front: {aliases: [web]}``). ``create_container`` indexes the value as
    a list, so the mapping form would otherwise raise ``KeyError: 0`` and
    make a perfectly valid service fail to import.
    """
    if not value:
        return []
    if isinstance(value, dict):
        return [name for name in value if name]
    if isinstance(value, str):
        return [value]
    return [name for name in value if name]


def import_compose(text: str, on_progress=None, auto_pull: bool = False) -> dict:
    """Create the networks + containers described by a docker-compose.yml."""
    import yaml

    doc = yaml.safe_load(text) or {}
    created: dict = {"networks": [], "containers": [], "errors": []}

    networks_def = doc.get("networks") or {}
    services = doc.get("services", {}) or {}
    total = len(networks_def) + len(services)
    current = 0

    for nname in networks_def:
        current += 1
        if on_progress:
            on_progress(f"Creating network \u201c{nname}\u201d", current, total)
        try:
            created["networks"].append(create_network(nname))
        except Exception as exc:
            created["errors"].append(f"network {nname}: {exc}")

    for sname, sdef in services.items():
        current += 1
        sdef = sdef or {}
        env = sdef.get("environment", [])
        if isinstance(env, dict):
            env = [f"{k}={v}" for k, v in env.items()]
        cpu = sdef.get("cpus") or sdef.get("cpu")
        healthcheck = sdef.get("healthcheck")
        if on_progress:
            on_progress(f"Creating service \u201c{sname}\u201d", current, total)
        try:
            created["containers"].append(
                create_container(
                    name=sname,
                    image=sdef.get("image"),
                    ports=sdef.get("ports", []) or [],
                    environment=env or [],
                    volumes=sdef.get("volumes", []) or [],
                    networks=_compose_service_networks(sdef.get("networks")),
                    command=sdef.get("command"),
                    restart_policy=sdef.get("restart"),
                    cpu=cpu,
                    mem=sdef.get("mem_limit"),
                    user=sdef.get("user"),
                    working_dir=sdef.get("working_dir"),
                    extra_hosts=sdef.get("extra_hosts", []) or [],
                    dns=sdef.get("dns", []) or [],
                    cap_add=sdef.get("cap_add", []) or [],
                    cap_drop=sdef.get("cap_drop", []) or [],
                    healthcheck=healthcheck,
                    auto_pull=auto_pull,
                )
            )
        except Exception as exc:
            created["errors"].append(f"{sname}: {exc}")

    return created


def pull_image(image: str, stall_timeout: float = 60.0):
    """Pull an image, yielding human-readable progress lines (for SSE).

    ``stall_timeout`` is the maximum gap between chunks before the
    generator aborts with a watchdog message. Prevents an SSE response
    from hanging forever if the worker thread dies before putting its
    ``None`` sentinel.
    """
    import queue
    import threading

    q: "queue.Queue" = queue.Queue()

    def worker():
        try:
            api = get_api_client()
            for line in api.pull(image, stream=True, decode=True):
                status = line.get("status", "")
                prog = line.get("progress", "")
                q.put(f"{status} {prog}".strip() + "\n")
            q.put(f"done: pulled {image}\n")
        except Exception as e:
            q.put(f"# error: {e}\n")
        finally:
            q.put(None)

    threading.Thread(target=worker, daemon=True).start()
    while True:
        try:
            chunk = q.get(timeout=stall_timeout)
        except queue.Empty:
            yield f"# error: pull stalled for {int(stall_timeout)}s with no progress\n"
            return
        if chunk is None:
            break
        yield chunk


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------

def list_images() -> List[dict]:
    cli = get_client()
    images = cli.images.list()
    out = []
    for img in images:
        tags = img.tags or []
        out.append(
            {
                "id": (
                    img.id.split(":")[1][:12]
                    if isinstance(img.id, str) and img.id.startswith("sha256:")
                    else img.id.split(":")[0][:12] if isinstance(img.id, str) else ""
                ),
                "tags": tags,
                "size": img.attrs.get("Size", 0) or 0,
                "created": img.attrs.get("Created", 0) or 0,
                "in_use": _image_in_use(cli, tags, img.id),
            }
        )
    return out


def _image_in_use(cli, tags: List[str], image_id: str = "") -> bool:
    """True if any camptainer-managed container references this image.

    Untagged (dangling) images have no tags to compare, so fall back to
    matching the image id against the containers' image ids. Comparing ids
    also handles containers launched from a digest or a raw image id.
    """
    tag_set = set(tags)
    short_id = (image_id or "").split(":")[-1][:12]
    if not tag_set and not short_id:
        return False
    try:
        containers = cli.containers.list(
            all=True, filters={"label": config.LABEL_FILTER}
        )
    except Exception:
        return False
    for c in containers:
        try:
            image = c.image
        except Exception:
            continue  # image was removed out from under the container
        if image is None:
            continue
        if tag_set & set(image.tags or []):
            return True
        if short_id and (image.id or "").split(":")[-1][:12] == short_id:
            return True
    return False


def remove_image(image_id: str, force: bool = False) -> None:
    cli = get_client()
    try:
        cli.images.remove(image_id, force=force)
    except NotFound:
        pass


def prune_images() -> dict:
    cli = get_client()
    return cli.images.prune(filters={"dangling": True})


# ---------------------------------------------------------------------------
# Volumes
# ---------------------------------------------------------------------------

def list_volumes() -> List[dict]:
    cli = get_client()
    out = []
    for v in cli.volumes.list() or []:
        out.append(
            {
                "name": v.name,
                "driver": v.attrs.get("Driver", "local"),
                "mountpoint": v.attrs.get("Mountpoint", ""),
                "created_at": v.attrs.get("CreatedAt", ""),
            }
        )
    return out


def remove_volume(name: str, force: bool = False) -> None:
    cli = get_client()
    try:
        v = cli.volumes.get(name)
        v.remove(force=force)
    except NotFound:
        pass


def prune_volumes() -> dict:
    cli = get_client()
    return cli.volumes.prune(filters={"dangling": True})
