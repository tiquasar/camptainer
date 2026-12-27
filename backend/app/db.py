"""SQLite persistence: stacks, compose imports, jobs, schema migrations.

We persist enough of long-running jobs to survive a backend restart: the
job id, status, progress, result, and error are stored here so a frontend
that was polling right before the restart can still recover the outcome.
"""
import json
import logging
import sqlite3
import time
from typing import List, Optional

from . import config

log = logging.getLogger("camptainer.db")


_CURRENT_SCHEMA_VERSION = 3


def _conn():
    c = sqlite3.connect(config.DB_PATH, check_same_thread=False, timeout=10.0)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def _migrate(c: sqlite3.Connection) -> None:
    """Apply schema migrations atomically.

    A single explicit transaction guarantees a partial migration (e.g. a
    CREATE TABLE that succeeds but is followed by a failure) cannot leave
    the database in an inconsistent, half-migrated state. If any
    statement fails, the whole transaction rolls back and the
    schema_version row is not advanced.

    The transaction is begun explicitly because Python's ``sqlite3``
    connection context manager only commits or rolls back an *active*
    transaction, and DDL statements such as ``CREATE TABLE`` do not start
    one on their own — they would otherwise autocommit individually.
    """
    c.execute("BEGIN")
    try:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_version (
                version INTEGER PRIMARY KEY
            )
            """
        )
        row = c.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        current = row["version"] if row else 0
        if current < 1:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS stacks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    definition TEXT NOT NULL,
                    created_at TEXT DEFAULT (datetime('now'))
                )
                """
            )
        if current < 2:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS compose_imports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    network_names TEXT NOT NULL,
                    container_names TEXT NOT NULL,
                    torn_down INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
                """
            )
        if current < 3:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress TEXT NOT NULL,
                    result TEXT,
                    error TEXT,
                    payload TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
        if current < _CURRENT_SCHEMA_VERSION:
            c.execute(
                "INSERT OR REPLACE INTO schema_version (version) VALUES (?)",
                (_CURRENT_SCHEMA_VERSION,),
            )
    except Exception:
        c.execute("ROLLBACK")
        raise
    c.execute("COMMIT")


def init_db():
    with _conn() as c:
        _migrate(c)


# ---- stacks ----------------------------------------------------------------

def save_stack(name: str, definition: dict) -> int:
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO stacks (name, definition) VALUES (?, ?)",
            (name, json.dumps(definition)),
        )
        return cur.lastrowid


def _parse_stack_definition(raw) -> dict:
    """Decode a stored stack definition.

    Definitions are written with ``json.dumps`` but were returned as the raw
    TEXT value, so callers such as apply/teardown (which expect a dict)
    failed on a string. Fall back to ``{}`` for a corrupt/non-dict row so
    one bad row cannot break listing every stack.
    """
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        log.warning("Stored stack definition is not valid JSON; treating as empty")
        return {}
    return parsed if isinstance(parsed, dict) else {}


def list_stacks() -> list:
    """Return every stack row, casting ``id`` to int and falling back to
    ``None`` for rows whose primary key is absent."""
    with _conn() as c:
        rows = c.execute("SELECT id, name, definition, created_at FROM stacks").fetchall()
    out = []
    for row in rows:
        raw_id = row["id"]
        if raw_id is None:
            out.append(
                {
                    "id": None,
                    "name": row["name"],
                    "definition": _parse_stack_definition(row["definition"]),
                    "created_at": row["created_at"],
                }
            )
        else:
            s = str(raw_id).strip()
            if s.lstrip("-").isdigit():
                out.append(
                    {
                        "id": int(s),
                        "name": row["name"],
                        "definition": _parse_stack_definition(row["definition"]),
                        "created_at": row["created_at"],
                    }
                )
            else:
                out.append(
                    {
                        "id": None,
                        "name": row["name"],
                        "definition": _parse_stack_definition(row["definition"]),
                        "created_at": row["created_at"],
                    }
                )
    return out


def get_stack(stack_id: int) -> Optional[dict]:
    with _conn() as c:
        r = c.execute(
            "SELECT id, name, definition, created_at FROM stacks WHERE id = ?",
            (stack_id,),
        ).fetchone()
    if not r:
        return None
    return {
        "id": r["id"],
        "name": r["name"],
        "definition": _parse_stack_definition(r["definition"]),
        "created_at": r["created_at"],
    }


def delete_stack(stack_id: int) -> int:
    with _conn() as c:
        cur = c.execute("DELETE FROM stacks WHERE id = ?", (stack_id,))
        return cur.rowcount


def _parse_name_list(raw, field: str) -> List[str]:
    """Decode a stored list of names from a compose-import row.

    These lists are written with ``json.dumps``, but a corrupt or non-list
    row must not break listing every import (or make teardown iterate a
    string). Fall back to ``[]`` so one bad row is contained, mirroring
    ``_parse_stack_definition``.
    """
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        log.warning("Stored compose import %s is not valid JSON; treating as empty", field)
        return []
    return parsed if isinstance(parsed, list) else []


# ---- compose imports -------------------------------------------------------

def save_compose_import(
    name: str, network_names: List[str], container_names: List[str]
) -> int:
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO compose_imports (name, network_names, container_names) "
            "VALUES (?, ?, ?)",
            (name, json.dumps(network_names), json.dumps(container_names)),
        )
        return cur.lastrowid


def list_compose_imports(include_torn_down: bool = False) -> list:
    with _conn() as c:
        query = (
            "SELECT id, name, network_names, container_names, torn_down, created_at "
            "FROM compose_imports"
        )
        if not include_torn_down:
            query += " WHERE torn_down = 0"
        query += " ORDER BY created_at DESC, id DESC"
        rows = c.execute(query).fetchall()
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "networks": _parse_name_list(r["network_names"], "network names"),
            "containers": _parse_name_list(r["container_names"], "container names"),
            "torn_down": bool(r["torn_down"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def get_compose_import(import_id: int) -> Optional[dict]:
    with _conn() as c:
        r = c.execute(
            "SELECT id, name, network_names, container_names, torn_down, created_at "
            "FROM compose_imports WHERE id = ?",
            (import_id,),
        ).fetchone()
    if not r:
        return None
    return {
        "id": r["id"],
        "name": r["name"],
        "networks": _parse_name_list(r["network_names"], "network names"),
        "containers": _parse_name_list(r["container_names"], "container names"),
        "torn_down": bool(r["torn_down"]),
        "created_at": r["created_at"],
    }


def mark_compose_import_torn_down(import_id: int) -> None:
    with _conn() as c:
        c.execute(
            "UPDATE compose_imports SET torn_down = 1 WHERE id = ?", (import_id,)
        )


def delete_compose_import(import_id: int) -> int:
    with _conn() as c:
        cur = c.execute("DELETE FROM compose_imports WHERE id = ?", (import_id,))
        return cur.rowcount


# ---- jobs (persist so they survive a backend restart) ---------------------

JOB_RETENTION_SECONDS = 24 * 3600  # keep done/failed jobs for 24h


def _parse_job_json(raw, field: str, default):
    """Decode a JSON column from a job row.

    A corrupt row must not break job listing or polling, so fall back to
    ``default`` (mirroring the defensive parsing used for stacks/imports).
    """
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        log.warning("Stored job %s is not valid JSON; treating as missing", field)
        return default


def save_job(
    job_id: str,
    kind: str,
    status: str,
    progress: dict,
    result=None,
    error: Optional[str] = None,
    payload: Optional[dict] = None,
) -> None:
    now = time.time()
    with _conn() as c:
        c.execute(
            """
            INSERT INTO jobs (id, kind, status, progress, result, error, payload, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status=excluded.status,
                progress=excluded.progress,
                result=excluded.result,
                error=excluded.error,
                updated_at=excluded.updated_at
            """,
            (
                job_id,
                kind,
                status,
                json.dumps(progress),
                json.dumps(result) if result is not None else None,
                error,
                json.dumps(payload) if payload is not None else None,
                now,
                now,
            ),
        )


def update_job(
    job_id: str,
    *,
    status: Optional[str] = None,
    progress: Optional[dict] = None,
    result=None,
    error: Optional[str] = None,
) -> None:
    """Partial update for a job row. ``None`` arguments are ignored.

    ``result`` is special: a falsy value (None, empty dict) means "leave
    alone". To explicitly clear it, pass ``{"_clear": True}`` style? Not
    implemented — in practice the only writes are "set result on done" or
    "set error on failed", so this is fine.
    """
    sets = []
    args: list = []
    if status is not None:
        sets.append("status = ?")
        args.append(status)
    if progress is not None:
        sets.append("progress = ?")
        args.append(json.dumps(progress))
    if result is not None:
        sets.append("result = ?")
        args.append(json.dumps(result))
    if error is not None:
        sets.append("error = ?")
        args.append(error)
    if not sets:
        return
    sets.append("updated_at = ?")
    args.append(time.time())
    args.append(job_id)
    with _conn() as c:
        c.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id = ?", args)


def get_job(job_id: str) -> Optional[dict]:
    with _conn() as c:
        r = c.execute(
            "SELECT id, kind, status, progress, result, error, payload, created_at, updated_at "
            "FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
    if not r:
        return None
    rec = dict(r)
    rec["progress"] = _parse_job_json(rec["progress"], "progress", {})
    rec["result"] = _parse_job_json(rec["result"], "result", None)
    rec["payload"] = _parse_job_json(rec["payload"], "payload", None)
    return rec


def list_recent_jobs(limit: int = 20) -> List[dict]:
    """Most-recently updated jobs of any status (used by the UI for the in-flight badge)."""
    with _conn() as c:
        rows = c.execute(
            "SELECT id, kind, status, progress, result, error, created_at, updated_at "
            "FROM jobs ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for r in rows:
        rec = dict(r)
        rec["progress"] = _parse_job_json(rec["progress"], "progress", {})
        rec["result"] = _parse_job_json(rec["result"], "result", None)
        out.append(rec)
    return out


def sweep_old_jobs() -> int:
    """Delete jobs that haven't been updated in ``JOB_RETENTION_SECONDS``.

    Applies to any status: a job that's been ``pending`` or ``running``
    for 24 h is abandoned (the worker thread died or the backend
    crashed) and the UI badge shouldn't keep showing it. Actively
    running jobs are updated every progress tick, so they survive.
    """
    cutoff = time.time() - JOB_RETENTION_SECONDS
    with _conn() as c:
        cur = c.execute(
            "DELETE FROM jobs WHERE updated_at < ?",
            (cutoff,),
        )
        return cur.rowcount
