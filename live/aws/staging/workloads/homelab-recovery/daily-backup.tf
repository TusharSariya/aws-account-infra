# Existing account-level GitHub OIDC provider; no long-lived AWS credentials.
resource "aws_iam_role" "daily_backup" {
  # checkov:skip=CKV_AWS_393:Subject pins exact immutable GitHub owner/repo numeric IDs and prod environment; Checkov does not parse @<id> suffixes.
  name                 = "homelab-etcd-backup"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = "arn:aws:iam::${var.aws_account_id}:oidc-provider/token.actions.githubusercontent.com" }
      Condition = { StringEquals = {
        "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
        "token.actions.githubusercontent.com:sub" = "repo:TusharSariya@40722173/aws-account-infra@1284389494:environment:prod"
      } }
    }]
  })
}

resource "aws_iam_role_policy" "daily_backup" {
  name = "etcd-upload-verify-heartbeat"
  role = aws_iam_role.daily_backup.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject", "s3:GetObjectVersion"]
        Resource = "${module.recovery.s3_bucket_arn}/etcd/latest.tar.gz.age"
      },
      {
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "Homelab/Recovery" } }
      }
    ]
  })
}

output "daily_backup_role_arn" {
  value = aws_iam_role.daily_backup.arn
}
