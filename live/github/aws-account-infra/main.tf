import {
  to = github_repository.this
  id = var.repository_name
}

# trivy:ignore:AVD-GIT-0003 Managed via dedicated github_repository_vulnerability_alerts.this resource; inline vulnerability_alerts is deprecated in integrations/github v6.
resource "github_repository" "this" {
  # checkov:skip=CKV_GIT_1:Repository is intentionally public so GitHub Advanced Security features (Code Scanning, Secret Scanning, Push Protection) remain free.
  # checkov:skip=CKV_GIT_3:Managed via dedicated github_repository_vulnerability_alerts.this resource; inline vulnerability_alerts is deprecated in integrations/github v6.
  # checkov:skip=CKV2_GIT_1:Default branch protection is enforced via github_repository_ruleset.main_protection (modern rulesets API rather than legacy github_branch_protection).
  name = var.repository_name
  # trivy:ignore:AVD-GIT-0001 Repository is intentionally public so GitHub Advanced Security features (Code Scanning, Secret Scanning, Push Protection) remain free.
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

import {
  to = github_repository_ruleset.main_protection
  id = "${var.repository_name}:${var.main_ruleset_id}"
}

resource "github_repository_ruleset" "main_protection" {
  name        = "main protection"
  repository  = github_repository.this.name
  target      = "branch"
  enforcement = "active"

  conditions {
    ref_name {
      include = ["~DEFAULT_BRANCH"]
      exclude = []
    }
  }

  rules {
    deletion         = true
    non_fast_forward = true

    pull_request {
      dismiss_stale_reviews_on_push     = false
      require_code_owner_review         = false
      require_last_push_approval        = false
      required_approving_review_count   = 0
      required_review_thread_resolution = false
      allowed_merge_methods             = ["merge", "squash", "rebase"]
    }

    required_status_checks {
      strict_required_status_checks_policy = false
      do_not_enforce_on_create             = false

      required_check {
        context = "plan-gate"
      }
      required_check {
        context = "apply-gate"
      }
      required_check {
        context = "units-gate"
      }
      required_check {
        context = "gitleaks"
      }
      required_check {
        context = "dependency-review"
      }
    }
  }
}
