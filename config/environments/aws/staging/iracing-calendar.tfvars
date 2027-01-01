aws_account_id  = "992382747916"
region          = "us-east-1"
aws_profile     = "admin"
default_tags    = { managed_by = "opentofu", repo = "aws-account-infra" }
provision_oauth = true

auth_maintenance_enabled = true

# The zip this calendar runs. See apps/lambda/README.md.
release_zip_key = "stable/iracing-calendar/9b9b07ed4efd6e0e1d4ccd3e0bbf0392bb0502f3c625eff863fd3ed151d4d29a.zip"
