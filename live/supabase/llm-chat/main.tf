# Existing production project. The deployed name and S3 state key are stable.
terraform {
  required_version = ">= 1.11.5"
  required_providers {
    supabase = {
      source  = "supabase/supabase"
      version = "1.12.1"
    }
  }
}

variable "organization_id" {
  type = string
}

variable "database_password" {
  type      = string
  sensitive = true
  ephemeral = true
  validation {
    condition     = length(var.database_password) >= 32
    error_message = "Supply the dedicated project administrator secret."
  }
}

resource "supabase_project" "app" {
  organization_id              = var.organization_id
  name                         = "homelab-llm-chat"
  region                       = "us-east-1"
  database_password_wo         = var.database_password
  database_password_wo_version = 1
  lifecycle {
    prevent_destroy = true
  }
}

resource "supabase_settings" "database" {
  project_ref     = supabase_project.app.id
  ssl_enforcement = true
  lifecycle {
    prevent_destroy = true
  }
}

output "project_ref" {
  value = supabase_project.app.id
}
