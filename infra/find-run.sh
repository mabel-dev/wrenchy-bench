#!/usr/bin/env bash
#
# Work out which run this collection is for.
#
# Either the caller named it (daily.yml dispatches with the launcher's run id,
# or a human via workflow_dispatch), or we take the newest prefix under runs/.
# Prefixes are ISO timestamps, so lexical order is chronological order.
#
# Reads: RUN_ID (optional) RESULTS_PREFIX
# Writes: run_id to $GITHUB_OUTPUT

set -Eeuo pipefail

: "${RESULTS_PREFIX:?}"

if [[ -n "${RUN_ID:-}" ]]; then
    run_id="${RUN_ID}"
    echo "collecting the run named by the caller: ${run_id}"
else
    # ⛔ ONLY prefixes that are actually run ids. The fallback assumes lexical
    # order is chronological, which holds for `YYYY-MM-DDTHH:MMZ` and for
    # nothing else: any other name sorts by its first character, and letters
    # sort after digits. On 2026-08-23 a leftover `diag3-sf100-…` prefix from a
    # debugging session therefore beat every real run, and the Sunday collector
    # spent its full 80-minute deadline waiting for a STATUS that prefix was
    # never going to have — while the real 0.9.78 run sat uncollected.
    run_id=$(gcloud storage ls "${RESULTS_PREFIX}/runs/" 2>/dev/null |
        sed -e 's:/$::' -e 's:.*/::' |
        grep -E '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z$' |
        sort | tail -1) || true
    if [[ -z "${run_id}" ]]; then
        echo "::error::no runs found under ${RESULTS_PREFIX}/runs/ — did the launcher fire?"
        exit 1
    fi
    echo "collecting the newest run: ${run_id}"
fi

echo "run_id=${run_id}" >>"${GITHUB_OUTPUT:-/dev/stdout}"
