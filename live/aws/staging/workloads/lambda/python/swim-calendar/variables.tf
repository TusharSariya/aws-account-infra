variable "aws_account_id" {
  type = string
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "aws_profile" {
  type    = string
  default = "admin"
}

variable "terraform_deploy_role_name" {
  type    = string
  default = "TerraformDeploy"
}

variable "default_tags" {
  type    = map(string)
  default = {}
}


variable "package" {
  description = "Checksum of the Lambda package, written by scripts/lambda-build.py."
  type        = object({ sha256 = string, base64sha256 = string })
}
