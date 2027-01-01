aws_account_id = "992382747916"
region         = "us-east-1"
aws_profile    = "admin"
default_tags   = { managed_by = "opentofu", repo = "aws-account-infra" }

# The zip this calendar runs. See apps/lambda/README.md.
release_zip_key = "stable/squash-calendar/cd7dec66ce7e14523b282cd2c8b64efae6e84d9c25b2672a6ddac09b14cff628.zip"
