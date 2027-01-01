aws_account_id = "992382747916"
region         = "us-east-1"
aws_profile    = "admin"
default_tags   = { managed_by = "opentofu", repo = "aws-account-infra" }

# Initial authenticated sync and both live calendar feeds verified.
schedule_enabled = true

# Bounded live batch and both enriched calendar feeds verified.
history_enabled = true

# The zip this calendar runs. See apps/lambda/README.md.
release_zip_key = "stable/zwift-calendar/603da5109966d6153e4240fad50f97dd84c7affa6949bcd6ff05cc6858c264aa.zip"
