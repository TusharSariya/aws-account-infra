locals {
  bucket = "homelab-llm-chat-${var.aws_account_id}-${var.region}-an"
  arn    = "arn:aws:s3:::${local.bucket}"
}

resource "aws_s3_bucket" "chat" {
  # checkov:skip=CKV_AWS_144:Single-region personal uploads with retained versions
  # checkov:skip=CKV_AWS_18:No dedicated access log sink in this deployment
  # checkov:skip=CKV_AWS_145:Approved SSE-S3 storage without a paid KMS key
  # checkov:skip=CKV2_AWS_62:No downstream object event consumers
  bucket           = local.bucket
  bucket_namespace = "account-regional"
  force_destroy    = false
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = var.region == "us-east-1" && var.aws_account_id == "992382747916"
      error_message = "Use the reviewed account and region."
    }
  }
}

resource "aws_s3_bucket_public_access_block" "chat" {
  bucket                  = aws_s3_bucket.chat.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "chat" {
  bucket = aws_s3_bucket.chat.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

# The approved storage class is SSE-S3. Avoid a recurring customer KMS key charge.
#trivy:ignore:AVD-AWS-0132
resource "aws_s3_bucket_server_side_encryption_configuration" "chat" {
  bucket = aws_s3_bucket.chat.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_versioning" "chat" {
  bucket = aws_s3_bucket.chat.id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_lifecycle_configuration" "chat" {
  bucket     = aws_s3_bucket.chat.id
  depends_on = [aws_s3_bucket_versioning.chat]
  rule {
    id     = "retain-prior-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration { noncurrent_days = 30 }
    abort_incomplete_multipart_upload { days_after_initiation = 7 }
  }
}

resource "aws_s3_bucket_policy" "chat" {
  bucket     = aws_s3_bucket.chat.id
  depends_on = [aws_s3_bucket_public_access_block.chat]
  policy     = templatefile("${path.module}/transport.json.tftpl", { bucket = local.arn })
}

resource "aws_rolesanywhere_trust_anchor" "webui" {
  name    = "homelab-llm-chat"
  enabled = true
  source {
    source_type = "CERTIFICATE_BUNDLE"
    source_data {
      x509_certificate_data = file("${path.module}/ca.pem")
    }
  }
}

resource "aws_iam_policy" "webui" {
  name   = "homelab-llm-chat-objects"
  path   = "/homelab/"
  policy = templatefile("${path.module}/objects.json.tftpl", { bucket = local.arn })
}

resource "aws_iam_role" "webui" {
  name                 = "homelab-llm-chat-webui"
  path                 = "/homelab/"
  permissions_boundary = aws_iam_policy.webui.arn
  assume_role_policy = templatefile("${path.module}/trust.json.tftpl", {
    anchor  = aws_rolesanywhere_trust_anchor.webui.arn
    account = var.aws_account_id
  })
}

resource "aws_iam_role_policy_attachment" "webui" {
  role       = aws_iam_role.webui.name
  policy_arn = aws_iam_policy.webui.arn
}

resource "aws_rolesanywhere_profile" "webui" {
  name             = "homelab-llm-chat-webui"
  enabled          = true
  duration_seconds = 3600
  role_arns        = [aws_iam_role.webui.arn]
}

output "storage" {
  value = {
    bucket  = aws_s3_bucket.chat.id
    anchor  = aws_rolesanywhere_trust_anchor.webui.arn
    role    = aws_iam_role.webui.arn
    profile = aws_rolesanywhere_profile.webui.arn
  }
}
