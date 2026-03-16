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
  default     = "intel-lambda-vit"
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
  description = "Name of the S3 output bucket for transcoded videos and inference results."
  type        = string
  default     = ""
}

################################################################################
# Workload
################################################################################

variable "inference_iterations" {
  description = "Number of inference repeats per sampled-frame batch and instance. Higher values amplify AMX compute advantage."
  type        = number
  default     = 40
}

variable "batch_size" {
  description = "Number of sampled video frames per forward pass. ViT-B/16 supports dynamic batching via model.reshape."
  type        = number
  default     = 8
}

variable "num_instances" {
  description = "Number of concurrent inference instances (threads). Set to match vCPU count of the backing EC2 instance for full utilisation."
  type        = number
  default     = 4
}

variable "frame_stride" {
  description = "Decode every Nth frame from the transcoded video for ViT inference."
  type        = number
  default     = 4
}

variable "max_frames" {
  description = "Maximum number of sampled frames analyzed per video."
  type        = number
  default     = 192
}

variable "transcode_preset" {
  description = "FFmpeg libx264 preset for transcoding speed/quality tradeoff."
  type        = string
  default     = "ultrafast"
}

variable "transcode_crf" {
  description = "FFmpeg CRF value for H.264 quality (lower means higher quality)."
  type        = number
  default     = 28
}
