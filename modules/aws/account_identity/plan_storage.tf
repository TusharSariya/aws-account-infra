# Saved OpenTofu plans (ADR 00007). Plans can contain secrets and any pull request
# job can use the plan role, so that role may add a plan and do nothing else with it.
# Key layout: <pull request>/<commit>/<unit>/<plan id>.tfplan. Nothing sensitive
# goes in a key or in object metadata, because the plan role can list both.

resource "aws_s3_bucket" "plans" {
  # checkov:skip=CKV_AWS_18:Access logs for plans that live a few days are not worth a second bucket.
  # checkov:skip=CKV_AWS_21:Unversioned on purpose, so that expiry really deletes a plan.
  # checkov:skip=CKV_AWS_144:A lost plan is made again, so cross-region replication is unused.
  # checkov:skip=CKV_AWS_145:AES256 like the state bucket; a dedicated CMK would add a monthly KMS charge.
  # checkov:skip=CKV2_AWS_62:Event notifications are unused.
  bucket = "tofu-plans-${var.aws_account_id}-${var.region}"
}

#trivy:ignore:AVD-AWS-0132 AES256 like the state bucket; a dedicated CMK would add a monthly KMS charge.
resource "aws_s3_bucket_server_side_encryption_configuration" "plans" {
  # checkov:skip=CKV2_AWS_67:AES256 has no customer key to rotate.
  bucket = aws_s3_bucket.plans.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "plans" {
  bucket                  = aws_s3_bucket.plans.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "plans" {
  bucket = aws_s3_bucket.plans.id

  rule {
    id     = "expire-saved-plans"
    status = "Enabled"
    filter {}
    expiration {
      days = 7
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

data "aws_iam_policy_document" "plans_bucket" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.plans.arn, "${aws_s3_bucket.plans.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }

  # A write must send If-None-Match, which S3 refuses when the name is taken.
  # ObjectCreationOperation leaves out the first steps of a multipart upload,
  # which cannot send the header. CopyObject cannot pass this at all.
  statement {
    sid       = "DenyOverwrite"
    effect    = "Deny"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.plans.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Null"
      variable = "s3:if-none-match"
      values   = ["true"]
    }
    condition {
      test     = "Bool"
      variable = "s3:ObjectCreationOperation"
      values   = ["true"]
    }
  }

  # The plan role's ReadOnlyAccess would otherwise let it read every plan.
  statement {
    sid       = "DenyPlanRoleReadAndDelete"
    effect    = "Deny"
    actions   = ["s3:GetObject*", "s3:DeleteObject*"]
    resources = ["${aws_s3_bucket.plans.arn}/*"]
    principals {
      type        = "AWS"
      identifiers = [aws_iam_role.github_plan.arn]
    }
  }
}

resource "aws_s3_bucket_policy" "plans" {
  bucket     = aws_s3_bucket.plans.id
  policy     = data.aws_iam_policy_document.plans_bucket.json
  depends_on = [aws_s3_bucket_public_access_block.plans]
}

# The apply role already has AdministratorAccess.
data "aws_iam_policy_document" "plan_storage" {
  statement {
    sid       = "AddPlan"
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.plans.arn}/*"]
  }
}

resource "aws_iam_role_policy" "plan_storage" {
  name   = "tofu-plan-storage"
  role   = aws_iam_role.github_plan.id
  policy = data.aws_iam_policy_document.plan_storage.json
}
