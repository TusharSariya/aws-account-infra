terraform {
  required_version = ">= 1.8"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.5" }
    # Unused, but states written before #638 name it. Remove once all five have applied.
    external = { source = "hashicorp/external", version = "~> 2.3" }
  }
}
