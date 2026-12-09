#!/usr/bin/env python3
"""Example script for the job type "AI Qaptiva" (action run): the QSVM PoC.

Run folder (prepared by the old job type's fetch from OneLake): data/train.csv, data/test.csv,
data/preprocessing_meta.json, qaptiva.json. Next to this script: qaptiva_check.py, qaptiva_qml.py,
qsvm_core.py and QuantumML/ (the job checks them with Requirements "QuantumML, sklearn").

  1. qaptiva_check.py: data preprocessed? qaptiva.json valid? task and qubits compatible?  -> exit 10 / 20 / 30
  2. qaptiva_qml.py:   QSVM with the remote QLMaaS QPU (qaptiva_access.get_qpu) + classical baseline -> exit 40
  3. The QLMaaS jobs of the run go into results/metrics.json ("details" -> "qlmaas"), read by Fabric.

Job arguments: --run-dir {run_dir}
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import qaptiva_access
import qaptiva_check
import qaptiva_qml
import qsvm_core as core


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True, type=Path)
    args = parser.parse_args()

    sys.argv = ["qaptiva_check.py", "--run-dir", str(args.run_dir)]
    code = qaptiva_check.main()
    if code != core.EXIT_OK:
        return code

    qaptiva_qml.build_qpu = qaptiva_access.get_qpu  # the only change: the QPU is remote on QLMaaS
    sys.argv = ["qaptiva_qml.py", "--run-dir", str(args.run_dir)]
    code = qaptiva_qml.main()

    results = args.run_dir / core.RESULTS_DIR
    target = results / (core.METRICS_FILE if code == core.EXIT_OK else qaptiva_qml.ERROR_FILE)
    if target.exists():
        data = core.read_json(target)
        trace = {"jobs": qaptiva_access.jobs()}
        trace["n_jobs"] = len(trace["jobs"])
        trace["circuits"] = sum(j["circuits"] for j in trace["jobs"])
        if code == core.EXIT_OK:
            data.setdefault("details", {})["qlmaas"] = trace
        else:
            data["qlmaas"] = trace
        core.write_json(target, data)
    return code


if __name__ == "__main__":
    sys.exit(main())
