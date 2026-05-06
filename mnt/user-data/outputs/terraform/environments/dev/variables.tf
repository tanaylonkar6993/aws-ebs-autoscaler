variable "region" {
  description = "AWS region"
  type        = string
  default     = "ap-south-1"
}

variable "key_name" {
  description = "EC2 key pair name — must already exist in your AWS account"
  type        = string
}

variable "my_ip_cidr" {
  description = "Your public IP in CIDR format e.g. 1.2.3.4/32 — restricts SSH access"
  type        = string
}
