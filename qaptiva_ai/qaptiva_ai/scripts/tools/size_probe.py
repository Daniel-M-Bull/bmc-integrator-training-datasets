#!/usr/bin/env python3
"""Finds the request-size limit of the QLMaaS server (HTTP 413 Request Entity Too Large), in bytes.
For the job type "AI Qaptiva" (action run). No requirements.

batch_probe.py showed that a batch is refused WHEN SENT (HTTP 413) once its request is too large: the limit is on
bytes, not on time or circuits. This script measures those bytes:

  * It wraps Python's http.client (used underneath by the QLMaaS client) and records the Content-Length of the
    requests made during each submit(): the request body the server accepts or refuses.
  * It bisects the number of circuits n between --lo (accepted) and --hi (refused), with circuits of a fixed shape,
    until hi - lo <= --tol. A refused submit creates no server job; an accepted one is a normal job (recorded for
    cleanup, waited for, result ignored).
  * Result: the largest accepted and the smallest refused request in bytes (the limit is between them), and the
    request size model  bytes = fixed + per_circuit * n  for that circuit shape.

Job arguments examples:
  light:  --qubits 4 --depth 1 --lo 800 --hi 1600 --tol 5
  heavy:  --qubits 12 --depth 10 --lo 100 --hi 200 --tol 1
Results: results/size_probe.json in the run folder.  Exit codes: 0 done | 50 QLMaaS not reachable | 3 no byte count
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import time
from pathlib import Path

from batch_probe import build_batch, text
from qaptiva_access import get_qpu, now

# --------------------------------------------------------------------------- #
# Byte counter on http.client (HTTPConnection and HTTPSConnection, also under urllib3 / requests / thrift)
# --------------------------------------------------------------------------- #
_SEEN: list[int] = []
_orig_putheader = http.client.HTTPConnection.putheader
_orig_send = http.client.HTTPConnection.send
_sent_bytes = [0]


def _putheader(self, header, *values):
    try:
        if str(header).lower() == "content-length" and values:
            _SEEN.append(int(values[0]))
    except (TypeError, ValueError):
        pass
    return _orig_putheader(self, header, *values)


def _send(self, data):
    try:
        _sent_bytes[0] += len(data)
    except TypeError:
        pass
    return _orig_send(self, data)


http.client.HTTPConnection.putheader = _putheader
http.client.HTTPConnection.send = _send


def attempt(qpu, n: int, args, seed: int) -> dict:
    """Submit n circuits; returns the request size and whether the server accepted it."""
    batch = build_batch(n, args.qubits, args.depth, seed)
    _SEEN.clear()
    _sent_bytes[0] = 0
    t0 = time.time()
    row = {"circuits": n}
    try:
        result = qpu.submit(batch)
        row["accepted"] = True
        row["job_id"] = getattr(result, "_entry", {}).get("job_id")
    except Exception as exc:
        row["accepted"] = False
        row["error"] = f"{type(exc).__name__}: {exc}"[:300]
        result = None
    row["submit_s"] = round(time.time() - t0, 2)
    row["request_bytes"] = max(_SEEN) if _SEEN else None   # Content-Length of the largest request of the submit
    row["sent_bytes"] = _sent_bytes[0]                       # everything written on the socket (headers too)
    if result is not None:  # a real job: let it finish so the server stays tidy (cleanup deletes it later)
        deadline = time.time() + args.timeout_min * 60
        while time.time() < deadline and any(s in text(result.get_status()) for s in ("WAITING", "RUNNING", "IN_BUCKET")):
            time.sleep(2)
        row["status"] = text(result.get_status())
    return row


def mib(b) -> str:
    return "-" if b is None else f"{b:,} B ({b / 1048576:.3f} MiB)"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--qpu", default=os.environ.get("QAPTIVA_QPU") or "LinAlg")
    parser.add_argument("--qubits", type=int, default=4)
    parser.add_argument("--depth", type=int, default=1)
    parser.add_argument("--lo", type=int, required=True, help="circuits known to be accepted")
    parser.add_argument("--hi", type=int, required=True, help="circuits known to be refused (413)")
    parser.add_argument("--tol", type=int, default=5, help="stop when hi - lo <= tol circuits")
    parser.add_argument("--timeout-min", type=float, default=10)
    args = parser.parse_args()

    try:
        qpu = get_qpu(args.qpu, auto_split=False)  # the probe must see the 413, not split around it
    except Exception as exc:
        print(f"ERROR: QLMaaS not reachable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 50
    target = Path(os.environ.get("QAPTIVA_RUN_DIR", ".")) / "results" / "size_probe.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    out = {"started_at": now(), "params": vars(args), "attempts": []}

    def record(row):
        out["attempts"].append(row)
        print(f"{row['circuits']:>7}  {'accepted' if row['accepted'] else 'REFUSED':<9} "
              f"{mib(row['request_bytes']):>28}  {row['submit_s']:>6} s  {row.get('job_id') or ''} "
              f"{row.get('status', '')} {row.get('error', '')[:90]}", flush=True)
        out["finished_at"] = now()
        target.write_text(json.dumps(out, indent=2))
        return row

    print(f"size probe: {args.qubits} qubits, depth {args.depth}, bisecting circuits in [{args.lo}, {args.hi}] "
          f"to {args.tol} on {args.qpu}")
    print(f"{'circuits':>7}  {'result':<9} {'request size':>28}  {'submit':>8}  job")
    seed = 0
    lo = record(attempt(qpu, args.lo, args, seed := seed + 1))
    if not lo["accepted"]:
        print("--lo was refused: give a smaller --lo"); return 0
    hi = record(attempt(qpu, args.hi, args, seed := seed + 1))
    for _ in range(4):  # --hi accepted: double it until refused
        if not hi["accepted"]:
            break
        lo, hi = hi, record(attempt(qpu, hi["circuits"] * 2, args, seed := seed + 1))
    if hi["accepted"]:
        print("no refusal found: increase --hi"); return 0
    while hi["circuits"] - lo["circuits"] > args.tol:
        mid = record(attempt(qpu, (lo["circuits"] + hi["circuits"]) // 2, args, seed := seed + 1))
        lo, hi = (mid, hi) if mid["accepted"] else (lo, mid)

    sizes = [(r["circuits"], r["request_bytes"]) for r in out["attempts"] if r["request_bytes"]]
    if len(sizes) < 2 or lo["request_bytes"] is None or hi["request_bytes"] is None:
        print("could not read the request size (no Content-Length seen): the limit is between "
              f"{lo['circuits']} and {hi['circuits']} circuits of this shape")
        return 3
    (n1, b1), (n2, b2) = min(sizes), max(sizes)
    per_circuit = (b2 - b1) / (n2 - n1) if n2 != n1 else float("nan")
    fixed = b1 - per_circuit * n1
    out["summary"] = {
        "largest_accepted": {"circuits": lo["circuits"], "bytes": lo["request_bytes"]},
        "smallest_refused": {"circuits": hi["circuits"], "bytes": hi["request_bytes"]},
        "bytes_per_circuit": round(per_circuit, 1), "fixed_bytes": round(fixed),
        "gates_per_circuit": args.depth * (3 * args.qubits - 1),
    }
    target.write_text(json.dumps(out, indent=2))
    print()
    print(f"largest accepted : {lo['circuits']} circuits = {mib(lo['request_bytes'])}")
    print(f"smallest refused : {hi['circuits']} circuits = {mib(hi['request_bytes'])}")
    print(f"=> the server limit is between {mib(lo['request_bytes'])} and {mib(hi['request_bytes'])}")
    print(f"request size for this shape ~ {fixed:,.0f} + {per_circuit:,.1f} x circuits bytes "
          f"({per_circuit / max(1, args.depth * (3 * args.qubits - 1)):.1f} bytes per gate)")
    print(f"results written to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
