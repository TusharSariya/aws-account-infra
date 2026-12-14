locals {
  application_log_group_prefixes = [
    "/aws/lambda/court-booker",
    "/aws/lambda/iracing-calendar",
    "/aws/lambda/paul-reynolds-swim-calendar",
    "/aws/lambda/squash-calendar",
    "/aws/lambda/swim-calendar",
    "/aws/lambda/technology-digest",
    "/aws/lambda/ymca-yoga-calendar",
    "/aws/lambda/zwift-calendar",
  ]
}

# Application logs remain available for investigating failures.
resource "aws_cloudwatch_log_account_policy" "application_metrics" {
  policy_name        = "disable-application-emf-metrics"
  policy_type        = "METRIC_EXTRACTION_POLICY"
  selection_criteria = "LogGroupNamePrefix IN ${jsonencode(local.application_log_group_prefixes)}"

  policy_document = jsonencode({
    EmbeddedMetricFormat = { Status = "Disabled" }
  })
}
