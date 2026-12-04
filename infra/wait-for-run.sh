#!/usr/bin/env bash
#
# Block until the run bundle's STATUS object appears, or give up.
#
# STATUS is written last and separately by the bootstrap, so its presence means
# the bundle beside it is complete. Polling for it is the whole synchronisation
# protocol between the Action and the box — no callback, no GitHub credential on
# the VM. A box that wedges is reported `failed` by its own 75m watchdog, which
# writes STATUS before deleting the VM.

set -Eeuo pipefail

: "${RUN_ID:?}" "${RESULTS_PREFIX:?}"

DEADLINE_MINUTES="${DEADLINE_MINUTES:-80}"
POLL_SECONDS="${POLL_SECONDS:-60}"

TARGET="${RESULTS_PREFIX}/runs/${RUN_ID}/STATUS"
deadline=$((SECONDS + DEADLINE_MINUTES * 60))

echo "waiting for ${TARGET} (up to ${DEADLINE_MINUTES}m)"

while ((SECONDS < deadline)); do
    if STATUS=$(gcloud storage cat "${TARGET}" 2>/dev/null); then
        STATUS=$(tr -d '[:space:]' <<<"${STATUS}")
        echo "run finished after $((SECONDS / 60))m with status: ${STATUS}"
        # `failed` is still collected: a partial bundle carries the lines that
        # did complete, and the console logs are the only record of why the
        # rest did not.
        exit 0
    fi

    # Report progress from the objects already uploaded rather than just
    # sleeping, so a stall is distinguishable from a slow line.
    #
    # ⛔ `|| COUNT=0` IS LOAD-BEARING. Listing an empty prefix exits non-zero,
    # pipefail propagates that through `| wc -l`, the assignment inherits it,
    # and `set -e` then kills the script — INSIDE the wait loop, on the very
    # first pass. The collector is dispatched seconds after the launcher, so
    # the box has uploaded nothing yet and the prefix is always empty on that
    # pass. Seen 2026-08-22 (as `aws s3 ls`): the wait announced "up to 80m"
    # and exited 1 after 1.6 seconds.
    COUNT=$(gcloud storage ls --recursive "${RESULTS_PREFIX}/runs/${RUN_ID}/**" 2>/dev/null | wc -l | tr -d ' ') || COUNT=0
    echo "  $((SECONDS / 60))m elapsed · ${COUNT} objects uploaded so far"
    sleep "${POLL_SECONDS}"
done

echo "::error::no STATUS after ${DEADLINE_MINUTES}m — the VM died before it could report"
exit 1
