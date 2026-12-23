mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::123456789012:policy/mock-policy" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock-role" }
  }
  mock_resource "aws_rolesanywhere_trust_anchor" {
    defaults = { arn = "arn:aws:rolesanywhere:us-east-1:123456789012:trust-anchor/11111111-1111-1111-1111-111111111111" }
  }
}

variables {
  aws_account_id                 = "123456789012"
  aws_profile                    = ""
  create_backup_identity         = false
  backup_certificate_common_name = "homelab-backup-uploader-fixture"
  gemini_active_storage = {
    web = {
      enabled       = true
      ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
      allowed_names = ["gemini-active-web-current", "gemini-active-web-next"]
    }
    recovery = {
      enabled       = false
      ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
      allowed_names = ["gemini-active-recovery-current"]
    }
  }
}

run "no_active_resources_without_opt_in" {
  command = plan
  variables { gemini_active_storage = null }

  assert {
    condition     = length(aws_s3_bucket.gemini_active) == 0 && length(aws_iam_role.gemini_active) == 0 && output.gemini_active_storage == null
    error_message = "Existing configurations must create no active storage or workload roles."
  }
}

run "retain_pending_and_active_versions" {
  command = apply

  assert {
    condition = (
      aws_s3_bucket.gemini_active[0].bucket_namespace == "account-regional" &&
      !aws_s3_bucket.gemini_active[0].force_destroy &&
      aws_s3_bucket_versioning.gemini_active[0].versioning_configuration[0].status == "Enabled" &&
      aws_s3_bucket_ownership_controls.gemini_active[0].rule[0].object_ownership == "BucketOwnerEnforced" &&
      aws_s3_bucket_public_access_block.gemini_active[0].block_public_acls &&
      aws_s3_bucket_public_access_block.gemini_active[0].block_public_policy &&
      aws_s3_bucket_public_access_block.gemini_active[0].ignore_public_acls &&
      aws_s3_bucket_public_access_block.gemini_active[0].restrict_public_buckets &&
      one(one(aws_s3_bucket_server_side_encryption_configuration.gemini_active[0].rule).apply_server_side_encryption_by_default).sse_algorithm == "AES256"
    )
    error_message = "Studio objects need private, versioned, bucket-owned SSE-S3 storage."
  }

  assert {
    condition = (
      length(aws_s3_bucket_lifecycle_configuration.gemini_active[0].rule) == 1 &&
      alltrue([for rule in aws_s3_bucket_lifecycle_configuration.gemini_active[0].rule :
        rule.status == "Enabled" && length(rule.expiration) == 0 &&
        length(rule.noncurrent_version_expiration) == 0 &&
        length(rule.transition) == 0 && length(rule.noncurrent_version_transition) == 0 &&
        one(rule.abort_incomplete_multipart_upload).days_after_initiation == 7
      ])
    )
    error_message = "Only incomplete multipart uploads may expire."
  }

  assert {
    condition = (
      alltrue([for statement in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : statement.Effect == "Deny"]) &&
      alltrue([
        for statement in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement :
        lookup({
          DenyBucketDeletion     = statement.Action == "s3:DeleteBucket" && statement.Resource == local.gemini_active_bucket_arn
          DenyInsecureTransport  = try(statement.Condition.Bool["aws:SecureTransport"], null) == "false"
          DenyOtherObjectReaders = try(toset(statement.Condition.ArnNotEquals["aws:PrincipalArn"]), toset([])) == toset([for role in aws_iam_role.gemini_active : role.arn])
          DenyOtherObjectWriters = try(statement.Condition.ArnNotEquals["aws:PrincipalArn"], null) == aws_iam_role.gemini_active["web"].arn
          RequireSSES3           = try(statement.Condition.StringNotEquals["s3:x-amz-server-side-encryption"], null) == "AES256"
          RequireCreateOnly      = try(statement.Condition.StringNotEquals["s3:if-none-match"], null) == "*"
        }, statement.Sid, false)
      ]) &&
      length(jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement) == 6
    )
    error_message = "Bucket policy must deny non-TLS access, unrelated roles, non-SSE-S3 writes and overwrites."
  }
}

run "web_and_recovery_scopes_are_separate" {
  command = apply

  assert {
    condition = alltrue([
      for role, config in var.gemini_active_storage :
      jsondecode(aws_iam_role.gemini_active[role].assume_role_policy).Statement[0].Principal.Service == "rolesanywhere.amazonaws.com" &&
      jsondecode(aws_iam_role.gemini_active[role].assume_role_policy).Statement[0].Condition.ArnEquals["aws:SourceArn"] == aws_rolesanywhere_trust_anchor.gemini_active[role].arn &&
      jsondecode(aws_iam_role.gemini_active[role].assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == var.aws_account_id &&
      toset(jsondecode(aws_iam_role.gemini_active[role].assume_role_policy).Statement[0].Condition.StringEquals["aws:PrincipalTag/x509Subject/CN"]) == toset(config.allowed_names) &&
      aws_iam_role.gemini_active[role].name == "homelab-gemini-active-${role}" &&
      aws_rolesanywhere_trust_anchor.gemini_active[role].source[0].source_data[0].x509_certificate_data == config.ca_pem &&
      aws_iam_role.gemini_active[role].permissions_boundary == aws_iam_policy.gemini_active[role].arn &&
      aws_iam_role_policy_attachment.gemini_active[role].policy_arn == aws_iam_policy.gemini_active[role].arn &&
      aws_rolesanywhere_profile.gemini_active[role].enabled == config.enabled &&
      aws_rolesanywhere_trust_anchor.gemini_active[role].enabled == config.enabled &&
      aws_rolesanywhere_profile.gemini_active[role].duration_seconds == 900 &&
      toset(aws_rolesanywhere_profile.gemini_active[role].role_arns) == toset([aws_iam_role.gemini_active[role].arn])
    ])
    error_message = "Each role requires an exact subject, dedicated issuer, bounded policies and a short single-role profile."
  }

  assert {
    condition = (
      toset([for s in jsondecode(aws_iam_policy.gemini_active["web"].policy).Statement : s.Action]) == toset(["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"]) &&
      toset([for s in jsondecode(aws_iam_policy.gemini_active["recovery"].policy).Statement : s.Action]) == toset(["s3:GetObjectVersion"]) &&
      alltrue(flatten([for policy in aws_iam_policy.gemini_active : [
        for s in jsondecode(policy.policy).Statement : s.Effect == "Allow" && toset(s.Resource) == toset(local.gemini_active_objects)
      ]])) &&
      alltrue([
        for s in jsondecode(aws_iam_policy.gemini_active["web"].policy).Statement :
        s.Action != "s3:PutObject" || try(
          s.Condition.StringEquals["s3:if-none-match"] == "*" &&
          s.Condition.StringEquals["s3:x-amz-server-side-encryption"] == "AES256" &&
          s.Condition.StringEqualsIfExists["s3:x-amz-storage-class"] == "STANDARD",
          false,
        )
      ])
    )
    error_message = "Web may create and read Studio objects. Recovery may read exact versions only."
  }
}

run "remove_retired_web_subject" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        enabled       = true
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-next"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
    }
  }

  assert {
    condition     = toset(jsondecode(aws_iam_role.gemini_active["web"].assume_role_policy).Statement[0].Condition.StringEquals["aws:PrincipalTag/x509Subject/CN"]) == toset(["gemini-active-web-next"])
    error_message = "Retired subjects must be removed from the trust policy after overlap."
  }
}

run "reject_wildcard_and_cross_role_subjects" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-*", "gemini-active-recovery-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_shared_issuer" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}
