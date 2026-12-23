mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::992382747916:policy/mock-policy" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::992382747916:role/homelab/homelab-recovery-upload" }
  }
  mock_resource "aws_rolesanywhere_trust_anchor" {
    defaults = { arn = "arn:aws:rolesanywhere:us-east-1:992382747916:trust-anchor/11111111-1111-1111-1111-111111111111" }
  }
}

variables {
  aws_account_id                 = "992382747916"
  aws_profile                    = ""
  backup_ca_certificate_pem      = "-----BEGIN CERTIFICATE-----\nmock-public-certificate\n-----END CERTIFICATE-----"
  backup_certificate_common_name = "homelab-backup-uploader-01"
}

run "upload_identity_is_scoped" {
  command = apply
  assert {
    condition = (
      jsondecode(aws_iam_role.upload[0].assume_role_policy).Statement[0].Principal.Service == "rolesanywhere.amazonaws.com" &&
      jsondecode(aws_iam_role.upload[0].assume_role_policy).Statement[0].Condition.ArnEquals["aws:SourceArn"] == aws_rolesanywhere_trust_anchor.backup[0].arn &&
      jsondecode(aws_iam_role.upload[0].assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "992382747916" &&
      jsondecode(aws_iam_role.upload[0].assume_role_policy).Statement[0].Condition.StringEquals["aws:PrincipalTag/x509Subject/CN"] == "homelab-backup-uploader-01"
    )
    error_message = "Trust must restrict the service, account, anchor and exact certificate identity."
  }
  assert {
    condition = (
      aws_iam_role.upload[0].permissions_boundary == aws_iam_policy.upload.arn &&
      aws_iam_role_policy_attachment.upload[0].policy_arn == aws_iam_policy.upload.arn &&
      aws_iam_role_policy_attachment.upload[0].role == aws_iam_role.upload[0].name &&
      toset(aws_rolesanywhere_profile.backup[0].role_arns) == toset([aws_iam_role.upload[0].arn]) &&
      aws_rolesanywhere_profile.backup[0].duration_seconds == 3600 &&
      aws_iam_role.upload[0].max_session_duration == 3600
    )
    error_message = "Only the bounded upload role may be issued, for at most one hour."
  }
}

run "disable_new_sessions" {
  command = plan
  variables { backup_identity_enabled = false }
  assert {
    condition     = !aws_rolesanywhere_trust_anchor.backup[0].enabled && !aws_rolesanywhere_profile.backup[0].enabled
    error_message = "The emergency switch must disable both anchor and profile."
  }
}

run "rotate_identity" {
  command = plan
  variables { backup_certificate_common_name = "homelab-backup-uploader-02" }
  assert {
    condition     = jsondecode(aws_iam_role.upload[0].assume_role_policy).Statement[0].Condition.StringEquals["aws:PrincipalTag/x509Subject/CN"] == "homelab-backup-uploader-02"
    error_message = "Rotation must replace the permitted CN, not retain the old identity."
  }
}

run "reject_missing_ca" {
  command = plan
  variables { backup_ca_certificate_pem = "" }
  expect_failures = [var.backup_ca_certificate_pem]
}

run "reject_wildcard_identity" {
  command = plan
  variables { backup_certificate_common_name = "*" }
  expect_failures = [var.backup_certificate_common_name]
}

run "manual_backups_need_no_ca" {
  command = plan
  variables {
    create_backup_identity    = false
    backup_ca_certificate_pem = ""
  }
  assert {
    condition     = length(aws_rolesanywhere_trust_anchor.backup) == 0 && length(aws_iam_role.upload) == 0 && length(aws_rolesanywhere_profile.backup) == 0 && length(aws_iam_role_policy_attachment.upload) == 0
    error_message = "Manual backup mode must create no certificate identity resources."
  }
  assert {
    condition     = output.backup_trust_anchor_arn == null && output.backup_profile_arn == null && output.backup_upload_role_arn == null
    error_message = "Manual backup mode must expose null identity coordinates."
  }
}

run "studio_archive_is_conditional_and_catalog_expires" {
  command = apply
  variables {
    gemini_archive = {
      bucket  = "fixture-studio-archive"
      enabled = false
      ca_pem  = "-----BEGIN CERTIFICATE-----\nmock-public-certificate\n-----END CERTIFICATE-----"
    }
  }
  assert {
    condition = (
      !aws_rolesanywhere_profile.gemini["studio"].enabled &&
      length(jsondecode(aws_iam_policy.gemini["studio"].policy).Statement) == 3 &&
      toset([for s in jsondecode(aws_iam_policy.gemini["studio"].policy).Statement : s.Action]) == toset(["s3:PutObject", "s3:GetObject"]) &&
      jsondecode(aws_iam_role.gemini["studio"].assume_role_policy).Statement[0].Condition.StringEquals["aws:PrincipalTag/x509Subject/CN"] == "gemini-sync" &&
      jsondecode(aws_iam_policy.gemini["studio"].policy).Statement[0].Action == "s3:PutObject" &&
      jsondecode(aws_iam_policy.gemini["studio"].policy).Statement[0].Condition.StringEquals["s3:x-amz-storage-class"] == "DEEP_ARCHIVE" &&
      jsondecode(aws_iam_policy.gemini["studio"].policy).Statement[0].Condition.StringEquals["s3:if-none-match"] == "*" &&
      jsondecode(aws_iam_policy.gemini["studio"].policy).Statement[1].Condition.StringEquals["s3:x-amz-storage-class"] == "STANDARD" &&
      jsondecode(aws_iam_policy.gemini["studio"].policy).Statement[2].Resource == ["arn:aws:s3:::fixture-studio-archive/v1/images/*"] &&
      length(aws_s3_bucket_lifecycle_configuration.gemini_catalog["studio"].rule) == 2 &&
      alltrue([for r in aws_s3_bucket_lifecycle_configuration.gemini_catalog["studio"].rule :
        r.status == "Enabled" && (r.id == "studio-catalog-30-days" ?
          one(r.filter).prefix == "v1/catalog/" && one(r.expiration).days == 30 && length(r.abort_incomplete_multipart_upload) == 0 :
        r.id == "studio-incomplete-uploads" && one(r.filter).prefix == "" && length(r.expiration) == 0 && one(r.abort_incomplete_multipart_upload).days_after_initiation == 7)
      ]) &&
      alltrue([for path in jsondecode(aws_iam_policy.gemini["studio"].policy).Statement[0].Resource : startswith(path, "arn:aws:s3:::fixture-studio-archive/v1/")])
    )
    error_message = "Studio requires conditional archive writes and isolated rolling backups."
  }
}


run "studio_incremental_reads_exact_chunk_versions_only" {
  command = plan
  variables {
    gemini_archive = {
      bucket                    = "fixture-studio-archive"
      enabled                   = false
      verify_incremental_chunks = true
      ca_pem                    = "-----BEGIN CERTIFICATE-----\nmock-public-certificate\n-----END CERTIFICATE-----"
    }
  }
  assert {
    condition = (
      length(jsondecode(aws_iam_policy.gemini["studio"].policy).Statement) == 4 &&
      toset([for s in jsondecode(aws_iam_policy.gemini["studio"].policy).Statement : s.Action]) == toset(["s3:PutObject", "s3:GetObject", "s3:GetObjectVersion"]) &&
      jsondecode(aws_iam_policy.gemini["studio"].policy).Statement[3].Action == "s3:GetObjectVersion" &&
      jsondecode(aws_iam_policy.gemini["studio"].policy).Statement[3].Resource == ["arn:aws:s3:::fixture-studio-archive/v1/catalog/chunk-*"] &&
      jsondecode(aws_iam_policy.gemini["studio"].policy).Statement[3].Condition.Bool["aws:SecureTransport"] == "true"
    )
    error_message = "Incremental backup may only verify versions of encrypted Studio chunks over TLS."
  }
}
