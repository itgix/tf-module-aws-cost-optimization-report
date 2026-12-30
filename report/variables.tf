variable "enabled" {
  type        = bool
  default     = true
  description = "Create the report Lambda, its IAM roles, log group and monthly schedule. The history bucket is controlled separately by history_enabled."
}

variable "project" {
  type        = string
  description = "Project name, prefix of all resource names. Must match the reader module's project, because the Lambda assumes <project>-cost-report-reader in member accounts."
}

variable "display_name" {
  type        = string
  default     = null
  description = "Name shown in the report title. Defaults to project."
}

variable "sender_email" {
  type        = string
  default     = null
  description = "Verified SES sender address in this account and Region. Required when enabled."
}

variable "recipient_emails" {
  type        = list(string)
  default     = []
  nullable    = false
  description = "Report recipients. Must be verified SES identities while SES is in sandbox mode. Required when enabled."
}

variable "regions" {
  type        = list(string)
  default     = []
  nullable    = false
  description = "Regions scanned for the resource inventory in every account. Required when enabled."
}

variable "tag_keys" {
  type        = list(string)
  default     = ["Application", "Environment"]
  nullable    = false
  description = "Cost allocation tag keys to check for missing values. Each key must be activated in Billing."
}

variable "schedule_expression" {
  type        = string
  default     = "cron(0 9 5 * ? *)"
  description = "EventBridge Scheduler expression. Default: 09:00 on the 5th of every month, after the bill for the previous month is normally finalized."
}

variable "schedule_timezone" {
  type        = string
  default     = "UTC"
  description = "IANA time zone of schedule_expression (e.g. Europe/Sofia)."
}

variable "ai_model_id" {
  type        = string
  default     = null
  description = "In-Region Bedrock foundation model ID supporting Converse (not an ARN or inference profile). Null disables the AI-assisted summary."

  validation {
    condition     = var.ai_model_id == null || can(regex("^[a-z0-9-]+\\.[a-zA-Z0-9._-]+(:[0-9]+)?$", var.ai_model_id))
    error_message = "Specify a single Bedrock foundation model ID without wildcards."
  }
}

variable "history_enabled" {
  type        = bool
  default     = false
  description = "Keep private monthly findings in S3 for month-over-month comparison. Independent of enabled, so history survives a paused report."
}

variable "history_bucket_name" {
  type        = string
  default     = null
  description = "Name of the history bucket. Defaults to finops-<account-id>-<region>."
}

variable "history_retention_days" {
  type        = number
  default     = 400
  description = "Days after which monthly findings in the history bucket expire."
}

variable "log_retention_days" {
  type        = number
  default     = 90
  description = "Retention of the Lambda log group."
}

variable "tags" {
  type        = map(string)
  default     = {}
  description = "Tags added to the bucket, roles, log group and Lambda."
}
