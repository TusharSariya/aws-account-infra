mock_provider "aws" {
  mock_resource "aws_rolesanywhere_trust_anchor" {
    defaults = { arn = "arn:aws:rolesanywhere:us-east-1:992382747916:trust-anchor/11111111-1111-1111-1111-111111111111" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::992382747916:role/homelab/homelab-llm-chat-webui" }
  }
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::992382747916:policy/homelab/homelab-llm-chat-objects" }
  }
}
variables {
  aws_account_id = "992382747916"
  aws_profile    = ""
}
run "chat_storage" {
  command = plan
  assert {
    condition = (
      aws_s3_bucket.chat.bucket_namespace == "account-regional" &&
      !aws_s3_bucket.chat.force_destroy &&
      aws_s3_bucket_public_access_block.chat.restrict_public_buckets &&
      aws_s3_bucket_versioning.chat.versioning_configuration[0].status == "Enabled" &&
      one(aws_s3_bucket_lifecycle_configuration.chat.rule).noncurrent_version_expiration[0].noncurrent_days == 30
    )
    error_message = "Private version retention changed."
  }
  assert {
    condition = (
      jsondecode(aws_iam_policy.webui.policy).Statement[1].Resource == "arn:aws:s3:::homelab-llm-chat-992382747916-us-east-1-an/uploads/*" &&
      !contains(jsondecode(aws_iam_policy.webui.policy).Statement[1].Action, "s3:DeleteObjectVersion")
    )
    error_message = "Workload identity or object permissions changed."
  }
}
