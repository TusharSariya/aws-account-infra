variable "portable_generation_enabled" {
  description = "Stage the exact Studio generation caller on the existing Google prediction identity."
  type        = bool
  default     = false
}

locals {
  generation_subject  = "system:serviceaccount:homelab-services:gemini-generation"
  generation_audience = "gemini-generation"
}

resource "google_iam_workload_identity_pool_provider" "generation" {
  count                              = var.portable_generation_enabled ? 1 : 0
  workload_identity_pool_id          = google_iam_workload_identity_pool.studio.workload_identity_pool_id
  workload_identity_pool_provider_id = "talos-generation"
  attribute_mapping                  = { "google.subject" = "assertion.sub" }
  attribute_condition                = "assertion.sub == '${local.generation_subject}'"

  oidc {
    issuer_uri        = google_iam_workload_identity_pool_provider.talos.oidc[0].issuer_uri
    allowed_audiences = [local.generation_audience]
    jwks_json         = jsonencode(local.jwks)
  }
}

resource "google_service_account_iam_member" "generation" {
  count              = var.portable_generation_enabled ? 1 : 0
  service_account_id = google_service_account.studio.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principal://iam.googleapis.com/${google_iam_workload_identity_pool.studio.name}/subject/${local.generation_subject}"
}

output "generation_federation_config" {
  description = "Public ADC configuration for the generation workload. Deploy only with the reviewed portable release."
  value = var.portable_generation_enabled ? {
    project = var.project
    "adc.json" = jsonencode({
      type                              = "external_account"
      audience                          = "//iam.googleapis.com/projects/${data.google_project.studio.number}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.studio.workload_identity_pool_id}/providers/${google_iam_workload_identity_pool_provider.generation[0].workload_identity_pool_provider_id}"
      subject_token_type                = "urn:ietf:params:oauth:token-type:jwt"
      token_url                         = "https://sts.googleapis.com/v1/token"
      service_account_impersonation_url = "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/${google_service_account.studio.email}:generateAccessToken"
      credential_source                 = { file = "/identity/token" }
    })
  } : null
}
