variable "gemini_catalog_backup" {
  description = "Optional public certificate and leaf subject configuration for independent Studio catalog backup identities."
  type = map(object({
    ca_pem        = string
    allowed_names = set(string)
    enabled       = optional(bool, false)
  }))
  default = null

  validation {
    condition = var.gemini_catalog_backup == null ? true : (
      toset(keys(var.gemini_catalog_backup)) == toset(["monitor", "restore", "writer"]) &&
      length(distinct([for config in values(var.gemini_catalog_backup) : replace(config.ca_pem, "/[[:space:]]+/", "")])) == 3 &&
      alltrue([
        for role, config in var.gemini_catalog_backup :
        can(regex("^-----BEGIN CERTIFICATE-----[[:space:]]+[A-Za-z0-9+/=[:space:]]+[[:space:]]+-----END CERTIFICATE-----$", trimspace(config.ca_pem))) &&
        length(config.allowed_names) >= 1 && length(config.allowed_names) <= 2 &&
        alltrue([for name in config.allowed_names : can(regex("^gemini-catalog-${role}-[a-z0-9][a-z0-9-]{0,31}$", name))])
      ])
    )
    error_message = "Provide separate public issuers for writer, monitor and restore and one or two exact certificate subjects per identity."
  }
}

locals {
  gemini_catalog_backup     = var.gemini_catalog_backup == null ? {} : var.gemini_catalog_backup
  gemini_catalog_bucket_arn = local.gemini_active_bucket_arn
  gemini_catalog_chunk_arn  = "${local.gemini_catalog_bucket_arn}/v1/catalog/chunk-*"
  gemini_catalog_marks = [
    "${local.gemini_catalog_bucket_arn}/v1/catalog/full-*.state.json",
    "${local.gemini_catalog_bucket_arn}/v1/catalog/full-*.complete.json",
  ]
  gemini_catalog_versions = concat([
    "${local.gemini_catalog_bucket_arn}/v1/catalog/full-*.complete.json",
    local.gemini_catalog_chunk_arn,
  ], [for digit in range(10) : "${local.gemini_catalog_bucket_arn}/v1/catalog/full-*.${digit}*"])
  gemini_catalog_tls = { Bool = { "aws:SecureTransport" = "true" } }
}

resource "aws_rolesanywhere_trust_anchor" "gemini_catalog_backup" {
  for_each = local.gemini_catalog_backup
  name     = "homelab-gemini-catalog-${each.key}"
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
        [try(replace(var.gemini_archive.ca_pem, "/[[:space:]]+/", ""), "")],
      ), replace(each.value.ca_pem, "/[[:space:]]+/", ""))
      error_message = "Catalog backup requires the versioned Studio active storage and separate backup issuers."
    }
  }
}

resource "aws_iam_policy" "gemini_catalog_backup" {
  # checkov:skip=CKV_AWS_111:Backup writes are bounded to the immutable catalog key families
  for_each = local.gemini_catalog_backup
  name     = "homelab-gemini-catalog-${each.key}"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [{
        Effect    = "Allow"
        Action    = "s3:GetObjectVersion"
        Resource  = each.key == "writer" ? [local.gemini_catalog_chunk_arn] : local.gemini_catalog_versions
        Condition = local.gemini_catalog_tls
      }],
      [for statement in [
        {
          Effect    = "Allow"
          Action    = "s3:GetObject"
          Resource  = local.gemini_catalog_marks
          Condition = local.gemini_catalog_tls
        },
        {
          Effect   = "Allow"
          Action   = "s3:ListBucket"
          Resource = [local.gemini_catalog_bucket_arn]
          Condition = merge(local.gemini_catalog_tls, {
            StringEquals = { "s3:prefix" = "v1/catalog/full-" }
          })
        },
      ] : statement if each.key == "monitor"],
      [for statement in [
        {
          Effect    = "Allow"
          Action    = "s3:GetBucketVersioning"
          Resource  = [local.gemini_catalog_bucket_arn]
          Condition = local.gemini_catalog_tls
        },
        {
          Effect   = "Allow"
          Action   = "s3:PutObject"
          Resource = distinct(concat(local.gemini_catalog_versions, local.gemini_catalog_marks))
          Condition = merge(local.gemini_catalog_tls, {
            StringEquals = {
              "s3:if-none-match"                = "*"
              "s3:x-amz-server-side-encryption" = "AES256"
              "s3:x-amz-storage-class"          = "STANDARD"
            }
          })
        },
      ] : statement if each.key == "writer"]
    )
  })
}

resource "aws_iam_role" "gemini_catalog_backup" {
  for_each             = local.gemini_catalog_backup
  name                 = "homelab-gemini-catalog-${each.key}"
  path                 = "/homelab/"
  permissions_boundary = aws_iam_policy.gemini_catalog_backup[each.key].arn

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "rolesanywhere.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"]
      Condition = {
        ArnEquals = { "aws:SourceArn" = aws_rolesanywhere_trust_anchor.gemini_catalog_backup[each.key].arn }
        StringEquals = {
          "aws:SourceAccount"               = var.aws_account_id
          "aws:PrincipalTag/x509Subject/CN" = sort(tolist(each.value.allowed_names))
        }
      }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "gemini_catalog_backup" {
  for_each   = local.gemini_catalog_backup
  role       = aws_iam_role.gemini_catalog_backup[each.key].name
  policy_arn = aws_iam_policy.gemini_catalog_backup[each.key].arn
}

resource "aws_rolesanywhere_profile" "gemini_catalog_backup" {
  for_each         = local.gemini_catalog_backup
  name             = "homelab-gemini-catalog-${each.key}"
  enabled          = each.value.enabled
  duration_seconds = 900
  role_arns        = [aws_iam_role.gemini_catalog_backup[each.key].arn]
}

output "gemini_catalog_backup" {
  description = "Roles Anywhere coordinates for protected Studio catalog backup credential configuration."
  sensitive   = true
  value = { for key in keys(local.gemini_catalog_backup) : key => {
    profile      = aws_rolesanywhere_profile.gemini_catalog_backup[key].arn
    trust_anchor = aws_rolesanywhere_trust_anchor.gemini_catalog_backup[key].arn
    role         = aws_iam_role.gemini_catalog_backup[key].arn
  } }
}
