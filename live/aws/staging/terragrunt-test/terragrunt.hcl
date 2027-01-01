# Proves the Terragrunt setup. It owns no resources and is never applied.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

terraform {
  extra_arguments "var_files" {
    commands           = get_terraform_commands_that_need_vars()
    required_var_files = ["${get_repo_root()}/config/environments/aws/staging/terragrunt-test.tfvars"]
  }
}
