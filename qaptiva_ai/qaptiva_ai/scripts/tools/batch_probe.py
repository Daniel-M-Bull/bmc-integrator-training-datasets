#!/usr/bin/env python3
"""Probe of the QLMaaS batch limit, for the job type "AI Qaptiva" (action run). No requirements.

Each submit() to QLMaaS is one server job: it is queued and scheduled on its own, so sending circuits one by
one pays that overhead per circuit (the VQA problem), while batching pays it once. This script measures both:

  1. Overhead: --single jobs of 1 circuit each, one after the other -> seconds per server job.
  2. Ramp:     batches of --sizes circuits (e.g. 50, 100, 200, ... 5000), each batch a single server job,
               until one fails (or --keep-going). For every batch: circuits, gates, submit time (sending),
               run time (queue + execution), final status and the server message.

Which limit is it? Run the job twice and compare where the first failure appears:
  light circuits  --qubits 4  --depth 1    vs    heavy circuits  --qubits 16 --depth 20
  * fails at the same NUMBER OF CIRCUITS in both          -> limit on circuits per batch
  * fails at the same NUMBER OF GATES (circuits x gates)  -> limit on the size of the request
  * fails after the same NUMBER OF SECONDS                -> limit on the time of a server job (max_time)
  * fails at submit (error, no job id)                    -> the request itself was refused (size/transport)

Results: printed as a table and written to results/batch_probe.json in the run folder.
Job arguments example:  --qubits 4 --depth 1 --sizes 50,100,200,500,1000,2000,5000 --timeout-min 20
Exit codes: 0 probe finished (a failing batch is a finding, not an error) | 50 QLMaaS not reachable at all
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time
from pathlib import Path

from qaptiva_access import get_qpu, now

TERMINAL_OK = ("DONE",)
ACTIVE = ("WAITING", "RUNNING", "IN_BUCKET")


def build_circuit(qubits: int, depth: int, rng: random.Random):
    """Hardware-efficient layer circuit (like a VQA ansatz): RY/RZ on every qubit + CNOT chain, per layer."""
    from qat.lang.AQASM import CNOT, RY, RZ, Program

    prog = Program()
    reg = prog.qalloc(qubits)
    for _ in range(depth):
        for q in range(qubits):
            prog.apply(RY(rng.uniform(0, math.pi)), reg[q])
            prog.apply(RZ(rng.uniform(0, math.pi)), reg[q])
        for q in range(qubits - 1):
            prog.apply(CNOT, reg[q], reg[q + 1])
    return prog.to_circ()


def build_batch(n: int, qubits: int, depth: int, seed: int):
    """n different circuits, each measured as <Z0> (a small result: the request size is what grows)."""
    from qat.core import Batch, Observable, Term

    rng = random.Random(seed)
    obs = Observable(qubits, pauli_terms=[Term(1.0, "Z", [0])])
    jobs = [build_circuit(qubits, depth, rng).to_job("OBS", observable=obs) for _ in range(n)]
    return Batch(jobs=jobs)


def text(status) -> str:
    return str(status).split(".")[-1].upper()


def run_batch(qpu, n: int, args, seed: int) -> dict:
    gates_per_circuit = args.depth * (2 * args.qubits + args.qubits - 1)
    row = {"circuits": n, "qubits": args.qubits, "depth": args.depth, "gates": n * gates_per_circuit}
    t_build = time.time()
    batch = build_batch(n, args.qubits, args.depth, seed)
    row["build_s"] = round(time.time() - t_build, 2)

    t0 = time.time()
    try:
        result = qpu.submit(batch)
    except Exception as exc:  # refused while sending: no server job
        row.update(submit_s=round(time.time() - t0, 2), status="SUBMIT_ERROR", error=f"{type(exc).__name__}: {exc}")
        return row
    row["submit_s"] = round(time.time() - t0, 2)
    parts = getattr(result, "parts", None)  # a split batch (--allow-split): several server jobs
    row["job_id"] = (f"split into {len(parts)} jobs" if parts else getattr(result, "_entry", {}).get("job_id"))

    deadline = time.time() + args.timeout_min * 60
    status = "?"
    while time.time() < deadline:
        try:
            status = text(result.get_status())
        except Exception as exc:
            status = f"STATUS_ERROR {type(exc).__name__}: {exc}"
            break
        if not any(s in status for s in ACTIVE):
            break
        time.sleep(args.poll_s)
    row["run_s"] = round(time.time() - t0, 2)
    row["status"] = status

    if any(s in status for s in ACTIVE):  # our own job, still unfinished: cancel it to free the server
        row["status"] = f"TIMEOUT ({status} after {args.timeout_min:g} min)"
        try:
            row["cancelled"] = bool(result.cancel())
        except Exception as exc:
            row["error"] = f"cancel: {type(exc).__name__}: {exc}"
        return row
    if status in TERMINAL_OK:
        try:
            res = result.join()
            got = len(getattr(res, "results", []) or [])
            row["results"] = got
            if got != n:
                row["status"], row["error"] = "INCOMPLETE", f"{got} results for {n} circuits"
        except Exception as exc:
            row["status"], row["error"] = "RESULT_ERROR", f"{type(exc).__name__}: {exc}"
        return row
    try:  # FAILED / STOPPED / CANCELLED ...: the server says why
        row["error"] = str(result.get_info().message or "")
    except Exception as exc:
        row["error"] = f"no message ({type(exc).__name__})"
    return row


def print_row(r: dict) -> None:
    print(f"{r['circuits']:>7} {r['gates']:>10} {r.get('build_s', 0):>8} {r.get('submit_s', '-'):>9} "
          f"{r.get('run_s', '-'):>8}  {r['status']:<14} {r.get('job_id') or '':<24} {r.get('error', '')}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--qpu", default=os.environ.get("QAPTIVA_QPU") or "LinAlg")
    parser.add_argument("--qubits", type=int, default=4)
    parser.add_argument("--depth", type=int, default=1, help="layers of RY+RZ on every qubit and a CNOT chain")
    parser.add_argument("--single", type=int, default=3, help="jobs of 1 circuit to measure the overhead (0: skip)")
    parser.add_argument("--sizes", default="50,100,200,500,1000,2000,5000")
    parser.add_argument("--timeout-min", type=float, default=20, help="per batch; then it is cancelled")
    parser.add_argument("--poll-s", type=float, default=2)
    parser.add_argument("--keep-going", action="store_true", help="continue after the first failing batch")
    parser.add_argument("--allow-split", action="store_true",
                        help="let qaptiva_access split batches over the request limit (to test the split)")
    args = parser.parse_args()
    sizes = [int(s) for s in args.sizes.split(",") if s.strip()]

    out = {"started_at": now(), "params": vars(args), "single": [], "batches": []}
    try:
        qpu = get_qpu(args.qpu, auto_split=args.allow_split)  # by default the probe must see the limit
    except Exception as exc:
        print(f"ERROR: QLMaaS not reachable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 50
    run_dir = Path(os.environ.get("QAPTIVA_RUN_DIR", "."))
    target = run_dir / "results" / "batch_probe.json"
    target.parent.mkdir(parents=True, exist_ok=True)

    def save():
        out["finished_at"] = now()
        target.write_text(json.dumps(out, indent=2))

    header = f"{'circuits':>7} {'gates':>10} {'build_s':>8} {'submit_s':>9} {'run_s':>8}  {'status':<14} {'job id':<24} error"
    if args.single:
        print(f"\n1. Overhead: {args.single} jobs of 1 circuit ({args.qubits} qubits, depth {args.depth}) on {args.qpu}")
        print(header)
        for i in range(args.single):
            row = run_batch(qpu, 1, args, seed=10_000 + i)
            out["single"].append(row)
            print_row(row)
        done = [r["run_s"] for r in out["single"] if r["status"] in TERMINAL_OK]
        if done:
            out["overhead_s_per_job"] = round(sum(done) / len(done), 2)
            print(f"-> about {out['overhead_s_per_job']} s per server job, whatever its size: "
                  f"1000 circuits one by one = ~{out['overhead_s_per_job'] * 1000 / 60:.0f} min")
        save()

    print(f"\n2. Ramp: one server job per batch ({args.qubits} qubits, depth {args.depth}) on {args.qpu}")
    print(header)
    first_failure = None
    for i, n in enumerate(sizes):
        row = run_batch(qpu, n, args, seed=i)
        out["batches"].append(row)
        print_row(row)
        save()
        if row["status"] not in TERMINAL_OK and first_failure is None:
            first_failure = row
            if not args.keep_going:
                break

    ok = [r for r in out["batches"] if r["status"] in TERMINAL_OK]
    print()
    if ok:
        best = max(ok, key=lambda r: r["circuits"])
        print(f"largest batch OK: {best['circuits']} circuits, {best['gates']} gates, "
              f"{best['run_s']} s ({best['run_s'] / best['circuits']:.3f} s per circuit)")
    if first_failure:
        print(f"first failure: {first_failure['circuits']} circuits, {first_failure['gates']} gates, "
              f"after {first_failure.get('run_s', first_failure.get('submit_s'))} s: "
              f"{first_failure['status']} {first_failure.get('error', '')}")
        out["first_failure"] = first_failure
    else:
        print(f"no failure up to {sizes[-1]} circuits: add larger sizes or heavier circuits (--qubits/--depth)")
    save()
    print(f"results written to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
