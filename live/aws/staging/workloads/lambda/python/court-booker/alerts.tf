# modules/aws/swimming-calendar looks this topic up by name.
resource "aws_sns_topic" "alerts" {
  # checkov:skip=CKV_AWS_26:AWS-managed SNS encryption cannot receive CloudWatch alarm publishes; a dedicated CMK would add a monthly KMS charge for weekly alarm JSON.
  name = "court-booker-api-alerts"
}

data "aws_iam_policy_document" "alerts_topic" {
  statement {
    sid    = "AllowCloudWatch"
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.aws_account_id]
    }
  }
}

resource "aws_sns_topic_policy" "alerts" {
  arn    = aws_sns_topic.alerts.arn
  policy = data.aws_iam_policy_document.alerts_topic.json
}
