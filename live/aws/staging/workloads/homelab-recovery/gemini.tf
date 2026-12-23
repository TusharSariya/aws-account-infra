# Optional dedicated issuer. Only the public certificate belongs in OpenTofu.
variable "gemini_archive" {
  type = object({
    bucket                    = string
    ca_pem                    = string
    enabled                   = bool
    verify_incremental_chunks = optional(bool, false)
  })
  default = null
  validation {
    condition = var.gemini_archive == null ? true : (
      can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.gemini_archive.bucket)) &&
      startswith(trimspace(var.gemini_archive.ca_pem), "-----BEGIN CERTIFICATE-----") &&
      endswith(trimspace(var.gemini_archive.ca_pem), "-----END CERTIFICATE-----") &&
      !strcontains(var.gemini_archive.ca_pem, "PRIVATE KEY")
    )
    error_message = "Supply the existing Studio bucket and a dedicated public CA certificate."
  }
}
locals {
  gemini = var.gemini_archive == null ? {} : { studio = var.gemini_archive }
}
resource "aws_rolesanywhere_trust_anchor" "gemini" {
  for_each = local.gemini
  name     = "homelab-gemini-sync"
  enabled  = each.value.enabled
  source {
    source_type = "CERTIFICATE_BUNDLE"
    source_data {
      x509_certificate_data = each.value.ca_pem
    }
  }
}
resource "aws_iam_policy" "gemini" {
  for_each = local.gemini
  name     = "homelab-gemini-upload"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([{
      Effect   = "Allow"
      Action   = "s3:PutObject"
      Resource = ["arn:aws:s3:::${each.value.bucket}/v1/images/*"]
      Condition = {
        StringEquals = { "s3:x-amz-storage-class" = "DEEP_ARCHIVE", "s3:if-none-match" = "*" }
        Bool         = { "aws:SecureTransport" = "true" }
      }
      }, {
      Effect   = "Allow"
      Action   = "s3:PutObject"
      Resource = ["arn:aws:s3:::${each.value.bucket}/v1/catalog/*"]
      Condition = {
        StringEquals = { "s3:x-amz-storage-class" = "STANDARD", "s3:x-amz-server-side-encryption" = "AES256", "s3:if-none-match" = "*" }
        Bool         = { "aws:SecureTransport" = "true" }
      }
      }, {
      # A lost PUT response requires HeadObject to validate a conditional retry.
      Effect    = "Allow"
      Action    = "s3:GetObject"
      Resource  = ["arn:aws:s3:::${each.value.bucket}/v1/images/*"]
      Condition = { Bool = { "aws:SecureTransport" = "true" } }
      }], each.value.verify_incremental_chunks ? [{
      Effect    = "Allow"
      Action    = "s3:GetObjectVersion"
      Resource  = ["arn:aws:s3:::${each.value.bucket}/v1/catalog/chunk-*"]
      Condition = { Bool = { "aws:SecureTransport" = "true" } }
    }] : [])
  })
}
resource "aws_s3_bucket_lifecycle_configuration" "gemini_catalog" {
  for_each = local.gemini
  bucket   = each.value.bucket
  rule {
    id     = "studio-catalog-30-days"
    status = "Enabled"
    filter { prefix = "v1/catalog/" }
    expiration { days = 30 }
  }
  rule {
    id     = "studio-incomplete-uploads"
    status = "Enabled"
    filter { prefix = "" }
    abort_incomplete_multipart_upload { days_after_initiation = 7 }
  }
}
resource "aws_iam_role" "gemini" {
  for_each             = local.gemini
  name                 = "homelab-gemini-sync"
  path                 = "/homelab/"
  permissions_boundary = aws_iam_policy.gemini[each.key].arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "rolesanywhere.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"]
      Condition = {
        ArnEquals    = { "aws:SourceArn" = aws_rolesanywhere_trust_anchor.gemini[each.key].arn }
        StringEquals = { "aws:SourceAccount" = var.aws_account_id, "aws:PrincipalTag/x509Subject/CN" = "gemini-sync" }
      }
    }]
  })
}
resource "aws_iam_role_policy_attachment" "gemini" {
  for_each   = local.gemini
  role       = aws_iam_role.gemini[each.key].name
  policy_arn = aws_iam_policy.gemini[each.key].arn
}
resource "aws_rolesanywhere_profile" "gemini" {
  for_each         = local.gemini
  name             = "homelab-gemini-sync"
  enabled          = each.value.enabled
  duration_seconds = 3600
  role_arns        = [aws_iam_role.gemini[each.key].arn]
}
output "gemini_sync" {
  value = { for k, v in local.gemini : k => {
    profile      = aws_rolesanywhere_profile.gemini[k].arn
    trust_anchor = aws_rolesanywhere_trust_anchor.gemini[k].arn
    role         = aws_iam_role.gemini[k].arn
  } }
}
