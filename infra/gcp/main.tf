# Wrenchy Bench on GCP: the runner on the opteryx.app fleet's machine family.
#
# GitHub Actions invokes the launcher (a Cloud Run function, deployed by
# deploy-launcher.sh); the launcher creates one N4A VM; the VM runs the suite,
# writes its bundle under the results prefix and deletes itself. The collector
# reads the bundle. Three identities, each holding only its own step:
#
#   actions   invoke the launcher, read results and the publishing secret
#                                                          (GitHub, via WIF)
#   launcher  create benchmark VMs as the runner           (Cloud Run)
#   runner    read corpora + wheels, write results, delete itself   (the VM)
#
# Actions holds no Compute Engine permission at all: starting a run means
# calling the launcher, which owns the machine type, image, identity and
# kill-switch, as the Lambda did on AWS.
#
# State is local, like infra/main.tf's (both are gitignored).

terraform {
  required_version = ">= 1.6"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

provider "google" {
  project = var.project
  region  = var.region
  # Applied with user credentials (ADC), which carry no quota project: the IAM
  # custom-role and Artifact Registry IAM APIs refuse those with a 403 unless
  # the project is named as the one to bill.
  user_project_override = true
  billing_project       = var.project
}

locals {
  bucket          = google_storage_bucket.bench.name
  results_prefix  = "results/"
  bootstrap_key   = "bootstrap/gce-startup.sh"
  object_path     = "projects/_/buckets/${local.bucket}/objects"
  instance_prefix = "projects/${var.project}/zones/${var.zone}/instances/wrenchy-bench-"
  disk_prefix     = "projects/${var.project}/zones/${var.zone}/disks/wrenchy-bench-"
  github_member   = "principalSet://iam.googleapis.com/${var.wif_pool}/attribute.repository/${var.github_repo}"
}

# ---------------------------------------------------------------------------
# The runner's startup script. Uploaded here, read by the launcher at launch:
# changing what the box runs is an apply, not a redeploy. Outside the results
# prefix, so the runner — which can write there — can never rewrite it.
# ---------------------------------------------------------------------------

resource "google_storage_bucket_object" "bootstrap" {
  bucket       = local.bucket
  name         = local.bootstrap_key
  content      = file("${path.module}/../../bootstrap/gce-startup.sh")
  content_type = "text/x-shellscript"
}

# ---------------------------------------------------------------------------
# The bench's own bucket: corpora, run bundles, the bootstrap and patches.
# Moved out of opteryx_data/benchmarks/ on 2026-12-09: opteryx_data is for
# Opteryx-managed data only, and the bench holds no grant on it. Private, uniform
# access, never public; force_destroy off so a stray destroy cannot take the
# corpora (whose hashes the history depends on) with it.
# ---------------------------------------------------------------------------

resource "google_storage_bucket" "bench" {
  name                        = "mabeldev-benchmarks"
  location                    = upper(var.region)
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  labels                      = { project = "wrenchy-bench" }
}

# ---------------------------------------------------------------------------
# Runner: the VM's identity.
# ---------------------------------------------------------------------------

import {
  # Created by hand on 2026-12-04 for the trial runs.
  to = google_service_account.runner
  id = "projects/${var.project}/serviceAccounts/wrenchy-bench-runner@${var.project}.iam.gserviceaccount.com"
}

resource "google_service_account" "runner" {
  account_id   = "wrenchy-bench-runner"
  display_name = "wrenchy-bench runner"
  description  = "Benchmark VM: reads corpora and wheels, writes results/ only"
}

# Corpora and harness patches are read from the bench bucket, which holds
# nothing but the bench's own files.
resource "google_storage_bucket_iam_member" "runner_read" {
  bucket = local.bucket
  role   = "roles/storage.objectViewer"
  member = google_service_account.runner.member
}

# Results only. objectUser, not objectCreator: the progress log is rewritten
# every 30s, and GCS counts an overwrite as a delete. Confined to the results
# prefix, so a box cannot touch corpora, the bootstrap or anything else.
resource "google_storage_bucket_iam_member" "runner_results" {
  bucket = local.bucket
  role   = "roles/storage.objectUser"
  member = google_service_account.runner.member
  condition {
    title       = "wrenchy-bench-results-only"
    description = "Write only under results/"
    expression  = "resource.name.startsWith(\"${local.object_path}/${local.results_prefix}\")"
  }
}

resource "google_artifact_registry_repository_iam_member" "runner_wheels" {
  project    = var.project
  location   = var.region
  repository = var.wheel_repository
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.runner.member
}

# The box deletes itself when done (a guest shutdown only STOPS a GCE VM).
# Only benchmark VMs and their boot disks, by name.
resource "google_project_iam_custom_role" "self_delete" {
  role_id     = "wrenchyBenchSelfDelete"
  title       = "wrenchy-bench runner self-delete"
  description = "Lets a benchmark VM delete itself and its boot disk"
  permissions = [
    "compute.instances.get",
    "compute.instances.delete",
    "compute.disks.delete",
  ]
}

resource "google_project_iam_member" "runner_self_delete" {
  project = var.project
  role    = google_project_iam_custom_role.self_delete.id
  member  = google_service_account.runner.member
  condition {
    title       = "wrenchy-bench-instances-only"
    description = "Only wrenchy-bench-* instances and disks in the runner's zone"
    expression  = "resource.name.startsWith(\"${local.instance_prefix}\") || resource.name.startsWith(\"${local.disk_prefix}\")"
  }
}

# ---------------------------------------------------------------------------
# Launcher: the Cloud Run function's identity.
# ---------------------------------------------------------------------------

resource "google_service_account" "launcher" {
  account_id   = "wrenchy-bench-launcher"
  display_name = "wrenchy-bench launcher"
  description  = "Creates benchmark VMs as wrenchy-bench-runner; nothing else"
}

resource "google_project_iam_custom_role" "launcher" {
  role_id     = "wrenchyBenchLauncher"
  title       = "wrenchy-bench launcher"
  description = "Create a benchmark VM with a boot disk, external IP, labels and metadata"
  permissions = [
    "compute.instances.create",
    "compute.instances.get",
    "compute.instances.list",
    "compute.instances.setLabels",
    "compute.instances.setMetadata",
    "compute.instances.setServiceAccount",
    "compute.disks.create",
    "compute.disks.setLabels",
    "compute.networks.use",
    "compute.networks.useExternalIp",
    "compute.subnetworks.use",
    "compute.subnetworks.useExternalIp",
    "compute.zoneOperations.get",
  ]
}

resource "google_project_iam_member" "launcher" {
  project = var.project
  role    = google_project_iam_custom_role.launcher.id
  member  = google_service_account.launcher.member
}

# The launcher may give a VM the runner's identity, and no other.
resource "google_service_account_iam_member" "launcher_acts_as_runner" {
  service_account_id = google_service_account.runner.name
  role               = "roles/iam.serviceAccountUser"
  member             = google_service_account.launcher.member
}

resource "google_storage_bucket_iam_member" "launcher_bootstrap" {
  bucket = local.bucket
  role   = "roles/storage.objectViewer"
  member = google_service_account.launcher.member
  condition {
    title       = "wrenchy-bench-bootstrap-only"
    description = "Read the runner's startup script"
    expression  = "resource.name == \"${local.object_path}/${local.bootstrap_key}\""
  }
}

# ---------------------------------------------------------------------------
# Actions: GitHub's identity, via the org's existing workload identity pool.
# No key anywhere. Run invoker on the launcher is granted by
# deploy-launcher.sh, because the service exists only after it deploys.
# ---------------------------------------------------------------------------

resource "google_service_account" "actions" {
  account_id   = "wrenchy-bench-actions"
  display_name = "wrenchy-bench GitHub Actions"
  description  = "mabel-dev/wrenchy-bench workflows: invoke the launcher, read results"
}

# Scoped to this repository, as the AWS role's `sub` condition was.
resource "google_service_account_iam_member" "actions_wif" {
  service_account_id = google_service_account.actions.name
  role               = "roles/iam.workloadIdentityUser"
  member             = local.github_member
}

# Read result objects, and list the bucket to find them. Listing is checked
# against the bucket itself, hence the second clause.
resource "google_storage_bucket_iam_member" "actions_results" {
  bucket = local.bucket
  role   = "roles/storage.objectViewer"
  member = google_service_account.actions.member
  condition {
    title       = "wrenchy-bench-results-read"
    description = "Read results/ and list the bucket"
    expression  = "resource.name.startsWith(\"${local.object_path}/${local.results_prefix}\") || resource.type == \"storage.googleapis.com/Bucket\""
  }
}

# The opteryx.app client credentials the collector publishes telemetry with
# ({"client_id", "client_secret"}). Terraform owns the secret and who may read
# it; the value is added out of band (`gcloud secrets versions add`), so it is
# never in the plan or the state. Copied from AWS Secrets Manager
# (ichnos/opteryx-pat, which ichnos still owns) on 2026-12-04.
resource "google_secret_manager_secret" "opteryx_pat" {
  secret_id = "wrenchy-bench-opteryx-pat"
  labels    = { project = "wrenchy-bench" }
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "actions_opteryx_pat" {
  secret_id = google_secret_manager_secret.opteryx_pat.id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.actions.member
}
