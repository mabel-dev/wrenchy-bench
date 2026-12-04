variable "project" {
  type    = string
  default = "mabeldev"
}

variable "region" {
  description = "Where the fleet, the corpora bucket and the wheel repository are"
  type        = string
  default     = "us-east1"
}

variable "zone" {
  description = "The runner's zone; the fleet runs in us-east1-b"
  type        = string
  default     = "us-east1-b"
}

variable "github_repo" {
  description = "owner/repo allowed to act as the Actions service account"
  type        = string
  default     = "mabel-dev/wrenchy-bench"
}

variable "wif_pool" {
  description = "The org's GitHub workload identity pool (its provider admits mabel-dev only)"
  type        = string
  default     = "projects/762690895289/locations/global/workloadIdentityPools/github"
}

variable "wheel_repository" {
  description = "Artifact Registry Python repository holding the SaaS opteryx-core wheels"
  type        = string
  default     = "opteryx-wheels"
}
