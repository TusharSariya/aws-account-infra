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

run "migration_absent_by_default" {
  command = apply
  variables {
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

  assert {
    condition = (
      toset(keys(aws_iam_role.gemini_active)) == toset(["web", "recovery"]) &&
      toset(keys(aws_iam_policy.gemini_active)) == toset(["web", "recovery"]) &&
      toset(keys(aws_rolesanywhere_profile.gemini_active)) == toset(["web", "recovery"]) &&
      toset(keys(aws_rolesanywhere_trust_anchor.gemini_active)) == toset(["web", "recovery"]) &&
      one([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s if s.Sid == "DenyOtherObjectWriters"]).Condition.ArnNotEquals["aws:PrincipalArn"] == aws_iam_role.gemini_active["web"].arn
    )
    error_message = "Without opt-in there is no migration identity and the writer exemption stays web only."
  }
}

run "production_migration_creates_and_verifies_only" {
  command = apply
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-migration-current"]
        prefix        = "v1/active"
      }
    }
  }

  assert {
    condition = (
      !aws_rolesanywhere_trust_anchor.gemini_active["migration"].enabled &&
      !aws_rolesanywhere_profile.gemini_active["migration"].enabled &&
      aws_rolesanywhere_profile.gemini_active["migration"].duration_seconds == 900 &&
      aws_iam_role.gemini_active["migration"].name == "homelab-gemini-active-migration" &&
      aws_iam_role.gemini_active["migration"].permissions_boundary == aws_iam_policy.gemini_active["migration"].arn &&
      aws_iam_role_policy_attachment.gemini_active["migration"].policy_arn == aws_iam_policy.gemini_active["migration"].arn &&
      aws_rolesanywhere_trust_anchor.gemini_active["migration"].source[0].source_data[0].x509_certificate_data == var.gemini_active_storage.migration.ca_pem &&
      jsondecode(aws_iam_role.gemini_active["migration"].assume_role_policy).Statement[0].Condition.ArnEquals["aws:SourceArn"] == aws_rolesanywhere_trust_anchor.gemini_active["migration"].arn &&
      jsondecode(aws_iam_role.gemini_active["migration"].assume_role_policy).Statement[0].Condition.StringEquals["aws:PrincipalTag/x509Subject/CN"] == ["gemini-active-migration-current"]
    )
    error_message = "Migration needs its own issuer, exact subject and a disabled, bounded 900 second profile."
  }

  # No delete, list, tagging or versioning change is granted.
  assert {
    condition = (
      { for s in jsondecode(aws_iam_policy.gemini_active["migration"].policy).Statement : s.Sid => [s.Effect, flatten([s.Action]), flatten([s.Resource])] } == {
        ReadExactVersion              = ["Allow", ["s3:GetObjectVersion"], ["${local.gemini_active_bucket_arn}/v1/active/*"]]
        ResolveCurrentVersion         = ["Allow", ["s3:GetObject"], ["${local.gemini_active_bucket_arn}/v1/active/*"]]
        WriteNewStandardObject        = ["Allow", ["s3:PutObject"], ["${local.gemini_active_bucket_arn}/v1/active/*"]]
        ReadMigrationTargetVersioning = ["Allow", ["s3:GetBucketVersioning"], [local.gemini_active_bucket_arn]]
        DenyNestedMigrationKeys       = ["Deny", ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"], ["${local.gemini_active_bucket_arn}/v1/active/*/*"]]
      }
    )
    error_message = "Migration may only create, resolve and verify flat objects under its prefix and read bucket versioning."
  }

  # Overwrite is refused by the identity and by the bucket.
  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.gemini_active["migration"].policy).Statement : s if s.Sid == "WriteNewStandardObject"]).Condition == {
        StringEquals         = { "s3:if-none-match" = "*", "s3:x-amz-server-side-encryption" = "AES256" }
        StringEqualsIfExists = { "s3:x-amz-storage-class" = "STANDARD" }
      } &&
      one([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s if s.Sid == "RequireCreateOnly"]).Condition.StringNotEquals["s3:if-none-match"] == "*" &&
      aws_s3_bucket_versioning.gemini_active[0].versioning_configuration[0].status == "Enabled"
    )
    error_message = "Migration writes must be conditional creates into a versioned bucket."
  }

  # Mock roles share one ARN, so count the exempt principals.
  assert {
    condition     = length(one([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s if s.Sid == "DenyOtherObjectWriters"]).Condition.ArnNotEquals["aws:PrincipalArn"]) == 2
    error_message = "Only web and migration may write without catalog backup."
  }
}

run "sandbox_migration_cannot_reach_production_keys" {
  command = apply
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-migration-current"]
        prefix        = "v1/active/sandbox"
      }
    }
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_policy.gemini_active["migration"].policy).Statement :
      s.Sid == "ReadMigrationTargetVersioning" || (
        s.Sid == "DenyNestedMigrationKeys"
        ? flatten([s.Resource]) == ["${local.gemini_active_bucket_arn}/v1/active/sandbox/*/*"]
        : flatten([s.Resource]) == ["${local.gemini_active_bucket_arn}/v1/active/sandbox/*"]
      )
    ])
    error_message = "A sandbox migration session must stay inside the sandbox prefix."
  }
}

run "catalog_backup_writer_and_migration_coexist" {
  command = apply
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-migration-current"]
        prefix        = "v1/active"
      }
    }
    gemini_catalog_backup = {
      writer = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd3JpdGVy\n-----END CERTIFICATE-----"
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

  assert {
    condition = (
      length(one([for s in jsondecode(aws_s3_bucket_policy.gemini_active[0].policy).Statement : s if s.Sid == "DenyOtherObjectWriters"]).Condition.ArnNotEquals["aws:PrincipalArn"]) == 3 &&
      toset(keys(aws_iam_role.gemini_catalog_backup)) == toset(["writer", "monitor", "restore"])
    )
    error_message = "Web, migration and the catalog writer are the only writers."
  }
}

run "generation_leaf_shares_the_web_role" {
  command = apply
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current", "gemini-active-web-next", "gemini-active-web-generation-current", "gemini-active-web-generation-next"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
    }
  }

  assert {
    condition = (
      length(jsondecode(aws_iam_role.gemini_active["web"].assume_role_policy).Statement[0].Condition.StringEquals["aws:PrincipalTag/x509Subject/CN"]) == 4 &&
      toset(keys(aws_iam_role.gemini_active)) == toset(["web", "recovery"]) &&
      toset([for s in jsondecode(aws_iam_policy.gemini_active["web"].policy).Statement : s.Action]) == toset(["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"])
    )
    error_message = "Generation adds exact web subjects and no role or permission."
  }
}

run "reject_third_web_subject" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-a", "gemini-active-web-b", "gemini-active-web-c"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_third_generation_subject" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-generation-a", "gemini-active-web-generation-b", "gemini-active-web-generation-c"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_migration_pending_prefix" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-migration-current"]
        prefix        = "v1/pending"
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_migration_catalog_prefix" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-migration-current"]
        prefix        = "v1/catalog"
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_migration_unapproved_subprefix" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-migration-current"]
        prefix        = "v1/active/canary"
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_migration_wildcard_prefix" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-migration-current"]
        prefix        = "v1/active/*"
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_migration_without_prefix" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-migration-current"]
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_migration_wrong_common_name" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
        prefix        = "v1/active"
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_migration_wildcard_common_name" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-migration-*"]
        prefix        = "v1/active"
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_migration_without_subject" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nbWlncmF0aW9u\n-----END CERTIFICATE-----"
        allowed_names = []
        prefix        = "v1/active"
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_migration_shared_issuer" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
      migration = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-migration-current"]
        prefix        = "v1/active"
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}

run "reject_prefix_on_runtime_role" {
  command = plan
  variables {
    gemini_active_storage = {
      web = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\nd2Vi\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-web-current"]
        prefix        = "v1/active"
      }
      recovery = {
        ca_pem        = "-----BEGIN CERTIFICATE-----\ncmVjb3Zlcnk=\n-----END CERTIFICATE-----"
        allowed_names = ["gemini-active-recovery-current"]
      }
    }
  }
  expect_failures = [var.gemini_active_storage]
}
