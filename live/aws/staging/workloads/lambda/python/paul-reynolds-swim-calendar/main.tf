module "calendar" {
  source          = "../../../../../../../modules/aws/swimming-calendar"
  zip_bucket_name = local.zip_bucket_name
  release_zip_key = var.release_zip_key
  aws_account_id  = var.aws_account_id
  region          = var.region
  service_name    = "paul-reynolds-swim-calendar"
  calendar_source = "paul_reynolds"
  calendar_name   = "Paul Reynolds Swimming"
  uid_domain      = "paul-reynolds-swim-calendar"
}
output "calendar_url" { value = module.calendar.calendar_url }
output "sync_function" { value = module.calendar.sync_function }
