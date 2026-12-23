# Configure only through the reviewed recovery stack. Private signing keys and
# leaf credentials are installed out of band in the workload credential store.
variable "gemini_active_storage" {
  description = "Opt-in Studio active storage and public trust configuration. Null creates no resources."
  type = map(object({
    ca_pem        = string
    allowed_names = set(string)
    enabled       = optional(bool, false)
    prefix        = optional(string)
  }))
  default = null

  validation {
    condition = var.gemini_active_storage == null ? true : (
      length(setsubtract(["web", "recovery"], keys(var.gemini_active_storage))) == 0 &&
      length(setsubtract(keys(var.gemini_active_storage), ["web", "recovery", "migration"])) == 0 &&
      length(distinct([for config in values(var.gemini_active_storage) : replace(config.ca_pem, "/[[:space:]]+/", "")])) == length(var.gemini_active_storage) &&
      alltrue([
        for role, config in var.gemini_active_storage :
        can(regex("^-----BEGIN CERTIFICATE-----[[:space:]]+[A-Za-z0-9+/=[:space:]]+[[:space:]]+-----END CERTIFICATE-----$", trimspace(config.ca_pem))) &&
        length(config.allowed_names) >= 1 &&
        # The generation Pod holds its own leaf on the web role. Two current and
        # next subjects each for web and generation keep rotation overlap.
        length([for name in config.allowed_names : name if !startswith(name, "gemini-active-web-generation-")]) <= 2 &&
        length([for name in config.allowed_names : name if startswith(name, "gemini-active-web-generation-")]) <= 2 &&
        (role == "migration"
          ? config.prefix == "v1/active" || config.prefix == "v1/active/sandbox"
        : config.prefix == null) &&
        alltrue([
          for name in config.allowed_names :
          can(regex("^gemini-active-${role}-[a-z0-9][a-z0-9-]{0,31}$", name))
        ])
      ])
    )
    error_message = "Provide separate public issuers and exact, role-specific certificate subjects for web, recovery and optional migration. Each takes one or two subjects, plus up to two generation subjects on web. Only migration sets a prefix: v1/active or v1/active/sandbox."
  }
}

locals {
  gemini_active_identities = var.gemini_active_storage == null ? {} : var.gemini_active_storage
  gemini_active_bucket     = "homelab-gemini-active-${var.aws_account_id}-${var.region}-an"
  gemini_active_bucket_arn = "arn:aws:s3:::${local.gemini_active_bucket}"
  gemini_active_objects = [
    "${local.gemini_active_bucket_arn}/v1/active/*",
    "${local.gemini_active_bucket_arn}/v1/pending/*",
  ]
  # Empty unless the one-time migration identity is configured.
  gemini_migration_prefixes = [
    for role, config in local.gemini_active_identities :
    "${local.gemini_active_bucket_arn}/${config.prefix}" if role == "migration"
  ]
  gemini_migration_objects = [for prefix in local.gemini_migration_prefixes : "${prefix}/*"]
}

resource "aws_s3_bucket" "gemini_active" {
  # checkov:skip=CKV_AWS_144:Single-region storage with retained versions and separate recovery
  # checkov:skip=CKV_AWS_18:No separate paid access log sink
  # checkov:skip=CKV_AWS_145:SSE-S3 avoids a recurring customer KMS key charge
  # checkov:skip=CKV2_AWS_62:No downstream object event consumers
  # Checkov 3.3.19 misses the links to these count-indexed resources.
  # Mocked Tofu CI asserts each control in retain_pending_and_active_versions.
  # checkov:skip=CKV2_AWS_61:Lifecycle is managed by aws_s3_bucket_lifecycle_configuration.gemini_active
  # checkov:skip=CKV2_AWS_6:Public access blocking is managed by aws_s3_bucket_public_access_block.gemini_active
  # checkov:skip=CKV_AWS_21:Versioning is managed by aws_s3_bucket_versioning.gemini_active
  count            = var.gemini_active_storage == null ? 0 : 1
  bucket           = local.gemini_active_bucket
  bucket_namespace = "account-regional"
  force_destroy    = false
}

resource "aws_s3_bucket_public_access_block" "gemini_active" {
  count                   = length(aws_s3_bucket.gemini_active)
  bucket                  = aws_s3_bucket.gemini_active[count.index].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "gemini_active" {
  count  = length(aws_s3_bucket.gemini_active)
  bucket = aws_s3_bucket.gemini_active[count.index].id
  rule { object_ownership = "BucketOwnerEnforced" }
}

#trivy:ignore:AVD-AWS-0132
resource "aws_s3_bucket_server_side_encryption_configuration" "gemini_active" {
  count  = length(aws_s3_bucket.gemini_active)
  bucket = aws_s3_bucket.gemini_active[count.index].id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_versioning" "gemini_active" {
  count  = length(aws_s3_bucket.gemini_active)
  bucket = aws_s3_bucket.gemini_active[count.index].id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_lifecycle_configuration" "gemini_active" {
  count      = length(aws_s3_bucket.gemini_active)
  bucket     = aws_s3_bucket.gemini_active[count.index].id
  depends_on = [aws_s3_bucket_versioning.gemini_active]
  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload { days_after_initiation = 7 }
  }
}

resource "aws_s3_bucket_policy" "gemini_active" {
  count      = length(aws_s3_bucket.gemini_active)
  bucket     = aws_s3_bucket.gemini_active[count.index].id
  depends_on = [aws_s3_bucket_public_access_block.gemini_active]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid       = "DenyBucketDeletion"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteBucket"
        Resource  = local.gemini_active_bucket_arn
      },
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.gemini_active_bucket_arn, "${local.gemini_active_bucket_arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "DenyOtherObjectReaders"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource  = "${local.gemini_active_bucket_arn}/*"
        Condition = {
          ArnNotEquals = { "aws:PrincipalArn" = concat(
            [for role in aws_iam_role.gemini_active : role.arn],
            [for role in aws_iam_role.gemini_catalog_backup : role.arn],
            [for role in aws_iam_role.gemini_portable_backup : role.arn],
          ) }
        }
      },
      {
        Sid       = "DenyOtherObjectWriters"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.gemini_active_bucket_arn}/*"
        Condition = {
          ArnNotEquals = jsondecode(var.gemini_catalog_backup == null && var.gemini_portable_backup == null && length(local.gemini_migration_prefixes) == 0
            ? jsonencode({ "aws:PrincipalArn" = aws_iam_role.gemini_active["web"].arn })
            : jsonencode({ "aws:PrincipalArn" = concat(
              [aws_iam_role.gemini_active["web"].arn],
              [for key, role in aws_iam_role.gemini_active : role.arn if key == "migration"],
              [for key, role in aws_iam_role.gemini_catalog_backup : role.arn if key == "writer"],
              [for key, role in aws_iam_role.gemini_portable_backup : role.arn if key == "writer"],
            ) })
          )
        }
      },
      {
        Sid       = "RequireSSES3"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.gemini_active_bucket_arn}/*"
        Condition = { StringNotEquals = { "s3:x-amz-server-side-encryption" = "AES256" } }
      },
      {
        Sid       = "RequireCreateOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.gemini_active_bucket_arn}/*"
        Condition = { StringNotEquals = { "s3:if-none-match" = "*" } }
      },
      ], [for statement in [
        {
          Sid       = "DenyBackupIdentitiesOnActiveData"
          Effect    = "Deny"
          Principal = "*"
          Action    = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"]
          Resource  = local.gemini_active_objects
          Condition = {
            ArnEquals = { "aws:PrincipalArn" = [for role in aws_iam_role.gemini_catalog_backup : role.arn] }
          }
        },
        {
          Sid       = "DenyOtherCatalogReaders"
          Effect    = "Deny"
          Principal = "*"
          Action    = ["s3:GetObject", "s3:GetObjectVersion"]
          Resource  = "${local.gemini_active_bucket_arn}/v1/catalog/*"
          Condition = {
            ArnNotEquals = { "aws:PrincipalArn" = concat(
              [for role in aws_iam_role.gemini_catalog_backup : role.arn],
              [for role in aws_iam_role.gemini_portable_backup : role.arn],
            ) }
          }
        },
        {
          Sid       = "DenyOtherCatalogWriters"
          Effect    = "Deny"
          Principal = "*"
          Action    = "s3:PutObject"
          Resource  = "${local.gemini_active_bucket_arn}/v1/catalog/*"
          Condition = {
            # A single writer stays a string, as before portable backup existed.
            ArnNotEquals = jsondecode(var.gemini_portable_backup == null
              ? jsonencode({ "aws:PrincipalArn" = try(aws_iam_role.gemini_catalog_backup["writer"].arn, "") })
              : jsonencode({ "aws:PrincipalArn" = concat(
                [for key, role in aws_iam_role.gemini_catalog_backup : role.arn if key == "writer"],
                [for key, role in aws_iam_role.gemini_portable_backup : role.arn if key == "writer"],
              ) })
            )
          }
        },
        ] : statement if var.gemini_catalog_backup != null], [for statement in [
        {
          Sid         = "DenyPortableIdentitiesElsewhere"
          Effect      = "Deny"
          Principal   = "*"
          Action      = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"]
          NotResource = local.gemini_portable_objects
          Condition = {
            ArnEquals = { "aws:PrincipalArn" = [for role in aws_iam_role.gemini_portable_backup : role.arn] }
          }
        },
        {
          Sid       = "DenyOtherPortableReaders"
          Effect    = "Deny"
          Principal = "*"
          Action    = ["s3:GetObject", "s3:GetObjectVersion"]
          Resource  = local.gemini_portable_objects
          Condition = {
            ArnNotEquals = { "aws:PrincipalArn" = [for role in aws_iam_role.gemini_portable_backup : role.arn] }
          }
        },
        {
          Sid       = "DenyOtherPortableWriters"
          Effect    = "Deny"
          Principal = "*"
          Action    = "s3:PutObject"
          Resource  = local.gemini_portable_objects
          Condition = {
            ArnNotEquals = { "aws:PrincipalArn" = try(aws_iam_role.gemini_portable_backup["writer"].arn, "") }
          }
        },
        {
          # Removing a recovery point first requires an administrator to change this policy.
          Sid       = "DenyPortableDeletion"
          Effect    = "Deny"
          Principal = "*"
          Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
          Resource  = local.gemini_portable_objects
        },
    ] : statement if var.gemini_portable_backup != null])
  })
}

resource "aws_rolesanywhere_trust_anchor" "gemini_active" {
  for_each = local.gemini_active_identities
  name     = "homelab-gemini-active-${each.key}"
  enabled  = each.value.enabled
  source {
    source_type = "CERTIFICATE_BUNDLE"
    source_data {
      x509_certificate_data = each.value.ca_pem
    }
  }
}

resource "aws_iam_policy" "gemini_active" {
  # checkov:skip=CKV_AWS_111:Writes are bounded to the two Studio namespaces or one migration prefix
  for_each = local.gemini_active_identities
  name     = "homelab-gemini-active-${each.key}"
  path     = "/homelab/"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [{
        Sid      = "ReadExactVersion"
        Effect   = "Allow"
        Action   = "s3:GetObjectVersion"
        Resource = each.key == "migration" ? local.gemini_migration_objects : local.gemini_active_objects
      }],
      [for statement in [
        {
          # A lost PUT response leaves no VersionId. Resolve it before reading
          # and verifying the exact version. HeadObject uses GetObject.
          Sid      = "ResolveCurrentVersion"
          Effect   = "Allow"
          Action   = "s3:GetObject"
          Resource = each.key == "migration" ? local.gemini_migration_objects : local.gemini_active_objects
        },
        {
          Sid      = "WriteNewStandardObject"
          Effect   = "Allow"
          Action   = "s3:PutObject"
          Resource = each.key == "migration" ? local.gemini_migration_objects : local.gemini_active_objects
          Condition = {
            StringEquals = {
              "s3:if-none-match"                = "*"
              "s3:x-amz-server-side-encryption" = "AES256"
            }
            StringEqualsIfExists = { "s3:x-amz-storage-class" = "STANDARD" }
          }
        },
      ] : statement if each.key != "recovery"],
      [for statement in [
        {
          Sid      = "ReadMigrationTargetVersioning"
          Effect   = "Allow"
          Action   = "s3:GetBucketVersioning"
          Resource = local.gemini_active_bucket_arn
        },
        {
          # IAM wildcards cross "/". The stager writes flat keys, so this keeps a
          # v1/active session out of the sandbox and canary subprefixes.
          Sid      = "DenyNestedMigrationKeys"
          Effect   = "Deny"
          Action   = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"]
          Resource = [for prefix in local.gemini_migration_prefixes : "${prefix}/*/*"]
        },
      ] : statement if each.key == "migration"],
    )
  })
}

resource "aws_iam_role" "gemini_active" {
  for_each             = local.gemini_active_identities
  name                 = "homelab-gemini-active-${each.key}"
  path                 = "/homelab/"
  max_session_duration = 3600
  permissions_boundary = aws_iam_policy.gemini_active[each.key].arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "rolesanywhere.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"]
      Condition = {
        ArnEquals = { "aws:SourceArn" = aws_rolesanywhere_trust_anchor.gemini_active[each.key].arn }
        StringEquals = {
          "aws:SourceAccount"               = var.aws_account_id
          "aws:PrincipalTag/x509Subject/CN" = sort(tolist(each.value.allowed_names))
        }
      }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "gemini_active" {
  for_each   = local.gemini_active_identities
  role       = aws_iam_role.gemini_active[each.key].name
  policy_arn = aws_iam_policy.gemini_active[each.key].arn
}

resource "aws_rolesanywhere_profile" "gemini_active" {
  for_each         = local.gemini_active_identities
  name             = "homelab-gemini-active-${each.key}"
  enabled          = each.value.enabled
  duration_seconds = 900
  role_arns        = [aws_iam_role.gemini_active[each.key].arn]
}

output "gemini_active_storage" {
  description = "Active bucket and Roles Anywhere coordinates for protected credential configuration."
  sensitive   = true
  value = length(aws_s3_bucket.gemini_active) == 0 ? null : {
    bucket = aws_s3_bucket.gemini_active[0].id
    region = var.region
    identities = { for role in keys(local.gemini_active_identities) : role => {
      trust_anchor = aws_rolesanywhere_trust_anchor.gemini_active[role].arn
      profile      = aws_rolesanywhere_profile.gemini_active[role].arn
      role         = aws_iam_role.gemini_active[role].arn
    } }
  }
}
