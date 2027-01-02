# Proves the Terragrunt setup and the units workflow. It owns no resources and is never applied.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  root     = get_repo_root()
  var_file = mark_as_read("${local.root}/config/environments/aws/staging/terragrunt-test.tfvars")
}

terraform {
  # Run from a copy of the whole repository, so that paths outside the unit work.
  source = "${local.root}//live/aws/staging/terragrunt-test"

  extra_arguments "var_files" {
    commands           = get_terraform_commands_that_need_vars()
    required_var_files = [local.var_file]
  }
}
