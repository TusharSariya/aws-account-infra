# Foundational inputs for the AWS staging account root only.
# Workload roots have their own files under this directory.

aws_account_id = "992382747916"
region         = "us-east-1"

# Source profile that holds credentials allowed to assume the deploy role.
# Created/owned outside this repo (your ~/.aws/config). See scripts/bootstrap-terraform-deploy-role.sh.
aws_profile = "admin"

# Dedicated execution role assumed by every stack (created by the bootstrap-role script).
terraform_deploy_role_name = "TerraformDeploy"

# GitHub repo that CI runs from — uses GitHub's immutable OIDC subject IDs.
github_owner = "TusharSariya@40722173"
github_repo  = "aws-account-infra@1284389494"

default_tags = {
  managed_by = "opentofu"
  repo       = "aws-account-infra"
}

# AWS Budgets monthly cost alarm.
budget_monthly_limit_usd  = "20"
budget_notification_email = "tushar.sariya77@gmail.com"
governance_alert_email    = "tushar.97@hotmail.com"
