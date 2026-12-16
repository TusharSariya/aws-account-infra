import {
  to = github_repository.this
  id = var.repository_name
}

resource "github_repository" "this" {
  # checkov:skip=CKV_GIT_1:Repository is intentionally public so GitHub Advanced Security features (Code Scanning, Secret Scanning, Push Protection) remain free.
  name       = var.repository_name
  visibility = "public"

  security_and_analysis {
    secret_scanning {
      status = "enabled"
    }
    secret_scanning_push_protection {
      status = "enabled"
    }
  }

  lifecycle {
    prevent_destroy = true
    ignore_changes = [
      description,
      homepage_url,
      topics,
      has_issues,
      has_discussions,
      has_projects,
      has_wiki,
      allow_merge_commit,
      allow_squash_merge,
      allow_rebase_merge,
      allow_auto_merge,
      delete_branch_on_merge,
      allow_update_branch,
      squash_merge_commit_title,
      squash_merge_commit_message,
      merge_commit_title,
      merge_commit_message,
      archived,
      pages,
      template,
    ]
  }
}

import {
  to = github_repository_vulnerability_alerts.this
  id = var.repository_name
}

resource "github_repository_vulnerability_alerts" "this" {
  repository = github_repository.this.name
}

import {
  to = github_repository_dependabot_security_updates.this
  id = var.repository_name
}

resource "github_repository_dependabot_security_updates" "this" {
  repository = github_repository.this.name
  enabled    = true
  depends_on = [github_repository_vulnerability_alerts.this]
}
