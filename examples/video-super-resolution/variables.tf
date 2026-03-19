################################################################################
# General
################################################################################

variable "owner_email" {
  description = "Email address of the resource owner for tagging."
  type        = string
}

variable "region" {
  description = "AWS region."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Name prefix for all resources."
  type        = string
  default     = "intel-lambda-vsr"
}

variable "tags" {
  description = "Map of tags to apply to all resources."
  type        = map(string)
  default     = {}
}

################################################################################
# VPC
################################################################################

variable "vpc_id" {
  description = "ID of the existing VPC."
  type        = string
}

variable "subnet_ids" {
  description = "List of existing private subnet IDs."
  type        = list(string)
}

variable "security_group_ids" {
  description = "List of existing security group IDs. If empty, a new one is created."
  type        = list(string)
  default     = []
}

################################################################################
# S3
################################################################################

variable "input_bucket_name" {
  description = "Name of the S3 input bucket for uploading videos."
  type        = string
  default     = ""
}

variable "output_bucket_name" {
  description = "Name of the S3 output bucket for upscaled videos and results."
  type        = string
  default     = ""
}

################################################################################
# RAISR / FFmpeg Workload
################################################################################

variable "raisr_thread_count" {
  description = "Number of threads for the RAISR FFmpeg filter. Higher values utilise more vCPUs."
  type        = number
  default     = 20
}

variable "raisr_passes" {
  description = "Number of RAISR filter passes (1 = fast single pass, 2 = higher quality two-pass)."
  type        = number
  default     = 2
}

variable "raisr_filter_folder" {
  description = "RAISR filter folder relative to /opt/raisrfolder (e.g. filters_2x/filters_highres, filters_2x/filters_lowres, filters_1.5x/filters_highres)."
  type        = string
  default     = "filters_2x/filters_highres"
}

variable "video_codec" {
  description = "Output video codec for FFmpeg encoding (e.g. libx264, libx265)."
  type        = string
  default     = "libx264"
}

variable "crf_quality" {
  description = "Constant Rate Factor for output encoding. Lower = higher quality / larger file (0 = lossless, 17 = visually lossless, 23 = default)."
  type        = number
  default     = 17
}
