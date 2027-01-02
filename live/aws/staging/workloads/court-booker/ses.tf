# Verified address for the court-booker-api alert mail and the account cost report mail,
# which modules/aws/account_governance sends through SES. Keep it.
resource "aws_ses_email_identity" "alerts" {
  email = var.alert_email
}
