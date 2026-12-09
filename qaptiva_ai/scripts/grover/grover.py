#!/usr/bin/env python3
"""Example script for the job type "AI Qaptiva" (action run): Grover search, no QML.

Searches one marked bit string among 2^n with Grover's algorithm on a remote QLMaaS QPU and prints the
most likely measured states. Only myQLM is needed (no QuantumML, no sklearn).

  oracle:    flips the phase of the target state (X on its '0' bits, multi-controlled Z, X again)
  diffusion: inversion about the mean (H, X, multi-controlled Z, X, H)
  iterations: floor(pi/4 * sqrt(2^n)) unless --iterations is given

Job arguments, e.g.: --target 10110            (5 qubits; AI-Qubits 5)
                     --target 1011 --shots 1000
Output: printed table + <run dir>/results/grover.json. Exit 0 if the target is the most likely state, 1 if not,
2 for bad arguments.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

from qat.lang.AQASM import H, Program, X, Z


def grover_circuit(target: str, iterations: int):
    n = len(target)
    prog = Program()
    reg = prog.qalloc(n)
    qubits = [reg[i] for i in range(n)]
    mcz = Z.ctrl(n - 1)  # controls first, target last

    for q in qubits:
        prog.apply(H, q)
    for _ in range(iterations):
        # oracle: phase -1 on |target>  (qubit 0 is the leftmost character, as printed by myQLM)
        zeros = [q for q, bit in zip(qubits, target) if bit == "0"]
        for q in zeros:
            prog.apply(X, q)
        prog.apply(mcz, *qubits)
        for q in zeros:
            prog.apply(X, q)
        # diffusion: 2|s><s| - 1
        for q in qubits:
            prog.apply(H, q)
            prog.apply(X, q)
        prog.apply(mcz, *qubits)
        for q in qubits:
            prog.apply(X, q)
            prog.apply(H, q)
    return prog.to_circ()


def get_qpu(name: str):
    import qaptiva_access  # in PYTHONPATH when run by the job type

    return qaptiva_access.get_qpu(name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--target", default="10110", help="marked bit string, one character per qubit")
    parser.add_argument("--iterations", type=int, help="Grover iterations (default: optimal)")
    parser.add_argument("--shots", type=int, default=0, help="0 = exact probabilities (default)")
    parser.add_argument("--top", type=int, default=5, help="states to print")
    parser.add_argument("--qpu", default=os.environ.get("QAPTIVA_QPU") or "LinAlg")
    args = parser.parse_args()

    target = args.target.strip()
    if len(target) < 2 or set(target) - {"0", "1"}:
        print(f"ERROR: --target must be a bit string of 2 or more bits such as 10110, got {args.target!r}",
              file=sys.stderr)
        return 2
    n = len(target)
    optimal = math.floor(math.pi / 4 * math.sqrt(2 ** n))
    iterations = optimal if args.iterations is None else args.iterations
    expected = math.sin((2 * iterations + 1) * math.asin(1 / math.sqrt(2 ** n))) ** 2

    circ = grover_circuit(target, iterations)
    print(f"Grover search: {n} qubits, {2 ** n} states, target |{target}>, {iterations} iterations "
          f"(optimal {optimal}), {len(circ.ops)} gates, theoretical success {expected:.4f}", flush=True)

    qpu = get_qpu(args.qpu)
    t0 = time.time()
    result = qpu.submit(circ.to_job(nbshots=args.shots)).join()
    seconds = round(time.time() - t0, 2)

    probs: dict[str, float] = {}
    for sample in result:
        state = str(sample.state).strip("|>")
        p = sample.probability if sample.probability is not None else abs(sample.amplitude) ** 2
        probs[state] = probs.get(state, 0.0) + float(p)
    ranking = sorted(probs.items(), key=lambda kv: kv[1], reverse=True)

    print(f"\n  {'state':<{n + 2}}  probability")
    for state, p in ranking[: args.top]:
        print(f"  |{state}>  {p:.4f}{'   <- target' if state == target else ''}")
    found = ranking[0][0] == target
    print(f"\nmost likely state |{ranking[0][0]}> {'= target: FOUND' if found else '!= target: NOT found'}"
          f" (p = {probs.get(target, 0.0):.4f}, {'exact' if args.shots == 0 else f'{args.shots} shots'}, {seconds} s)")

    run_dir = Path(os.environ.get("QAPTIVA_RUN_DIR") or ".")
    out = run_dir / "results" / "grover.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "run_id": os.environ.get("QAPTIVA_RUN_ID"), "qpu": args.qpu, "qubits": n, "target": target,
        "iterations": iterations, "optimal_iterations": optimal, "shots": args.shots, "gates": len(circ.ops),
        "theoretical_success": round(expected, 6), "target_probability": round(probs.get(target, 0.0), 6),
        "found": found, "seconds": seconds,
        "top": [{"state": s, "probability": round(p, 6)} for s, p in ranking[: args.top]],
    }, indent=2))
    print(f"results: {out}")
    return 0 if found else 1


if __name__ == "__main__":
    sys.exit(main())
