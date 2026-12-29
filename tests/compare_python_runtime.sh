#!/usr/bin/env bash
# Compare exact synthetic output using the same fixture and pytest install.
set -euo pipefail
baseline=${1:?supply the local stock baseline image}
candidate=${2:?supply the local candidate image}
deps=$(realpath "${3:?supply the directory containing pure-Python pytest dependencies}")
output=${4:?supply an evidence output directory}
fixture=$(realpath "$(dirname "$0")/test_python_runtime_parity.py")
mkdir -p "$output/baseline" "$output/candidate"

replay() {
  docker run --rm --network none --read-only --tmpfs /tmp:exec \
    --mount "type=bind,src=$fixture,dst=/parity/test_python_runtime_parity.py,readonly" \
    --mount "type=bind,src=$deps,dst=/test-deps,readonly" \
    -e PYTHONPATH=/test-deps:/py_app -e MPLCONFIGDIR=/tmp/matplotlib \
    -e TZ=Asia/Seoul -e PYTHONHASHSEED=0 -e OPENBLAS_NUM_THREADS=1 \
    -e ki_app_key=test_key -e ki_app_secret_key=test_secret -e account_number=test_account \
    -e TELEGRAM_BOT_TOKEN=test_bot_token -e TELEGRAM_CHAT_ID=test_chat_id \
    -e STOCK_PARITY_OUTPUT=/tmp/evidence --entrypoint sh "$1" -ec '
      mkdir /tmp/evidence
      python -B -m pytest -q -p no:cacheprovider --basetemp=/tmp/parity-work \
        /parity/test_python_runtime_parity.py >&2
      cd /tmp/evidence
      tar -cf - backtest.json exits.json krw-diagnostics.json krw.json stock.json
    ' | tar -xf - -C "$2"
}

replay "$baseline" "$output/baseline"
replay "$candidate" "$output/candidate"
diff -ru "$output/baseline" "$output/candidate"
echo "Exact offline runtime parity confirmed."
