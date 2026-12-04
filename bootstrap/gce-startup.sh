#!/usr/bin/env bash
#
# GCE startup script for a benchmark run on the opteryx.app fleet's machine
# family (N4A / Google Axion), measuring the Artifact Registry build that
# opteryx.app runs rather than the PyPI wheel. The GCP counterpart of
# bootstrap/user-data.sh, the EC2 runner's script (removed with the AWS stack).
#
# Inputs are instance metadata attributes, not a templated header:
#
#   engine-version   opteryx-core version to install ("latest" or a pin)
#   engine-isa       the build the engine must be: "sve2" (default; the fleet
#                    build) or "base". GAR's aarch64 wheels before the
#                    2026-12-02 ISA ruling (0.10.3 and earlier) are the base
#                    build, byte-identical to PyPI's.
#   harness-ref      git ref of this repo to clone
#   harness-patch    optional gs:// URL of a patch applied on top of the ref,
#                    for trying an uncommitted harness; the run records
#                    harness_dirty=true, so its provenance stays honest
#   corpus-prefix    gs://opteryx_data/benchmarks/v2026-09-skene3
#   results-prefix   gs://… ; the bundle lands in <results-prefix>/runs/<run-id>/
#   run-id           the run identifier
#
# The box holds no GitHub or Opteryx credentials. Its service account can read
# the corpora and the wheel repository, write only under the results prefix,
# and delete only wrenchy-bench-* instances, so that it can remove itself.
# Comparison and publishing happen downstream.
#
# Differences from the EC2 script, and why:
#   - No AWS CLI: Debian's GCE image ships the Google Cloud CLI.
#   - Instance facts come from the GCE metadata server, which answers with
#     resource paths; run_suite.py records the bare names.
#   - The engine comes from Artifact Registry. Its aarch64 wheel is the
#     OPTERYX_TARGET_SVE2 build and has the SAME filename as PyPI's base wheel,
#     so GAR is a named index that uv consults first (first-index strategy:
#     opteryx-core is taken from GAR and never from PyPI), PyPI is the default
#     for anything else, and the suite is run with --require-engine-isa sve2 so
#     a wrong wheel stops the run instead of producing numbers.
#   - A guest shutdown STOPS a GCE VM rather than terminating it, and a stopped
#     VM lingers with its disk. So the box deletes ITSELF when it is done, and
#     its watchdog does the same. Below both, the launcher sets
#     --max-run-duration with DELETE, which GCE enforces from outside the guest
#     — the counterpart of the EC2 CloudWatch kill-switch, needing nothing from
#     a box that may be wedged.
#   - No 16KB user-data ceiling (GCE metadata allows 256KB), but the comments
#     stay short anyway.

set -euo pipefail

export HOME=/root
WORK=/opt/bench
DATA="${WORK}/data"
BUNDLE="${WORK}/bundle"
LOG=/var/log/bench-bootstrap.log

exec > >(tee -a "${LOG}") 2>&1

md() {
    curl -sf --max-time 10 -H "Metadata-Flavor: Google" \
        "http://metadata.google.internal/computeMetadata/v1/$1"
}
attr() { md "instance/attributes/$1" || true; }

ENGINE_VERSION="$(attr engine-version)"; ENGINE_VERSION="${ENGINE_VERSION:-latest}"
ENGINE_ISA="$(attr engine-isa)"; ENGINE_ISA="${ENGINE_ISA:-sve2}"
HARNESS_REF="$(attr harness-ref)"; HARNESS_REF="${HARNESS_REF:-main}"
HARNESS_PATCH="$(attr harness-patch)"
CORPUS_PREFIX="$(attr corpus-prefix)"
RESULTS_PREFIX="$(attr results-prefix)"
RUN_ID="$(attr run-id)"
: "${CORPUS_PREFIX:?corpus-prefix metadata is required}"
: "${RESULTS_PREFIX:?results-prefix metadata is required}"
: "${RUN_ID:?run-id metadata is required}"
RUN_URL="${RESULTS_PREFIX}/runs/${RUN_ID}"

SELF_PROJECT="$(md project/project-id)"
SELF_NAME="$(md instance/name)"
SELF_ZONE="$(md instance/zone)"; SELF_ZONE="${SELF_ZONE##*/}"

# Delete this VM (and its auto-delete boot disk) through the Compute API
# directly. Not `gcloud compute instances delete`: it has no --async, so it
# polls the operation (another permission) while the box is torn down under
# it — and on 2026-12-04 a stray --async made it fail on argument parsing,
# fall through to shutdown, and leave a STOPPED VM behind. The REST call
# returns as soon as the delete is accepted. Shutdown is the fallback if it is
# refused; the VM then sits stopped until removed by hand, which the log says.
self_delete() {
    echo "deleting ${SELF_NAME} (${SELF_ZONE})"
    local token code
    token="$(md instance/service-accounts/default/token \
        | python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')" || token=""
    code="$(curl -s -o /tmp/self-delete.json -w '%{http_code}' --max-time 30 -X DELETE \
        -H "Authorization: Bearer ${token}" \
        "https://compute.googleapis.com/compute/v1/projects/${SELF_PROJECT}/zones/${SELF_ZONE}/instances/${SELF_NAME}")" || code="000"
    if [[ "${code}" == "200" ]]; then
        echo "delete accepted; waiting to be torn down"
        sleep 300
    fi
    echo "WARNING: self-delete answered HTTP ${code}; stopping instead — delete ${SELF_NAME} by hand"
    cat /tmp/self-delete.json 2>/dev/null || true
    shutdown -h now
}

# Report a run that will not finish as failed, unless STATUS is already there.
report_failed() {
    gcloud storage cp --quiet "${LOG}" "${RUN_URL}/bootstrap.log" 2>/dev/null || true
    if ! gcloud storage ls "${RUN_URL}/STATUS" >/dev/null 2>&1; then
        echo "failed" > /tmp/STATUS
        gcloud storage cp --quiet /tmp/STATUS "${RUN_URL}/STATUS" 2>/dev/null || true
    fi
}

# Watchdog first, before anything that could hang: 75m against a ~15m run. It
# runs beside the script rather than signalling it, because bash defers traps
# until a foreground child (the suite) returns — a wedged suite would never let
# the trap run.
(
    sleep 4500
    echo "WATCHDOG: 75m elapsed — reporting failed and deleting the box"
    report_failed
    self_delete
) &

COMPLETED=0
on_exit() {
    trap - EXIT
    if [[ -n "${PROGRESS_PID:-}" ]]; then
        kill "${PROGRESS_PID}" 2>/dev/null || true
    fi
    if [[ "${COMPLETED}" != "1" ]]; then
        echo "FAILED — did not reach the end of the script"
        report_failed
    else
        gcloud storage cp --quiet "${LOG}" "${RUN_URL}/bootstrap.log" 2>/dev/null || true
    fi
    self_delete
}
trap on_exit EXIT

retry_with_timeout() {
    local desc="$1" secs="$2"
    shift 2
    local attempt
    for attempt in 1 2 3; do
        echo "--- ${desc} (attempt ${attempt}/3, ${secs}s bound)"
        if timeout --signal=KILL "${secs}" "$@"; then
            return 0
        fi
        echo "    ${desc} attempt ${attempt} failed or timed out"
        [[ ${attempt} -lt 3 ]] && sleep $((attempt * 5))
    done
    echo "FATAL: ${desc} failed after 3 attempts"
    return 1
}

echo "=== bench ${RUN_ID} · engine ${ENGINE_VERSION} (GAR, ${ENGINE_ISA}) · harness ${HARNESS_REF}${HARNESS_PATCH:+ + patch}"
mkdir -p "${WORK}"

# --- Toolchain ---------------------------------------------------------
gcloud --version | head -1 || { echo "FATAL: no gcloud; nothing downstream can report"; exit 1; }

(
    while true; do
        gcloud storage cp --quiet "${LOG}" "${RUN_URL}/progress.log" 2>/dev/null || true
        sleep 30
    done
) &
PROGRESS_PID=$!

export DEBIAN_FRONTEND=noninteractive
systemctl stop unattended-upgrades.service apt-daily.service apt-daily-upgrade.service 2>/dev/null || true
APT_OPTS=(-o DPkg::Lock::Timeout=120 -qq)
retry_with_timeout "apt update" 180 apt-get "${APT_OPTS[@]}" update
retry_with_timeout "apt install" 180 apt-get "${APT_OPTS[@]}" install -y git curl

retry_with_timeout "uv installer" 60 bash -c 'curl -fsSL https://astral.sh/uv/install.sh | sh'
export PATH="${HOME}/.local/bin:${PATH}"

retry_with_timeout "python 3.14 install" 180 uv python install 3.14
cd "${WORK}"
uv venv --python 3.14 .venv
# shellcheck source=/dev/null
source .venv/bin/activate
PYTHON="${WORK}/.venv/bin/python"

# --- Harness -------------------------------------------------------------
retry_with_timeout "harness clone" 60 bash -c \
    "rm -rf '${WORK}/wrenchy-bench' && git clone --depth 1 --branch '${HARNESS_REF}' \
    https://github.com/mabel-dev/wrenchy-bench.git '${WORK}/wrenchy-bench'"
if [[ -n "${HARNESS_PATCH}" ]]; then
    gcloud storage cp --quiet "${HARNESS_PATCH}" /tmp/harness.patch
    git -C "${WORK}/wrenchy-bench" apply --whitespace=nowarn /tmp/harness.patch
    echo "applied ${HARNESS_PATCH}"
fi

# --- Engine, from Artifact Registry --------------------------------------
if [[ "${ENGINE_VERSION}" == "latest" ]]; then
    PIP_SPEC="opteryx-core"
else
    PIP_SPEC="opteryx-core==${ENGINE_VERSION}"
fi
# The credential goes in uv's per-index environment variables, never in a URL
# or on a command line where a log line could carry it.
UV_INDEX_GAR_USERNAME=oauth2accesstoken
UV_INDEX_GAR_PASSWORD="$(md instance/service-accounts/default/token \
    | python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')"
export UV_INDEX_GAR_USERNAME UV_INDEX_GAR_PASSWORD
retry_with_timeout "opteryx-core install" 180 uv pip install --python "${PYTHON}" \
    --index gar=https://us-east1-python.pkg.dev/mabeldev/opteryx-wheels/simple/ \
    --default-index https://pypi.org/simple \
    "${PIP_SPEC}"
unset UV_INDEX_GAR_PASSWORD

mkdir -p "${DATA}/testdata" "${DATA}/scratch"
"${PYTHON}" -c "import opteryx; print(f'engine {opteryx.__version__}+{opteryx.__build__} from {opteryx.__file__}')"

# --- Corpora -------------------------------------------------------------
sync_corpus() {
    local name="$1" dest="$2"
    echo "--- syncing ${name} -> ${dest}"
    mkdir -p "${dest}"
    gcloud storage rsync --recursive --quiet "${CORPUS_PREFIX}/${name}" "${dest}"
}

sync_corpus tpch_1_rugo      "${DATA}/scratch/tpch_1_rugo"
sync_corpus tpch_10_rugo     "${DATA}/scratch/tpch_10_rugo"
sync_corpus tpch_100_rugo    "${DATA}/scratch/tpch_100_rugo"
sync_corpus job_rugo         "${DATA}/scratch/job_rugo"
sync_corpus h2o_rugo         "${DATA}/scratch/h2o_rugo"
sync_corpus hits_partitioned "${DATA}/scratch/hits_partitioned"
sync_corpus hits_rugo        "${DATA}/scratch/hits_rugo"
sync_corpus hits_skene       "${DATA}/scratch/hits_skene"

# --- Run -------------------------------------------------------------------
export BENCH_INSTANCE_TYPE="$(md instance/machine-type)"
export BENCH_AZ="$(md instance/zone)"
export BENCH_STORAGE="${BENCH_STORAGE:-$(lsblk -ndo ROTA,SIZE "$(findmnt -no SOURCE /)" | tr -s ' ')}"

cd "${DATA}"
"${PYTHON}" "${WORK}/wrenchy-bench/harness/run_suite.py" \
    --data-root "${DATA}" \
    --out "${BUNDLE}" \
    --python "${PYTHON}" \
    --run-id "${RUN_ID}" \
    --require-engine-isa "${ENGINE_ISA}" || echo "suite exited non-zero; publishing what it produced"

# STATUS last and separately: it is what gets polled.
cp "${LOG}" "${BUNDLE}/bootstrap.log" || true
gcloud storage rsync --recursive --quiet --exclude '^STATUS$' "${BUNDLE}" "${RUN_URL}"
gcloud storage cp --quiet "${BUNDLE}/STATUS" "${RUN_URL}/STATUS"

echo "=== complete: ${RUN_URL}/"
COMPLETED=1
