variable "enabled" {
  type        = bool
  default     = true
  description = "Create the cost report reader role."
}

variable "project" {
  type        = string
  description = "Project name, prefix of the role name and of the report Lambda role in the management account. Must match the report module's project."
}

variable "management_account_id" {
  type        = string
  description = "Account ID of the management account where the cost optimization report Lambda runs."

  validation {
    condition     = can(regex("^[0-9]{12}$", var.management_account_id))
    error_message = "management_account_id must be a 12-digit AWS account ID."
  }
}

variable "tags" {
  type        = map(string)
  default     = {}
  description = "Tags added to the reader role."
}
