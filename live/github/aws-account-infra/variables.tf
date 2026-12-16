variable "github_owner" {
  description = "GitHub organization or user owning the repository."
  type        = string
}

variable "repository_name" {
  description = "Name of the GitHub repository whose security settings are managed."
  type        = string
}

variable "main_ruleset_id" {
  description = "Numeric ID of the existing GitHub repository ruleset protecting the default branch."
  type        = number
}
