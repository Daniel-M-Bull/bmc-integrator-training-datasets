#!/bin/bash
# Installs the job type "AI Qaptiva" runtime on the Control-M agent (run as ctmagent):
#
#   curl -fsSL https://raw.githubusercontent.com/Daniel-M-Bull/bmc-integrator-training-datasets/main/qaptiva_ai/deploy.sh -o /tmp/qaptiva_deploy.sh && bash /tmp/qaptiva_deploy.sh [git ref]
#
#   1. Downloads bin/, lib/ and scripts/ of qaptiva_ai/ from GitHub at <git ref> (default main).
#   2. Example qsvm: copies its science files and QuantumML/ from the working setup ~/qlmaas/code (read only).
#   3. Replaces ~/qaptiva atomically; a previous ~/qaptiva is kept as ~/qaptiva.bak.<timestamp>.
# Nothing in ~/qlmaas (the job type "AI Qaptiva QLMaaS" in production) is modified. No secret is downloaded.
set -euo pipefail

REF=${1:-main}
BASE=https://raw.githubusercontent.com/Daniel-M-Bull/bmc-integrator-training-datasets/$REF/qaptiva_ai
DEST=${QAPTIVA_DEST:-$HOME/qaptiva}
SRC_CODE=$HOME/qlmaas/code
PY=$HOME/qlmaas/venv/bin/python
FILES="bin/qaptiva_job.sh lib/qaptiva_job.py lib/qaptiva_access.py scripts/qsvm/run_qsvm.py scripts/tools/batch_probe.py scripts/tools/size_probe.py scripts/grover/grover.py"

TMP=$(mktemp -d "$HOME/.qaptiva_deploy.XXXXXX")
trap 'rm -rf "$TMP"' EXIT

echo "== download $BASE"
for f in $FILES; do
  mkdir -p "$TMP/$(dirname "$f")"
  curl -fsSL "$BASE/$f" -o "$TMP/$f"
  echo "  $f $(wc -c < "$TMP/$f") bytes"
done
chmod 755 "$TMP/bin/qaptiva_job.sh"

echo "== example qsvm: science files and QuantumML from $SRC_CODE"
for f in qaptiva_check.py qaptiva_qml.py qsvm_core.py QuantumML; do
  cp -r "$SRC_CODE/$f" "$TMP/scripts/qsvm/"
  echo "  scripts/qsvm/$f"
done

echo "== syntax check with $PY"
"$PY" - "$TMP" <<'EOF'
import ast, pathlib, sys
root = pathlib.Path(sys.argv[1])
for p in sorted(root.glob("lib/*.py")) + sorted(root.glob("scripts/*/*.py")):
    ast.parse(p.read_text())
    print("  ok", p.relative_to(root))
EOF
bash -n "$TMP/bin/qaptiva_job.sh" && echo "  ok bin/qaptiva_job.sh"

if [ -d "$DEST" ]; then
  BAK="$DEST.bak.$(date +%Y%m%d%H%M%S)"
  mv "$DEST" "$BAK"
  echo "== previous version kept in $BAK"
fi
mv "$TMP" "$DEST"
trap - EXIT
echo "== installed in $DEST (ref $REF)"
find "$DEST" -path "$DEST/scripts/qsvm/QuantumML" -prune -o -type f -print | sort | sed "s|$DEST/|  |"
