#!/usr/bin/env bash
# Run on the existing V3 extraction host after publishing its private snapshot.
set -euo pipefail
umask 077
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
score_dir="${FLIP_SCORE_DIR:-${repo_root}/output/flip-scores}"
destination="${V3_PUBLISH_SSH:-ubuntu@ipronto.net}"
local_snapshot="$(mktemp)"
trap 'rm -f "$local_snapshot"' EXIT

if [[ "${1:-}" == "--refresh" ]]; then
  cd "$repo_root"
  export PYTHONPATH=".:data_service/photo_categorizer:data_service/flip_ui${PYTHONPATH:+:$PYTHONPATH}"
  python3 data_service/photo_categorizer/kitchen_backfill_v3.py refresh
elif [[ $# -ne 0 ]]; then
  echo "usage: $0 [--refresh]" >&2
  exit 2
fi

python3 "${repo_root}/ops/aws/export_public_v3.py" --score-dir "$score_dir" "$local_snapshot"
# Stream into a private temporary file inside the existing policy mount, then
# rename only after a complete, validated transfer. Existing readers see either snapshot.
ssh -T -o BatchMode=yes "$destination" '
  set -eu
  umask 077
  cd /mnt/extra500/flip_finder/buyer-public
  set -a
  . ./compose.env
  set +a
  cd "${BUYER_PUBLISH_INPUT_DIR:?}"
  incoming=$(mktemp .public-v3.XXXXXX)
  trap '\''rm -f "$incoming"'\'' EXIT
  cat > "$incoming"
  python3 /home/ubuntu/home_finder/ops/aws/export_public_v3.py --install "$incoming" public-v3.json
' < "$local_snapshot"
