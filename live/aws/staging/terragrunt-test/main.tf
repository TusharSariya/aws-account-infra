terraform {
  required_version = ">= 1.10"
}

variable "message" {
  type        = string
  description = "Set in the var file, to show that it is passed."
}

output "message" {
  value = var.message
}
