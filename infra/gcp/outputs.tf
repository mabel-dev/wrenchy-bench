output "actions_service_account" {
  description = "GCP_BENCH_SERVICE_ACCOUNT in the workflows"
  value       = google_service_account.actions.email
}

output "launcher_service_account" {
  description = "Passed to deploy-launcher.sh"
  value       = google_service_account.launcher.email
}

output "runner_service_account" {
  description = "Passed to deploy-launcher.sh"
  value       = google_service_account.runner.email
}

output "workload_identity_provider" {
  description = "GCP_WIF_PROVIDER in the workflows"
  value       = "${var.wif_pool}/providers/github"
}

output "opteryx_pat_secret" {
  description = "OPTERYX_PAT_SECRET in collect.yml"
  value       = google_secret_manager_secret.opteryx_pat.secret_id
}

output "bootstrap_url" {
  value = "gs://${google_storage_bucket_object.bootstrap.bucket}/${google_storage_bucket_object.bootstrap.name}"
}

output "bench_bucket" {
  description = "The bench's own bucket (replacing benchmarks/ in opteryx_data)"
  value       = "gs://${google_storage_bucket.bench.name}"
}
