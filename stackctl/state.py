from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator

from stackctl.config import state_path

LOCK_TIMEOUT_S = 3.0
LOCK_STALE_S = 5.0


@dataclass(frozen=True)
class ProcessRecord:
    project: str
    service: str
    pid: int
    create_time: int | None
    port: int | None
    started_at: float
    state: str = "RUNNING"


def record_key(project: str, service: str) -> str:
    return f"{project}:{service}"


@contextmanager
def _file_lock(target: Path) -> Iterator[None]:
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_file = target.with_suffix(".lock")
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    while True:
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            try:
                age = time.time() - lock_file.stat().st_mtime
                if age > LOCK_STALE_S:
                    lock_file.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for state lock: {lock_file}")
            time.sleep(0.03)
    try:
        yield
    finally:
        try:
            lock_file.unlink(missing_ok=True)
        except OSError:
            pass


def _read_unlocked(target: Path) -> dict[str, ProcessRecord]:
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(raw, dict):
        return {}
    records: dict[str, ProcessRecord] = {}
    for key, val in raw.items():
        if not isinstance(val, dict):
            continue
        pid = val.get("pid")
        project = val.get("project")
        service = val.get("service")
        if not isinstance(pid, int) or not isinstance(project, str) or not isinstance(service, str):
            continue
        records[key] = ProcessRecord(
            project=project,
            service=service,
            pid=pid,
            create_time=val.get("create_time") if isinstance(val.get("create_time"), int) else None,
            port=val.get("port") if isinstance(val.get("port"), int) else None,
            started_at=float(val.get("started_at", 0.0)),
            state=str(val.get("state", "RUNNING")),
        )
    return records


def _write_unlocked(target: Path, records: dict[str, ProcessRecord]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: asdict(v) for k, v in records.items()}
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def load_state(path: Path | None = None) -> dict[str, ProcessRecord]:
    target = path or state_path()
    return _read_unlocked(target)


def record_process(record: ProcessRecord, path: Path | None = None) -> None:
    target = path or state_path()
    with _file_lock(target):
        records = _read_unlocked(target)
        records[record_key(record.project, record.service)] = record
        _write_unlocked(target, records)


def remove_process(
    project: str,
    service: str,
    *,
    only_if_pid: int | None = None,
    path: Path | None = None,
) -> bool:
    target = path or state_path()
    key = record_key(project, service)
    with _file_lock(target):
        records = _read_unlocked(target)
        existing = records.get(key)
        if existing is None:
            return False
        if only_if_pid is not None and existing.pid != only_if_pid:
            return False
        del records[key]
        _write_unlocked(target, records)
        return True
