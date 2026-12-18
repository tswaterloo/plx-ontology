#!/bin/bash
# plx-doc-style's runner: stage matched sent-document candidates under the people exclusion
# on the box (metadata scan + candidate blobs only), learn templates on a Spark across all
# cores (the docx/xlsx/pdf parsing and clustering CPU/RAM stay off the box), and atomically
# install templates.json + exemplars back into STATE_DIR/doc-style with shared group perms.
# Falls back to the box only when no Spark is reachable or Spark setup fails (exit 95-97).
# Usage:
#   doc_style.sh [STATE_DIR] [WORK_DIR]
set -uo pipefail
umask 077
here=$(dirname "$(readlink -f "$0")")
root=$(readlink -f "$here/../..")
state=${1:-${PLX_INGEST_STATE:-/data/plx-state}}
work=${2:-/data/scratch/plx-doc-style}
py=${DOC_STYLE_PYTHON:-/data/venv/bin/python3}
spark_run=${DOC_STYLE_SPARK_RUN:-$here/spark_run.sh}
host=${SPARK_HOST:-s7d3d}

sha=${DOC_STYLE_SHA:-}
if [ -z "$sha" ] && [ -r "$root/RELEASE.json" ]; then
  sha=$(python3 - "$root/RELEASE.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["sha"])
PY
  ) || sha=""
fi

bundle="$work/bundle"
back="$work/back"
mkdir -p -m 700 "$work" "$state/doc-style"
cleanup() {
  rm -rf "$bundle"
}
trap cleanup EXIT

if [ -n "$sha" ] && [ "${DOC_STYLE_FORCE_LOCAL:-0}" != 1 ]; then
  rm -rf "$bundle" "$back"
  mkdir -p -m 700 "$bundle" "$back"
  "$py" -m operating.doc_style_mine bundle --state "$state" --out "$bundle"
  bundle_rc=$?
  if [ "$bundle_rc" != 0 ]; then
    exit "$bundle_rc"
  fi
  # The bundle stays on the Spark between runs (no --cleanup-ship): spark_run ships it with
  # rsync -a --delete, so a blob the Spark already holds (content-addressed: blobs/<sha256>)
  # is not sent again and one no longer staged (a document now excluded) is removed there.
  # With --cleanup-ship every run re-sent the whole bundle across AWS: 1.54 GB on 12-16/17 for
  # ~21,700 documents, nearly all unchanged since the day before.
  SPARK_SKIP_LOGIN_CHECK=1 SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-8} \
    SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-40} \
    "$spark_run" --host "$host" --sha "$sha" \
    --state none --pg standby --name plx-doc-style --ship "$bundle" --out "$back" -- \
    /data/venv/bin/python3 -m operating.doc_style_mine learn-bundle \
    --bundle "$bundle" --out "$back"
  rc=$?
  if [ "$rc" = 0 ] && [ -s "$back/templates.json" ]; then
    "$py" -m operating.doc_style_mine install-out \
      --state "$state" --src "$back" --out "$state/doc-style"
    install_rc=$?
    rm -rf "$back"
    exit "$install_rc"
  fi
  rm -rf "$back"
  if [ "$rc" -ne 95 ] && [ "$rc" -ne 96 ] && [ "$rc" -ne 97 ]; then
    exit "$rc"
  fi
  echo "doc_style: Spark $host unavailable (exit $rc); falling back to local box" >&2
fi

cd "$root" || exit 2
exec "$py" -m operating.doc_style_mine learn --state "$state"
