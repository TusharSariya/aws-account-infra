include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  root     = get_repo_root()
  unit     = "live/aws/staging/workloads/lambda/python/paul-reynolds-swim-calendar"
  var_file = mark_as_read("${local.root}/config/environments/aws/staging/paul-reynolds-swim-calendar.tfvars")
  module   = mark_glob_as_read("${local.root}/modules/aws/swimming-calendar/**")
}

terraform {
  # Run from a copy of the whole repository, so that the module's relative path works.
  source = "${local.root}//${local.unit}"

  extra_arguments "var_files" {
    commands           = get_terraform_commands_that_need_vars()
    required_var_files = [local.var_file]
  }

  # CI is already signed in with its own role. The saved plan keeps this for the apply.
  extra_arguments "ci" {
    commands  = ["plan"]
    arguments = get_env("CI", "") == "" ? [] : ["-var", "aws_profile="]
  }
}
