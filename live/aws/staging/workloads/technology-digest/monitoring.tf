resource "aws_ses_configuration_set" "digest" {
  name = "technology-digest"
  delivery_options { tls_policy = "Require" }
}
resource "aws_ses_event_destination" "digest" {
  name                   = "delivery-health"
  configuration_set_name = aws_ses_configuration_set.digest.name
  enabled                = true
  matching_types         = ["send", "delivery", "bounce", "complaint", "reject"]
  cloudwatch_destination {
    default_value  = "technology-digest"
    dimension_name = "workload"
    value_source   = "messageTag"
  }
}
