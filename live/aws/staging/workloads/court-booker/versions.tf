terraform {
  required_version = ">= 1.8"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.5"
    }
    # Only the state still needs this. Remove it after the alerter removal has applied.
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.7"
    }
  }
}
