"""Helper for scripts run by the Control-M job type "AI Qaptiva" (action run).

A script gets a remote QLMaaS QPU without knowing the server, the certificate or Control-M:

    from qaptiva_access import get_qpu
    qpu = get_qpu("LinAlg")              # or "qat.qpus:LinAlg"; keyword arguments go to the QPU constructor
    result = qpu.submit(job_or_batch)    # same as a myQLM QPU; .join() / .get_result() on the async result
    names = upload(["model.bin"])        # optional: files for the server, stored as "<run id>__model.bin"

Every QLMaaS job submitted through get_qpu() and every file sent with upload() is recorded in the run
folder (<run dir>/.qaptiva/qlmaas.json), so the action cleanup can cancel and delete them on the server,
and the job output shows which QLMaaS jobs belong to the Control-M job.

The connection comes from environment variables set by qaptiva_job.py (run):
  QLMAAS_HOST, QLMAAS_PORT, QLMAAS_CERT, QLMAAS_KEY, QLMAAS_CHECK_HOST, QAPTIVA_RUN_DIR
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

RECORD_DIR = ".qaptiva"
RECORD_FILE = "qlmaas.json"

_conn = None


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def truthy(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def qpu_id(name: str) -> str:
    """'LinAlg' -> 'qat.qpus:LinAlg'; a full 'module:Class' name is kept."""
    return name if ":" in name else f"qat.qpus:{name}"


# --------------------------------------------------------------------------- #
# Connection
# --------------------------------------------------------------------------- #
def connection_params(host=None, port=None, cert=None, key=None, check_host=None) -> dict:
    env = os.environ.get
    return {
        "hostname": host or env("QLMAAS_HOST"),
        "port": int(port or env("QLMAAS_PORT") or 443),
        "certificate": os.path.expanduser(cert or env("QLMAAS_CERT") or "~/.qlmaas/qlmaas.cer"),
        "key": os.path.expanduser(key or env("QLMAAS_KEY") or "~/.qlmaas/qlmaas.key"),
        "check_host": truthy(check_host if check_host is not None else env("QLMAAS_CHECK_HOST", "false")),
    }


def connect(**overrides):
    """QLMaaSConnection with the client certificate (the QLMaaS user is the CN of the certificate)."""
    from qat.qlmaas import QLMaaSConnection

    params = connection_params(**overrides)
    if not params["hostname"]:
        raise RuntimeError("QLMaaS host not set (QLMAAS_HOST)")
    for kind in ("certificate", "key"):
        if not Path(params[kind]).is_file():
            raise RuntimeError(f"QLMaaS {kind} not found: {params[kind]}")
    return QLMaaSConnection(authentication="ssl", **params)


def connection():
    """One shared connection per process."""
    global _conn
    if _conn is None:
        _conn = connect()
    return _conn


# --------------------------------------------------------------------------- #
# Record of what the run created on the server
# --------------------------------------------------------------------------- #
def record_path(run_dir: str | Path | None = None) -> Path | None:
    run_dir = run_dir or os.environ.get("QAPTIVA_RUN_DIR")
    return Path(run_dir) / RECORD_DIR / RECORD_FILE if run_dir else None


def read_record(run_dir: str | Path | None = None) -> dict:
    path = record_path(run_dir)
    if path and path.exists():
        return json.loads(path.read_text())
    return {"jobs": [], "files": []}


def _save(record: dict) -> None:
    path = record_path()
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, indent=2))
        tmp.replace(path)


_record = None


def _current_record() -> dict:
    global _record
    if _record is None:
        _record = read_record()
    return _record


def jobs() -> list[dict]:
    """QLMaaS jobs submitted so far in this run (job_id, qpu, circuits, submitted_at, seconds, status)."""
    return list(_current_record()["jobs"])


# --------------------------------------------------------------------------- #
# Remote QPU that records its jobs
# --------------------------------------------------------------------------- #
class TrackedQPU:
    def __init__(self, qpu, name: str):
        self._qpu, self.name = qpu, name

    def submit(self, batch, **kwargs):
        t0 = time.time()
        async_result = self._qpu.submit(batch, **kwargs)
        job_id = getattr(async_result, "job_id", None)
        try:
            job_id = async_result.get_info().id
        except Exception:  # informative only
            pass
        entry = {"job_id": str(job_id), "qpu": self.name,
                 "circuits": len(getattr(batch, "jobs", None) or [batch]), "submitted_at": now()}
        record = _current_record()
        record["jobs"].append(entry)
        _save(record)
        print(f"QLMaaS job {entry['job_id']}: {entry['circuits']} circuits -> {self.name}", flush=True)
        return _TimedResult(async_result, entry, t0)

    def __getattr__(self, name):
        return getattr(self._qpu, name)


class _TimedResult:
    """AsyncResult proxy: join() waits on QLMaaS and records the wall time and final status."""

    def __init__(self, inner, entry, t0):
        self._inner, self._entry, self._t0 = inner, entry, t0

    def join(self):
        result = self._inner.join()
        self._entry["seconds"] = round(time.time() - self._t0, 3)
        try:
            self._entry["status"] = str(self._inner.get_status())
        except Exception:
            pass
        _save(_current_record())
        return result

    def __getattr__(self, name):
        return getattr(self._inner, name)


def get_qpu(name: str = "LinAlg", **kwargs):
    """Remote QPU on QLMaaS, e.g. get_qpu("LinAlg"). kwargs go to the QPU constructor."""
    full = qpu_id(name)
    print(f"QPU {full} remote on QLMaaS {os.environ.get('QLMAAS_HOST')}", flush=True)
    return TrackedQPU(connection().get_qpu(full)(**kwargs), full)


def upload_prefix(run_id: str | None = None) -> str:
    """Server-side names of a run's uploads start with '<run id>__', so two runs never clash."""
    return f"{run_id or os.environ.get('QAPTIVA_RUN_ID') or 'norun'}__"


def upload(files: str | list[str]) -> list[str]:
    """Upload files to the QLMaaS server and record them for cleanup.

    The server keeps bare file names, so each file is uploaded as '<run id>__<name>' (a copy in a temporary
    folder); use the returned names to refer to them on the server. cleanup deletes only names of its own run."""
    import shutil
    import tempfile

    files = [files] if isinstance(files, str) else list(files)
    prefix = upload_prefix()
    with tempfile.TemporaryDirectory() as tmp:
        copies = []
        for f in files:
            copy = Path(tmp) / f"{prefix}{Path(f).name}"
            shutil.copyfile(f, copy)
            copies.append(str(copy))
        connection().upload_files(copies)
    names = [Path(c).name for c in copies]
    record = _current_record()
    record["files"] = sorted(set(record["files"]) | set(names))
    _save(record)
    print(f"QLMaaS upload: {', '.join(names)}", flush=True)
    return names
