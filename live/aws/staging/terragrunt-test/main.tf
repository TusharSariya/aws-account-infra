terraform {
  required_version = ">= 1.10"
}

variable "message" {
  type        = string
  description = "Set in the var file. The plan fails if it is not passed."

  validation {
    condition     = var.message != ""
    error_message = "Set it in the var file."
  }
}

# No output: this unit is never applied, so its plan must stay empty.

output "temporary" {
  value = "shows that a plan with changes blocks"
}
