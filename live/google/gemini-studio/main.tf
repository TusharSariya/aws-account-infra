terraform {
  required_version = ">= 1.11"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 7.0"
    }
  }
}

variable "project" {
  type = string
}
variable "jwks_path" {
  type = string
}
provider "google" {
  project = var.project
}
data "google_project" "studio" {
  project_id = var.project
}
locals {
  subject = "system:serviceaccount:homelab-services:gemini-studio"
  jwks    = jsondecode(file(var.jwks_path))
}
resource "google_iam_workload_identity_pool" "studio" {
  workload_identity_pool_id = "homelab-gemini"
  display_name              = "Homelab Gemini"
}
resource "google_iam_workload_identity_pool_provider" "talos" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.studio.workload_identity_pool_id
  workload_identity_pool_provider_id = "talos"
  attribute_mapping                  = { "google.subject" = "assertion.sub" }
  attribute_condition                = "assertion.sub == '${local.subject}'"
  oidc {
    issuer_uri        = "https://10.0.0.231:6443"
    allowed_audiences = ["gemini-studio"]
    jwks_json         = jsonencode(local.jwks)
  }
  lifecycle {
    precondition {
      condition     = length(local.jwks.keys) > 0 && alltrue([for k in local.jwks.keys : !can(k.d) && !can(k.k) && contains(["RSA", "EC"], k.kty)])
      error_message = "Supply public Kubernetes JWKS only."
    }
  }
}
resource "google_service_account" "studio" {
  account_id   = "homelab-gemini"
  display_name = "Homelab Gemini Studio"
}
resource "google_service_account_iam_member" "federated" {
  service_account_id = google_service_account.studio.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principal://iam.googleapis.com/${google_iam_workload_identity_pool.studio.name}/subject/${local.subject}"
}
resource "google_project_iam_custom_role" "studio" {
  role_id     = "homelabGeminiPredict"
  title       = "Homelab Gemini inference"
  permissions = ["aiplatform.endpoints.predict", "serviceusage.services.use"]
}
resource "google_project_iam_member" "studio" {
  project = var.project
  role    = google_project_iam_custom_role.studio.name
  member  = "serviceAccount:${google_service_account.studio.email}"
}
output "federation_config" {
  value = {
    project = var.project
    "adc.json" = jsonencode({
      type                              = "external_account"
      audience                          = "//iam.googleapis.com/projects/${data.google_project.studio.number}/locations/global/workloadIdentityPools/homelab-gemini/providers/talos"
      subject_token_type                = "urn:ietf:params:oauth:token-type:jwt"
      token_url                         = "https://sts.googleapis.com/v1/token"
      service_account_impersonation_url = "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/${google_service_account.studio.email}:generateAccessToken"
      credential_source                 = { file = "/identity/token" }
    })
  }
}
