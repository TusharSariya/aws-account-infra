# Settings every Terragrunt unit shares. A change here plans all of them.
terraform_binary              = "tofu"
terraform_version_constraint  = "= 1.11.5"
terragrunt_version_constraint = "= ${local.terragrunt_version}"

locals {
  terragrunt_version = trimspace(file(mark_as_read("${get_parent_terragrunt_dir()}/../.terragrunt-version")))
}

remote_state {
  backend = "s3"

  # Terragrunt must never create or change the bucket or the lock table.
  # disable_init stops plan and apply from doing it, even with --backend-bootstrap.
  disable_init = true

  generate = {
    path      = "backend.terragrunt.tf"
    if_exists = "overwrite_terragrunt"
  }

  config = {
    bucket         = "tofu-state-992382747916-us-east-1"
    region         = "us-east-1"
    dynamodb_table = "tofu-locks"
    encrypt        = true

    # Also keeps an explicit "terragrunt backend bootstrap" from changing the bucket.
    disable_bucket_update = true

    # Each unit writes its key in state.hcl. Never derive it from the folder.
    key = read_terragrunt_config("${get_terragrunt_dir()}/state.hcl").locals.key
  }
}
