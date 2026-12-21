#!/usr/bin/env bash
#
# Deploy the launcher as a Cloud Run function, from source, the way the
# project's other services are deployed, and let the Actions identity invoke
# it. Run after `terraform apply` in this directory (which creates the
# identities this uses); re-run to ship a change to launcher/main.py.
#
#   infra/gcp/deploy-launcher.sh
#
# The corpus version comes from harness/config.py, so the suite, the publisher
# and the launcher cannot name different corpora.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "${HERE}/../.." && pwd)"

PROJECT=mabeldev
REGION=us-east1
ZONE=us-east1-b
SERVICE=wrenchy-bench-launcher
BUCKET=mabeldev-benchmarks

CORPUS_VERSION="$(python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from harness.config import CORPUS_VERSION; print(CORPUS_VERSION)' "${REPO}")"
LAUNCHER_SA="wrenchy-bench-launcher@${PROJECT}.iam.gserviceaccount.com"
RUNNER_SA="wrenchy-bench-runner@${PROJECT}.iam.gserviceaccount.com"
ACTIONS_SA="wrenchy-bench-actions@${PROJECT}.iam.gserviceaccount.com"

ENV_VARS=(
    "PROJECT=${PROJECT}"
    "ZONE=${ZONE}"
    "RUNNER_SERVICE_ACCOUNT=${RUNNER_SA}"
    "BOOTSTRAP_URL=gs://${BUCKET}/bootstrap/gce-startup.sh"
    "CORPUS_PREFIX=gs://${BUCKET}/${CORPUS_VERSION}"
    "RESULTS_PREFIX=gs://${BUCKET}/results"
    "PATCH_PREFIX=gs://${BUCKET}/patches/"
    "MACHINE_TYPE=n4a-standard-16"
    "ENGINE_VERSION=latest"
    "ENGINE_ISA=sve2"
    "HARNESS_REF=main"
)

# One instance at most: launches are daily, and the in-flight check is only
# race-free if two launches cannot run side by side.
gcloud run deploy "${SERVICE}" \
    --project "${PROJECT}" --region "${REGION}" \
    --source "${HERE}/launcher" \
    --function launch \
    --base-image python313 \
    --service-account "${LAUNCHER_SA}" \
    --no-allow-unauthenticated \
    --min-instances 0 --max-instances 1 --concurrency 1 \
    --timeout 180 --memory 512Mi \
    --set-env-vars "$(IFS=,; echo "${ENV_VARS[*]}")" \
    --update-labels "managed-by=deploy-launcher,commit-sha=$(git -C "${REPO}" rev-parse HEAD)" \
    --quiet

gcloud run services add-iam-policy-binding "${SERVICE}" \
    --project "${PROJECT}" --region "${REGION}" \
    --member "serviceAccount:${ACTIONS_SA}" --role roles/run.invoker \
    --format none

echo "launcher: $(gcloud run services describe "${SERVICE}" --project "${PROJECT}" \
    --region "${REGION}" --format 'value(status.url)')"
