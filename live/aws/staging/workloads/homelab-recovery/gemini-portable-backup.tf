# Identities for scheduled Studio PostgreSQL recovery points under
# v1/catalog/portable/. Null creates nothing and leaves the bucket policy as is.
variable "gemini_portable_backup" {
  description = "Optional public certificate and leaf subject configuration for the Studio portable backup writer, verifier and restore identities."
  type = map(object({
    ca_pem        = string
    allowed_names = set(string)
    enabled       = optional(bool, false)
  }))
  default = null

  validation {
    condition = var.gemini_portable_backup == null ? true : (
      toset(keys(var.gemini_portable_backup)) == toset(["restore", "verifier", "writer"]) &&
      length(distinct([for config in values(var.gemini_portable_backup) : replace(config.ca_pem, "/[[:space:]]+/", "")])) == 3 &&
      alltrue([
        for role, config in var.gemini_portable_backup :
        can(regex("^-----BEGIN CERTIFICATE-----[[:space:]]+[A-Za-z0-9+/=[:space:]]+[[:space:]]+-----END CERTIFICATE-----$", trimspace(config.ca_pem))) &&
        length(config.allowed_names) >= 1 && length(config.allowed_names) <= 2 &&
        alltrue([for name in config.allowed_names : can(regex("^gemini-portable-${role}-[a-z0-9][a-z0-9-]{0,31}$", name))])
      ])
    )
    error_message = "Provide separate public issuers for writer, verifier and restore and one or two exact certificate subjects per identity."
  }
}

locals {
  gemini_portable_backup  = var.gemini_portable_backup == null ? {} : var.gemini_portable_backup
  gemini_portable_prefix  = "v1/catalog/portable/"
  gemini_portable_objects = "${local.gemini_active_bucket_arn}/${local.gemini_portable_prefix}*"
  gemini_portable_keys = [
    "${local.gemini_active_bucket_arn}/${local.gemini_portable_prefix}part-*",
    "${local.gemini_active_bucket_arn}/${local.gemini_portable_prefix}complete-*",
  ]
  gemini_portable_tls = { Bool = { "aws:SecureTransport" = "true" } }
  # No identity may delete or overwrite a recovery point.
  gemini_portable_statements = {
    writer = [
      {
        Effect    = "Allow"
        Action    = "s3:GetBucketVersioning"
        Resource  = [local.gemini_active_bucket_arn]
        Condition = local.gemini_portable_tls
      },
      {
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = local.gemini_portable_keys
        Condition = merge(local.gemini_portable_tls, {
          StringEquals = {
            "s3:if-none-match"                = "*"
            "s3:x-amz-server-side-encryption" = "AES256"
            "s3:x-amz-storage-class"          = "STANDARD"
          }
        })
      },
    ]
    verifier = [
      {
        Effect    = "Allow"
        Action    = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource  = local.gemini_portable_keys
        Condition = local.gemini_portable_tls
      },
    ]
    restore = [
      {
        Effect    = "Allow"
        Action    = "s3:GetObjectVersion"
        Resource  = local.gemini_portable_keys
        Condition = local.gemini_portable_tls
      },
      {
        Effect   = "Allow"
        Action   = "s3:ListBucketVersions"
        Resource = [local.gemini_active_bucket_arn]
        Condition = merge(local.gemini_portable_tls, {
          StringEquals = { "s3:prefix" = "${local.gemini_portable_prefix}complete-" }
        })
      },
    ]
  }
}

resource "aws_rolesanywhere_trust_anchor" "gemini_portable_backup" {
  for_each = local.gemini_portable_backup
  name     = "homelab-gemini-portable-${each.key}"
  enabled  = each.value.enabled

  source {
    source_type = "CERTIFICATE_BUNDLE"
    source_data {
      x509_certificate_data = each.value.ca_pem
    }
  }

  lifecycle {
    precondition {
      condition = var.gemini_active_storage != null && !contains(concat(
        [for config in values(local.gemini_active_identities) : replace(config.ca_pem, "/[[:space:]]+/", "")],
        [for config in values(local.gemini_catalog_backup) : replace(config.ca_pem, "/[[:space:]]+/", "")],
        [try(replace(var.gemini_archive.ca_pem, "/[[:space:]]+/", ""), "")],
      ), replace(each.value.ca_pem, "/[[:space:]]+/", ""))
      error_message = "Portable backup requires the versioned Studio active storage and its own issuers."
    }
  }
}

resource "aws_iam_policy" "gemini_portable_backup" {
  # checkov:skip=CKV_AWS_111:Writes are bounded to the create-only portable recovery key families
  for_each = local.gemini_portable_backup
  name     = "homelab-gemini-portable-${each.key}"
  path     = "/homelab/"
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = local.gemini_portable_statements[each.key]
  })
}

resource "aws_iam_role" "gemini_portable_backup" {
  for_each             = local.gemini_portable_backup
  name                 = "homelab-gemini-portable-${each.key}"
  path                 = "/homelab/"
  permissions_boundary = aws_iam_policy.gemini_portable_backup[each.key].arn

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "rolesanywhere.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"]
      Condition = {
        ArnEquals = { "aws:SourceArn" = aws_rolesanywhere_trust_anchor.gemini_portable_backup[each.key].arn }
        StringEquals = {
          "aws:SourceAccount"               = var.aws_account_id
          "aws:PrincipalTag/x509Subject/CN" = sort(tolist(each.value.allowed_names))
        }
      }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "gemini_portable_backup" {
  for_each   = local.gemini_portable_backup
  role       = aws_iam_role.gemini_portable_backup[each.key].name
  policy_arn = aws_iam_policy.gemini_portable_backup[each.key].arn
}

resource "aws_rolesanywhere_profile" "gemini_portable_backup" {
  for_each         = local.gemini_portable_backup
  name             = "homelab-gemini-portable-${each.key}"
  enabled          = each.value.enabled
  duration_seconds = 900
  role_arns        = [aws_iam_role.gemini_portable_backup[each.key].arn]
}

output "gemini_portable_backup" {
  description = "Roles Anywhere coordinates for protected Studio portable backup credential configuration."
  sensitive   = true
  value = var.gemini_portable_backup == null ? null : { for key in keys(local.gemini_portable_backup) : key => {
    profile      = aws_rolesanywhere_profile.gemini_portable_backup[key].arn
    trust_anchor = aws_rolesanywhere_trust_anchor.gemini_portable_backup[key].arn
    role         = aws_iam_role.gemini_portable_backup[key].arn
  } }
}
