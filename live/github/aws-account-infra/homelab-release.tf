# Argo CD syncs the reviewed merge SHA. Keep it reachable even after a
# squash merge or a PR branch deletion. No actor may move or delete a tag.
resource "github_repository_ruleset" "homelab_releases" {
  name        = "Immutable homelab releases"
  repository  = github_repository.this.name
  target      = "tag"
  enforcement = "active"

  conditions {
    ref_name {
      include = ["refs/tags/homelab-release-*"]
      exclude = []
    }
  }

  rules {
    update   = true
    deletion = true
  }
}
