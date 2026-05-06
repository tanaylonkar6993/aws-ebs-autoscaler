variable "name_prefix" {
  description = "Prefix for all resource names"
  type        = string
}

variable "environment" {
  description = "Environment name — dev or prod"
  type        = string
}

variable "region" {
  description = "AWS region — used to scope DynamoDB table ARN"
  type        = string
  default     = "ap-south-1"
}

variable "account_id" {
  description = "AWS account ID — used to scope DynamoDB table ARN"
  type        = string
}
