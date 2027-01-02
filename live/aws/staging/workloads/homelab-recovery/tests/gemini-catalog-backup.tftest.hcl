mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::123456789012:policy/mock-policy" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/homelab/mock-role" }
  }
  mock_resource "aws_rolesanywhere_trust_anchor" {
    defaults = { arn = "arn:aws:rolesanywhere:us-east-1:123456789012:trust-anchor/11111111-1111-1111-1111-111111111111" }
  }
}

variables {
  aws_account_id                 = "123456789012"
  region                         = "us-east-1"
  aws_profile                    = ""
  create_backup_identity         = false
  backup_certificate_common_name = "homelab-backup-uploader-fixture"
  gemini_active_storage = {
    web = {
      ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
      allowed_names = ["gemini-active-web-current"]
    }
    recovery = {
      ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
      allowed_names = ["gemini-active-recovery-current"]
    }
  }
}

run "catalog_backup_off_by_default" {
  command = plan

  assert {
    condition = (
      length(aws_rolesanywhere_trust_anchor.gemini_catalog_backup) == 0 &&
      length(aws_rolesanywhere_profile.gemini_catalog_backup) == 0 &&
      length(aws_iam_role.gemini_catalog_backup) == 0 &&
      length(aws_iam_policy.gemini_catalog_backup) == 0 &&
      length(output.gemini_catalog_backup) == 0
    )
    error_message = "Legacy and active storage retain their existing identity behavior by default."
  }
}

run "catalog_backup_separates_three_roles" {
  command = apply

  variables {
    gemini_catalog_backup = {
      writer = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd3JpdGVy\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-catalog-writer-current"]
      }
      monitor = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbW9uaXRvcg==\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-catalog-monitor-current", "gemini-catalog-monitor-next"]
      }
      restore = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVzdG9yZQ==\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-catalog-restore-current"]
      }
    }
  }

  assert {
    condition = alltrue([for name, role in aws_iam_role.gemini_catalog_backup :
      role.name == "homelab-gemini-catalog-${name}" &&
      aws_rolesanywhere_trust_anchor.gemini_catalog_backup[name].name == role.name &&
      aws_rolesanywhere_profile.gemini_catalog_backup[name].name == role.name &&
      role.permissions_boundary == aws_iam_policy.gemini_catalog_backup[name].arn &&
      aws_iam_role_policy_attachment.gemini_catalog_backup[name].policy_arn == role.permissions_boundary &&
      toset(aws_rolesanywhere_profile.gemini_catalog_backup[name].role_arns) == toset([role.arn]) &&
      aws_rolesanywhere_profile.gemini_catalog_backup[name].duration_seconds == 900 &&
      !aws_rolesanywhere_profile.gemini_catalog_backup[name].enabled &&
      !aws_rolesanywhere_trust_anchor.gemini_catalog_backup[name].enabled &&
      jsondecode(role.assume_role_policy).Statement[0].Principal.Service == "rolesanywhere.amazonaws.com" &&
      jsondecode(role.assume_role_policy).Statement[0].Condition.ArnEquals["aws:SourceArn"] == aws_rolesanywhere_trust_anchor.gemini_catalog_backup[name].arn &&
      jsondecode(role.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "123456789012" &&
      toset(jsondecode(role.assume_role_policy).Statement[0].Condition.StringEquals["aws:PrincipalTag/x509Subject/CN"]) == toset(var.gemini_catalog_backup[name].allowed_names)
    ])
    error_message = "Each role must use its distinct anchor, exact subjects, disabled profile, and attached permission boundary."
  }

  assert {
    condition = (
      toset([for statement in jsondecode(aws_iam_policy.gemini_catalog_backup["writer"].policy).Statement : statement.Action]) == toset(["s3:GetBucketVersioning", "s3:GetObjectVersion", "s3:PutObject"]) &&
      toset([for statement in jsondecode(aws_iam_policy.gemini_catalog_backup["monitor"].policy).Statement : statement.Action]) == toset(["s3:ListBucket", "s3:GetObject", "s3:GetObjectVersion"]) &&
      toset([for statement in jsondecode(aws_iam_policy.gemini_catalog_backup["restore"].policy).Statement : statement.Action]) == toset(["s3:GetObjectVersion"]) &&
      alltrue(flatten([for policy in aws_iam_policy.gemini_catalog_backup : [
        for statement in jsondecode(policy.policy).Statement :
        statement.Effect == "Allow" && statement.Condition.Bool["aws:SecureTransport"] == "true" &&
        alltrue([for arn in statement.Resource :
          contains(["s3:ListBucket", "s3:GetBucketVersioning"], statement.Action) ?
          arn == local.gemini_active_bucket_arn : startswith(arn, "${local.gemini_active_bucket_arn}/v1/catalog/")
        ])
      ]]))
    )
    error_message = "Writer, monitor and restore may only perform their specified actions on the selected bucket or catalog namespace."
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.gemini_catalog_backup["monitor"].policy).Statement : s if s.Action == "s3:ListBucket"]).Condition.StringEquals["s3:prefix"] == "v1/catalog/full-" &&
      toset(one([for s in jsondecode(aws_iam_policy.gemini_catalog_backup["writer"].policy).Statement : s if s.Action == "s3:GetObjectVersion"]).Resource) == toset([local.gemini_catalog_chunk_arn]) &&
      one([for s in jsondecode(aws_iam_policy.gemini_catalog_backup["writer"].policy).Statement : s if s.Action == "s3:PutObject"]).Condition.StringEquals == {
        "s3:if-none-match"                = "*"
        "s3:x-amz-server-side-encryption" = "AES256"
        "s3:x-amz-storage-class"          = "STANDARD"
      } &&
      toset(one(jsondecode(aws_iam_policy.gemini_catalog_backup["restore"].policy).Statement).Resource) == toset(local.gemini_catalog_versions)
    )
    error_message = "List must use the exact marker prefix, writes must be create-only SSE-S3 Standard, and restore must name immutable versions."
  }

  assert {
    condition = (
      contains([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s.Sid], "DenyOtherCatalogWriters") &&
      contains([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s.Sid], "DenyOtherCatalogReaders") &&
      toset(one([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s if s.Sid == "DenyBackupIdentitiesOnActiveData"]).Resource) == toset(local.gemini_active_objects) &&
      length(aws_s3_bucket_lifecycle_configuration.gemini_active[0].rule) == 1 &&
      length(aws_s3_bucket_lifecycle_configuration.gemini_catalog) == 0
    )
    error_message = "Backup access must remain isolated and create no historical archive or expiration policy."
  }
}

run "catalog_backup_rejects_reader_writer_issuer_reuse" {
  command = plan

  variables {
    gemini_catalog_backup = {
      writer = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-catalog-writer-current"]
      }
      monitor = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbW9uaXRvcg==\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-catalog-monitor-current"]
      }
      restore = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVzdG9yZQ==\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-catalog-restore-current"]
      }
    }
  }

  expect_failures = [aws_rolesanywhere_trust_anchor.gemini_catalog_backup["writer"]]
}
