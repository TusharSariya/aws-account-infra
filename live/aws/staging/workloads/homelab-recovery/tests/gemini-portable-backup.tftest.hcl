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

run "portable_backup_off_by_default" {
  command = apply

  assert {
    condition = (
      length(aws_rolesanywhere_trust_anchor.gemini_portable_backup) == 0 &&
      length(aws_rolesanywhere_profile.gemini_portable_backup) == 0 &&
      length(aws_iam_role.gemini_portable_backup) == 0 &&
      length(aws_iam_policy.gemini_portable_backup) == 0 &&
      output.gemini_portable_backup == null &&
      !strcontains(aws_s3_bucket_policy.gemini_active[0].policy, "Portable")
    )
    error_message = "Disabled portable backup must create nothing and leave the bucket policy unchanged."
  }
}

run "portable_backup_cannot_delete_or_leave_its_prefix" {
  command = apply

  variables {
    gemini_portable_backup = {
      writer = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd3JpdGVy\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-portable-writer-current"]
      }
      verifier = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ndmVyaWZpZXI=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-portable-verifier-current", "gemini-portable-verifier-next"]
      }
      restore = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVzdG9yZQ==\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-portable-restore-current"]
      }
    }
  }

  assert {
    condition = alltrue([for name, role in aws_iam_role.gemini_portable_backup :
      role.name == "homelab-gemini-portable-${name}" &&
      role.permissions_boundary == aws_iam_policy.gemini_portable_backup[name].arn &&
      aws_rolesanywhere_profile.gemini_portable_backup[name].duration_seconds == 900 &&
      !aws_rolesanywhere_profile.gemini_portable_backup[name].enabled &&
      !aws_rolesanywhere_trust_anchor.gemini_portable_backup[name].enabled &&
      toset(jsondecode(role.assume_role_policy).Statement[0].Condition.StringEquals["aws:PrincipalTag/x509Subject/CN"]) == toset(var.gemini_portable_backup[name].allowed_names)
    ])
    error_message = "Each identity needs its own anchor, exact subjects, disabled profile and boundary."
  }

  assert {
    condition = (
      toset(flatten([for s in jsondecode(aws_iam_policy.gemini_portable_backup["writer"].policy).Statement : s.Action])) == toset(["s3:GetBucketVersioning", "s3:PutObject"]) &&
      toset(flatten([for s in jsondecode(aws_iam_policy.gemini_portable_backup["verifier"].policy).Statement : s.Action])) == toset(["s3:GetObject", "s3:GetObjectVersion"]) &&
      toset(flatten([for s in jsondecode(aws_iam_policy.gemini_portable_backup["restore"].policy).Statement : s.Action])) == toset(["s3:GetObjectVersion", "s3:ListBucketVersions"])
    )
    error_message = "The writer only creates, the verifier and restore only read, and nothing deletes."
  }

  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s if try(s.Sid, "") == "DenyPortableDeletion"]).Principal == "*" &&
      endswith(one([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s if try(s.Sid, "") == "DenyPortableIdentitiesElsewhere"]).NotResource, "/v1/catalog/portable/*") &&
      contains([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s.Sid], "DenyOtherPortableReaders") &&
      contains([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s.Sid], "DenyOtherPortableWriters")
    )
    error_message = "The bucket policy must isolate portable recovery points and refuse their deletion."
  }
}

run "portable_backup_rejects_a_shared_issuer" {
  command = plan

  variables {
    gemini_portable_backup = {
      writer = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-portable-writer-current"]
      }
      verifier = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ndmVyaWZpZXI=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-portable-verifier-current"]
      }
      restore = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVzdG9yZQ==\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-portable-restore-current"]
      }
    }
  }

  expect_failures = [aws_rolesanywhere_trust_anchor.gemini_portable_backup["writer"]]
}
