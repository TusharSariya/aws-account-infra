# Today's workflow still deploys this unit with plain OpenTofu and backend.tf (#610 switches it).
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  root     = get_repo_root()
  unit     = "live/aws/staging/workloads/lambda/python/squash-calendar"
  var_file = mark_as_read("${local.root}/config/environments/aws/staging/squash-calendar.tfvars")
  module   = mark_glob_as_read("${local.root}/modules/aws/swimming-calendar/**")
}

terraform {
  # Run from a copy of the whole repository, so that the module's relative path works.
  source = "${local.root}//${local.unit}"

  # root.hcl writes the backend into the copy. backend.tf stays for plain OpenTofu.
  exclude_from_copy = ["**/backend.tf"]

  extra_arguments "var_files" {
    commands           = get_terraform_commands_that_need_vars()
    required_var_files = [local.var_file]
  }
}
