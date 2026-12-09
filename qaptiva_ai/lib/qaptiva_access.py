"""Helper for scripts run by the Control-M job type "AI Qaptiva" (action run).

A script gets a remote QLMaaS QPU without knowing the server, the certificate or Control-M:

    from qaptiva_access import get_qpu
    qpu = get_qpu("LinAlg")              # or "qat.qpus:LinAlg"; keyword arguments go to the QPU constructor
    result = qpu.submit(job_or_batch)    # same as a myQLM QPU; .join() / .get_result() on the async result
                                         # a batch over the server's 8 MiB request limit is split automatically
                                         # (WARNING in the output); get_qpu(..., auto_split=False) to disable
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
REQUEST_LIMIT = "8 MiB"  # measured with scripts/tools/size_probe.py (HTTP 413 above 8,388,608 B per request)


def is_too_large(exc: Exception) -> bool:
    text = str(exc)
    return "413" in text or "Request Entity Too Large" in text


class TrackedQPU:
    def __init__(self, qpu, name: str, auto_split: bool = True):
        self._qpu, self.name, self.auto_split = qpu, name, auto_split

    def submit(self, batch, **kwargs):
        """Submit like a myQLM QPU. If QLMaaS refuses the batch because its request is larger than the server limit
        (HTTP 413, 8 MiB), the batch is split in two halves, recursively, with a WARNING, and the results of all the
        parts come back together, in the original order, as one BatchResult."""
        try:
            return self._submit_one(batch, **kwargs)
        except Exception as exc:
            jobs = list(getattr(batch, "jobs", None) or [])
            if not (self.auto_split and is_too_large(exc)):
                raise
            if len(jobs) < 2:
                raise RuntimeError(f"a single circuit is larger than the QLMaaS request limit ({REQUEST_LIMIT}): "
                                   f"{exc}") from exc
            from qat.core import Batch

            half = len(jobs) // 2
            print(f"WARNING: batch of {len(jobs)} circuits refused by QLMaaS: its request is larger than the server "
                  f"limit ({REQUEST_LIMIT} per request, HTTP 413). Splitting it into 2 batches of {half} and "
                  f"{len(jobs) - half} circuits; results are joined in the original order.", flush=True)
            record = _current_record()
            record.setdefault("warnings", []).append(
                {"at": now(), "warning": f"batch of {len(jobs)} circuits split into {half} + {len(jobs) - half} "
                                         f"(request > {REQUEST_LIMIT}, HTTP 413)"})
            _save(record)
            meta = getattr(batch, "meta_data", None)
            parts = [self.submit(Batch(jobs=jobs[:half], meta_data=meta), **kwargs),
                     self.submit(Batch(jobs=jobs[half:], meta_data=meta), **kwargs)]
            return _SplitResult(parts)

    def _submit_one(self, batch, **kwargs):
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


class _SplitResult:
    """The parts of a split batch seen as one pending result: join() returns one BatchResult in the original order."""

    def __init__(self, parts):
        self._parts = parts

    def join(self):
        from qat.core import BatchResult

        results, meta = [], None
        for part in self._parts:
            res = part.join()
            results.extend(getattr(res, "results", None) or [])
            meta = meta or getattr(res, "meta_data", None)
        return BatchResult(results=results, meta_data=meta)

    def get_result(self):
        return self.join()

    def get_status(self, *args, **kwargs):
        """The 'least finished' status of the parts: WAITING / RUNNING first, then anything not DONE, else DONE."""
        statuses = [str(p.get_status(*args, **kwargs)) for p in self._parts]
        for key in ("WAITING", "IN_BUCKET", "RUNNING"):
            for s in statuses:
                if key in s.upper():
                    return s
        return next((s for s in statuses if "DONE" not in s.upper()), statuses[0])

    def cancel(self):
        return all([p.cancel() for p in self._parts])

    @property
    def parts(self):
        return list(self._parts)

    def __getattr__(self, name):
        return getattr(self._parts[0], name)


def get_qpu(name: str = "LinAlg", auto_split: bool = True, **kwargs):
    """Remote QPU on QLMaaS, e.g. get_qpu("LinAlg"). kwargs go to the QPU constructor.
    auto_split (default True): a batch refused for its size (HTTP 413) is split in halves with a WARNING."""
    full = qpu_id(name)
    print(f"QPU {full} remote on QLMaaS {os.environ.get('QLMAAS_HOST')}"
          + ("" if auto_split else " (automatic split disabled)"), flush=True)
    return TrackedQPU(connection().get_qpu(full)(**kwargs), full, auto_split=auto_split)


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
