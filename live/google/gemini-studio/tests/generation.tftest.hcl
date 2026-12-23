mock_provider "google" {
  mock_data "google_project" {
    defaults = { number = "123456789012" }
  }

  mock_resource "google_iam_workload_identity_pool" {
    defaults = { name = "projects/123456789012/locations/global/workloadIdentityPools/homelab-gemini" }
  }

  mock_resource "google_service_account" {
    defaults = {
      name  = "projects/fixture-project/serviceAccounts/homelab-gemini@fixture-project.iam.gserviceaccount.com"
      email = "homelab-gemini@fixture-project.iam.gserviceaccount.com"
    }
  }
}

variables {
  project   = "fixture-project"
  jwks_path = "tests/public-jwks.json"
}

run "legacy_only_by_default" {
  command = plan

  assert {
    condition     = length(google_iam_workload_identity_pool_provider.generation) == 0 && length(google_service_account_iam_member.generation) == 0 && output.generation_federation_config == null
    error_message = "The default plan must leave generation federation disabled."
  }

  assert {
    condition     = google_iam_workload_identity_pool_provider.talos.attribute_condition == "assertion.sub == 'system:serviceaccount:homelab-services:gemini-studio'" && jsondecode(output.federation_config["adc.json"]).audience == "//iam.googleapis.com/projects/123456789012/locations/global/workloadIdentityPools/homelab-gemini/providers/talos"
    error_message = "The legacy subject and ADC resource must stay pinned."
  }
}

run "portable_subject_and_audience_are_isolated" {
  command = plan

  variables {
    portable_generation_enabled = true
  }

  assert {
    condition     = google_iam_workload_identity_pool_provider.generation[0].attribute_condition == "assertion.sub == 'system:serviceaccount:homelab-services:gemini-generation'" && toset(google_iam_workload_identity_pool_provider.generation[0].oidc[0].allowed_audiences) == toset(["gemini-generation"])
    error_message = "The portable provider must accept only the approved generation subject and token audience."
  }

  assert {
    condition     = google_iam_workload_identity_pool_provider.talos.attribute_condition == "assertion.sub == 'system:serviceaccount:homelab-services:gemini-studio'" && toset(google_iam_workload_identity_pool_provider.talos.oidc[0].allowed_audiences) == toset(["gemini-studio"])
    error_message = "The generation provider cannot broaden the existing legacy provider."
  }

  assert {
    condition     = google_service_account_iam_member.generation[0].service_account_id == google_service_account_iam_member.federated.service_account_id && google_service_account_iam_member.generation[0].role == "roles/iam.workloadIdentityUser" && google_service_account_iam_member.generation[0].member == "principal://iam.googleapis.com/projects/123456789012/locations/global/workloadIdentityPools/homelab-gemini/subject/system:serviceaccount:homelab-services:gemini-generation"
    error_message = "Only the exact generation principal may use the existing prediction account."
  }

  assert {
    condition     = toset(google_project_iam_custom_role.studio.permissions) == toset(["aiplatform.endpoints.predict", "serviceusage.services.use"]) && jsondecode(output.generation_federation_config["adc.json"]).audience == "//iam.googleapis.com/projects/123456789012/locations/global/workloadIdentityPools/homelab-gemini/providers/talos-generation" && jsondecode(output.generation_federation_config["adc.json"]).credential_source.file == "/identity/token"
    error_message = "The ADC configuration must point to the generation provider with the existing narrow prediction role."
  }
}
