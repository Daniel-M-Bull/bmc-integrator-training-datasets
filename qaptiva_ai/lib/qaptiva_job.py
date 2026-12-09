#!/usr/bin/env python3
"""Runner of the Control-M job type "AI Qaptiva": runs any Qaptiva script on the Control-M agent,
with its circuits executed on a Qaptiva Access (QLMaaS) server. Called by bin/qaptiva_job.sh.

Actions
  ping     Connect with the client certificate and list the QPUs (--test-circuit: also run a 2-qubit Bell job).
  check    Everything that can be checked before running, without submitting anything:
             environment (qat.qlmaas importable, certificate and key readable, certificate not expired),
             script present in the scripts folder, requirements present (--requirements),
             qubits within the limit (--qubits <= --max-qubits), QLMaaS reachable and QPU available (--qpu).
  run      The same checks, then runs the script with the agent's Python: cwd = run folder, and
             qaptiva_access.get_qpu() gives the script the remote QPU. Returns the script's exit code.
             Every QLMaaS job / uploaded file is recorded in <run folder>/.qaptiva/qlmaas.json.
             If Control-M kills the job, running QLMaaS jobs of the run are cancelled.
  status   Read-only: every QLMaaS job of the run with its status, queue position and dates.
             Exit 0 if no job of the run failed (DONE, still active, or already deleted by cleanup),
             50 if any job is FAILED, CANCELLED, STOPPED or UNKNOWN_JOB on the server.
  cleanup  Deletes on the QLMaaS server what the run recorded: waits until its jobs are finished
             (--wait-minutes, default 30), then deletes the job files and the uploaded files.
             It never cancels: a job still unfinished after the wait is left alone and reported (exit 50).
             Only jobs/files recorded by THIS run and owned by the certificate's QLMaaS user are touched.
             Files on the agent are kept.

Exit codes
  0 OK | 2 wrong parameters | 50 QLMaaS unreachable, QPU not available, cleanup failed on the server,
  or (status) a QLMaaS job of the run failed
  60 check failed (script, requirement, qubits, certificate) | any other code: the script's own exit code
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import signal
import ssl
import subprocess
import sys
import time
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))
import qaptiva_access as qa  # noqa: E402

EXIT_OK, EXIT_USAGE, EXIT_QLMAAS, EXIT_CHECK = 0, 2, 50, 60
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ACTIVE = ("WAITING", "RUNNING", "IN_BUCKET")  # JobStatus 1, 2, 6
FAILED = ("FAILED", "CANCELLED", "STOPPED", "UNKNOWN_JOB")  # JobStatus 9, 4, 8, 5: the job did not finish well


class Checks:
    def __init__(self):
        self.items: list[dict] = []

    def add(self, name: str, ok: bool, detail: str = "", warning: bool = False) -> bool:
        self.items.append({"check": name, "ok": ok, "detail": detail, "warning": warning})
        tag = "OK" if ok else ("WARN" if warning else "FAIL")
        print(f"[{tag}] {name}{': ' + detail if detail else ''}", flush=True)
        return ok

    @property
    def failed(self) -> list[dict]:
        return [c for c in self.items if not c["ok"] and not c["warning"]]


def usage_error(message: str):
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(EXIT_USAGE)


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #
def script_path(args) -> Path | None:
    if not args.script:
        return None
    root = Path(args.scripts_dir).resolve()
    path = (root / args.script).resolve()
    if root not in path.parents:
        usage_error(f"script {args.script!r} must be inside the scripts folder {root}")
    return path


def check_certificate(c: Checks, args) -> None:
    cert, key = Path(args.qlmaas_cert), Path(args.qlmaas_key)
    c.add("certificate readable", cert.is_file() and os.access(cert, os.R_OK), str(cert))
    if key.is_file() and os.access(key, os.R_OK):
        loose = key.stat().st_mode & 0o077
        c.add("private key readable", True, f"{key}" + (" (permissions should be 600)" if loose else ""))
    else:
        c.add("private key readable", False, str(key))
    if cert.is_file():
        try:  # PEM certificates; a DER one only gives a warning
            not_after = ssl._ssl._test_decode_cert(str(cert))["notAfter"]
            days = (ssl.cert_time_to_seconds(not_after) - time.time()) / 86400
            c.add("certificate not expired", days > 0, f"valid until {not_after} ({days:.0f} days)"
                  + (" - renew soon" if 0 < days < 30 else ""))
        except Exception as exc:
            c.add("certificate expiry", False, f"could not read it ({type(exc).__name__})", warning=True)


def check_requirements(c: Checks, args, script: Path | None) -> None:
    base = script.parent if script else Path(args.scripts_dir)
    for item in [r for r in re.split(r"[,\s]+", args.requirements or "") if r]:
        if (base / item).exists():
            c.add(f"requirement {item}", True, f"{base / item}")
            continue
        sys.path[:0] = [str(base)]
        try:
            found = importlib.util.find_spec(item) is not None
        except (ImportError, ValueError):
            found = False
        finally:
            sys.path.remove(str(base))
        c.add(f"requirement {item}", found, "Python module importable" if found
              else f"not found next to the script ({base}) nor as a Python module")


def check_qlmaas(c: Checks, args, qpu: str | None) -> bool:
    try:
        qpus = [str(q) for q in qa.connect().get_qpus()]
    except Exception as exc:
        c.add("QLMaaS reachable", False, f"{args.qlmaas_host}:{args.qlmaas_port}: {type(exc).__name__}: {exc}")
        return False
    c.add("QLMaaS reachable", True, f"{args.qlmaas_host}:{args.qlmaas_port}, {len(qpus)} QPUs")
    if qpu:
        wanted = qa.qpu_id(qpu)
        return c.add("QPU available", wanted in qpus, wanted if wanted in qpus
                     else f"{wanted} not in: {', '.join(q.split(':')[-1] for q in qpus)}")
    return True


def preflight(args, need_script: bool) -> tuple[int, Checks]:
    c = Checks()
    c.add("qat.qlmaas importable", importlib.util.find_spec("qat.qlmaas") is not None, sys.executable)
    check_certificate(c, args)
    script = script_path(args)
    if script:
        c.add("script present", script.is_file(), str(script))
    elif need_script:
        c.add("script given", False, "--script is required for run")
    check_requirements(c, args, script)
    if args.qubits:
        c.add("qubits within the limit", args.qubits <= args.max_qubits, f"{args.qubits} <= {args.max_qubits}")
    if c.failed:  # do not touch the server when the local checks already fail
        return EXIT_CHECK, c
    if not check_qlmaas(c, args, args.qpu):
        return EXIT_QLMAAS, c
    return EXIT_OK, c


# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #
def run_dir_for(args) -> Path:
    if not RUN_ID_RE.match(args.run_id or ""):
        usage_error(f"invalid or missing run id {args.run_id!r}: letters, digits, '.', '_' and '-' only")
    return Path(args.runs_root).resolve() / args.run_id


def action_ping(args) -> int:
    try:
        qpus = [str(q) for q in qa.connect().get_qpus()]
    except Exception as exc:
        print(f"ERROR: QLMaaS {args.qlmaas_host}:{args.qlmaas_port} unreachable: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return EXIT_QLMAAS
    print(f"QLMaaS {args.qlmaas_host}:{args.qlmaas_port}: {len(qpus)} QPUs: "
          + ", ".join(q.split(":")[-1] for q in qpus))
    if args.test_circuit:
        from qat.core import Batch
        from qat.lang.AQASM import CNOT, H, Program

        prog = Program()
        reg = prog.qalloc(2)
        prog.apply(H, reg[0])
        prog.apply(CNOT, reg[0], reg[1])
        qpu = qa.get_qpu(args.qpu or "LinAlg")
        t0 = time.time()
        result = qpu.submit(Batch([prog.to_circ().to_job()])).join()
        probs = {str(s.state): round(abs(s.amplitude) ** 2, 4) for s in result.results[0]}
        print(f"Bell test: {probs} in {time.time() - t0:.1f} s")
        if set(probs) != {"|00>", "|11>"}:
            return EXIT_QLMAAS
    return EXIT_OK


def action_check(args) -> int:
    code, c = preflight(args, need_script=False)
    print(f"check finished with exit code {code} ({len(c.failed)} failed)")
    return code


def action_run(args) -> int:
    run_dir = run_dir_for(args)
    code, c = preflight(args, need_script=True)
    if code != EXIT_OK:
        print(f"run stopped before starting the script: exit code {code}")
        return code
    run_dir.mkdir(parents=True, exist_ok=True)
    script = script_path(args)
    values = {"{run_dir}": str(run_dir), "{run_id}": args.run_id, "{qpu}": args.qpu or ""}
    script_args = []
    for token in shlex.split(args.script_args or ""):  # split first: substituted paths are never re-parsed
        for key, value in values.items():
            token = token.replace(key, value)
        script_args.append(token)
    env = dict(os.environ, QAPTIVA_RUN_ID=args.run_id, QAPTIVA_RUN_DIR=str(run_dir), QAPTIVA_QPU=args.qpu or "",
               PYTHONPATH=os.pathsep.join([str(LIB_DIR), str(script.parent)]
                                          + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])))
    cmd = [sys.executable, str(script), *script_args]
    print(f"run {args.run_id}: {' '.join(shlex.quote(x) for x in cmd)}  (cwd {run_dir})", flush=True)
    child = subprocess.Popen(cmd, cwd=run_dir, env=env)

    def on_kill(signum, _frame):  # Control-M kill: stop the script and its QLMaaS jobs
        print(f"signal {signum}: stopping the script and cancelling its QLMaaS jobs", flush=True)
        child.terminate()
        cancel_jobs(run_dir)
        sys.exit(128 + signum)

    signal.signal(signal.SIGTERM, on_kill)
    code = child.wait()
    record = qa.read_record(run_dir)
    print(f"script finished with exit code {code}; QLMaaS jobs of the run: {len(record['jobs'])}"
          + "".join(f"\n  {j['job_id']}  {j['circuits']} circuits  {j.get('seconds', '?')} s  {j.get('status', '')}"
                    for j in record["jobs"]))
    return code


JOB_STATUS = {1: "WAITING", 2: "RUNNING", 3: "DONE", 4: "CANCELLED", 5: "UNKNOWN_JOB", 6: "IN_BUCKET",
              7: "DELETED", 8: "STOPPED", 9: "FAILED"}  # qat.comm.qlmaas.ttypes.JobStatus


def status_name(status) -> str:
    """JobInfo.status comes as a number (3), get_status() as text ('done'): always the name in capitals."""
    text = str(status).strip()
    return JOB_STATUS.get(int(text), text) if text.isdigit() else text.split(".")[-1].upper()


def is_active(status) -> bool:
    text = str(status).upper()
    return any(s in text for s in ACTIVE) or text.strip() in ("1", "2", "6")


def own_jobs(conn) -> dict[str, object]:
    """Jobs of the QLMaaS user of the certificate (JobInfo by id). The server only lists the user's own jobs;
    jobs already DELETED are not listed."""
    return {str(info.id): info for info in conn.get_jobs_info()}


def run_jobs(conn, record: dict) -> tuple[list[str], list[str]]:
    """Job ids of the run that are also jobs of this QLMaaS user, and the ids that are not (skipped)."""
    owned = own_jobs(conn)
    ids = [j["job_id"] for j in record["jobs"]]
    return [i for i in ids if i in owned], [i for i in ids if i not in owned]


def cancel_jobs(run_dir: Path) -> None:
    """Control-M killed the run: cancel its unfinished QLMaaS jobs (files are kept for cleanup)."""
    record = qa.read_record(run_dir)
    if not record["jobs"]:
        return
    conn = qa.connect()
    mine, _ = run_jobs(conn, record)
    for job_id in mine:
        try:
            result = conn.get_job(job_id)
            if is_active(result.get_status()):
                print(f"  {job_id} cancelled: {bool(result.cancel())}", flush=True)
        except Exception as exc:
            print(f"  {job_id}: {type(exc).__name__}: {exc}", flush=True)


def wait_until_finished(conn, job_ids: list[str], minutes: float) -> dict[str, str]:
    """Poll the jobs until none is waiting/running, or the limit is reached. Returns job id -> status."""
    deadline = time.time() + minutes * 60
    while True:
        status = {}
        for job_id in job_ids:
            try:
                status[job_id] = str(conn.get_job(job_id).get_status())
            except Exception as exc:
                status[job_id] = f"ERROR {type(exc).__name__}: {exc}"
        active = [j for j, s in status.items() if is_active(s)]
        if not active or time.time() >= deadline:
            return status
        print(f"  waiting for {len(active)} unfinished jobs: {', '.join(active)}", flush=True)
        time.sleep(max(1.0, min(10.0, deadline - time.time())))


def delete_finished(run_dir: Path, run_id: str, minutes: float) -> tuple[int, list[dict]]:
    """Wait for the run's jobs to finish, then delete their files and the run's uploaded files.

    Only what is BOTH recorded by this run AND owned by the QLMaaS user of the certificate is touched:
      jobs   ids recorded in <run dir>/.qaptiva/qlmaas.json that appear in conn.get_jobs_info()
      files  names recorded by the run, prefixed "<run id>__" (qaptiva_access.upload) and in conn.list_files()
    A job still waiting/running after the limit is NOT cancelled and NOT deleted: it counts as an error."""
    record = qa.read_record(run_dir)
    conn = qa.connect()
    mine, foreign = run_jobs(conn, record)
    report, errors = [], 0
    for job_id in foreign:  # already deleted (a previous cleanup) or not a job of this user: never touched
        entry = {"job_id": job_id, "skipped": "not among this QLMaaS user's jobs (already deleted, or not ours)"}
        print(f"  {entry}", flush=True)
        report.append(entry)
    status = wait_until_finished(conn, mine, minutes)
    for job_id, before in status.items():
        entry = {"job_id": job_id, "status_before": before}
        if is_active(before):
            entry["error"] = f"still unfinished after {minutes:g} min: not deleted"
            errors += 1
        else:
            try:
                entry["deleted"] = bool(conn.get_job(job_id).delete_files())
                errors += not entry["deleted"]
            except Exception as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"
                errors += 1
        print(f"  {entry}", flush=True)
        report.append(entry)

    prefix = qa.upload_prefix(run_id)
    on_server = set(conn.list_files()) if record["files"] else set()
    files = [f for f in record["files"] if f.startswith(prefix) and f in on_server]
    for f in sorted(set(record["files"]) - set(files)):
        report.append({"file": f, "skipped": "not a file of this run on the server"})
        print(f"  file {f} skipped: not a file of this run on the server", flush=True)
    if files and any(is_active(s) for s in status.values()):  # an unfinished job may still need them
        report.append({"files": files, "error": "kept: some jobs of the run are still unfinished"})
        print(f"  uploaded files kept (jobs still unfinished): {', '.join(files)}", flush=True)
    elif files:
        try:
            conn.delete_files(files)
            report.append({"files_deleted": files})
            print(f"  uploaded files deleted: {', '.join(files)}", flush=True)
        except Exception as exc:
            report.append({"files": files, "error": f"{type(exc).__name__}: {exc}"})
            errors += 1
    return errors, report


def action_cleanup(args) -> int:
    run_dir = run_dir_for(args)
    record = qa.read_record(run_dir)
    if not record["jobs"] and not record["files"]:
        print(f"nothing to clean: no QLMaaS jobs or files recorded for {args.run_id} ({qa.record_path(run_dir)})")
        return EXIT_OK
    print(f"cleanup {args.run_id}: {len(record['jobs'])} QLMaaS jobs, {len(record['files'])} uploaded files")
    try:
        errors, report = delete_finished(run_dir, args.run_id, args.wait_minutes)
    except Exception as exc:
        print(f"ERROR: QLMaaS unreachable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_QLMAAS
    record["cleanup"] = {"at": qa.now(), "errors": errors, "items": report}
    path = qa.record_path(run_dir)
    path.write_text(json.dumps(record, indent=2))
    print(f"cleanup finished: {errors} errors")
    return EXIT_QLMAAS if errors else EXIT_OK


def action_status(args) -> int:
    """Read-only: each QLMaaS job of the run with its status, queue position and dates."""
    run_dir = run_dir_for(args)
    record = qa.read_record(run_dir)
    if not record["jobs"]:
        print(f"no QLMaaS jobs recorded for {args.run_id} ({qa.record_path(run_dir)})")
        return EXIT_OK
    try:
        conn = qa.connect()
        owned = own_jobs(conn)
    except Exception as exc:
        print(f"ERROR: QLMaaS unreachable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_QLMAAS
    counts: dict[str, int] = {}
    print(f"status {args.run_id}: {len(record['jobs'])} QLMaaS jobs")
    print(f"  {'job id':<28} {'status':<12} {'queue':>5}  {'circuits':>8}  submitted / started / ended")
    for job in record["jobs"]:
        job_id = job["job_id"]
        info = owned.get(job_id)
        if info is None:
            status, queue, dates = "NOT LISTED", "-", "deleted, or not a job of this QLMaaS user"
        else:
            status = status_name(getattr(info, "status", "?"))
            try:
                queue = conn.get_job(job_id).queue() if is_active(status) else None
            except Exception:
                queue = None
            queue = "-" if queue is None else str(queue)
            dates = " / ".join(str(getattr(info, k, None) or "-") for k in ("submission_date", "starting_date", "ending_date"))
            if getattr(info, "message", None):
                dates += f"  ({info.message})"
        counts[status] = counts.get(status, 0) + 1
        print(f"  {job_id:<28} {status:<12} {queue:>5}  {job.get('circuits', '?'):>8}  {dates}")
    print("summary: " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())))
    failed = sum(n for s, n in counts.items() if s in FAILED)
    if failed:
        print(f"ERROR: {failed} QLMaaS job(s) of {args.run_id} did not finish well", file=sys.stderr)
        return EXIT_QLMAAS
    return EXIT_OK


ACTIONS = {"ping": action_ping, "check": action_check, "run": action_run, "status": action_status,
           "cleanup": action_cleanup}


# --------------------------------------------------------------------------- #
def main() -> int:
    home = Path.home()
    defaults = {
        "scripts_dir": str(home / "qaptiva" / "scripts"), "runs_root": str(home / "qlmaas" / "runs"),
        "max_qubits": "28", "qlmaas_port": "443", "qlmaas_check_host": "false",
        "qlmaas_cert": "~/.qlmaas/qlmaas.cer", "qlmaas_key": "~/.qlmaas/qlmaas.key", "qpu": "LinAlg",
        "wait_minutes": "30",
    }
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=sorted(ACTIONS))
    job = parser.add_argument_group("job (one Control-M job)")
    job.add_argument("--run-id", help="run folder <runs-root>/<run-id>; required for run, status and cleanup")
    job.add_argument("--script", help="script path inside the scripts folder, e.g. qsvm/run_qsvm.py")
    job.add_argument("--script-args", help="arguments for the script; {run_dir} {run_id} {qpu} are replaced")
    job.add_argument("--qpu", help="QPU name, e.g. LinAlg or qat.qpus:LinAlg (default LinAlg)")
    job.add_argument("--qubits", help="qubits the script needs (checked against --max-qubits)")
    job.add_argument("--requirements", help="comma separated: folders/files next to the script or Python modules")
    job.add_argument("--test-circuit", default="false", help="ping: also run a 2-qubit Bell job (true/false)")
    job.add_argument("--wait-minutes", help="cleanup: how long to wait for unfinished jobs (default 30)")
    prof = parser.add_argument_group("connection profile")
    prof.add_argument("--qlmaas-host")
    prof.add_argument("--qlmaas-port")
    prof.add_argument("--qlmaas-cert")
    prof.add_argument("--qlmaas-key")
    prof.add_argument("--qlmaas-check-host")
    prof.add_argument("--max-qubits")
    prof.add_argument("--scripts-dir")
    prof.add_argument("--runs-root")
    args = parser.parse_args()

    # The job type passes every option on every action, possibly empty: empty means "use the default".
    for name, value in vars(args).items():
        if isinstance(value, str):
            setattr(args, name, value.strip() or None)
    for name, value in defaults.items():
        if getattr(args, name) is None:
            setattr(args, name, value)
    for name in ("qlmaas_cert", "qlmaas_key", "scripts_dir", "runs_root"):
        setattr(args, name, os.path.expanduser(getattr(args, name)))
    try:
        args.max_qubits = int(args.max_qubits)
        args.qubits = int(args.qubits) if args.qubits else None
        args.wait_minutes = float(args.wait_minutes)
    except ValueError:
        parser.error("--qubits, --max-qubits and --wait-minutes must be numbers")
    args.test_circuit = qa.truthy(args.test_circuit)
    if not args.qlmaas_host:
        parser.error("--qlmaas-host is required")
    # The connection is passed to qaptiva_access (and to the script) through the environment.
    os.environ.update(QLMAAS_HOST=args.qlmaas_host, QLMAAS_PORT=str(args.qlmaas_port), QLMAAS_CERT=args.qlmaas_cert,
                      QLMAAS_KEY=args.qlmaas_key, QLMAAS_CHECK_HOST=str(args.qlmaas_check_host))
    print(f"qaptiva_job {args.action} run_id={args.run_id} script={args.script} qpu={args.qpu} "
          f"at {qa.now()} (python {sys.executable})", flush=True)
    return ACTIONS[args.action](args)


if __name__ == "__main__":
    sys.exit(main())
