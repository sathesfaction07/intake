variable "project_id" {
  type = string
}

variable "region" {
  type    = string
  default = "us-central1"
}

variable "image_tag" {
  type    = string
  default = "latest"
}

variable "retention_days" {
  type        = number
  default     = 90
  description = "Days an uploaded document is kept in the inbox."
}

# Timings. Keep equal to src/intake/config.py (a test checks): the lease must expire inside
# the retry window, or a crashed document ends in the dead-letter queue.
variable "processing_timeout_seconds" {
  type    = number
  default = 120
}

variable "ack_deadline_seconds" {
  type    = number
  default = 150
}

variable "max_delivery_attempts" {
  type        = number
  default     = 30
  description = "Refusals during a storm count as attempts; 30 rides out twice the hourly capacity."
}

variable "min_backoff_seconds" {
  type    = number
  default = 10
}

variable "max_backoff_seconds" {
  type    = number
  default = 600
}

variable "max_in_flight" {
  type        = number
  default     = 4
  description = "Documents per instance at once; past this the worker answers 429."
}

variable "max_instances" {
  type        = number
  default     = 10
  description = "Caps spend and the load on downstream systems."
}

variable "extraction_model" {
  description = "The Gemini model that reads documents (the one the accuracy report measured)"
  type        = string
  default     = "gemini-3.1-flash-lite"
}
