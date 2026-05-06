variable "name_prefix" {
  description = "Prefix for all resource names — e.g. 'disk-autoscaler-dev'"
  type        = string
}

variable "environment" {
  description = "Environment name — dev or prod"
  type        = string
  validation {
    condition     = contains(["dev", "prod"], var.environment)
    error_message = "environment must be dev or prod"
  }
}

variable "region" {
  description = "AWS region"
  type        = string
  default     = "ap-south-1"
}

variable "ami_id" {
  description = "AMI ID for the EC2 instance — use Amazon Linux 2023 or Ubuntu 22.04"
  type        = string
}

variable "instance_type" {
  description = "EC2 instance type"
  type        = string
  default     = "t3.micro"
}

variable "subnet_id" {
  description = "Subnet ID to launch the instance in"
  type        = string
}

variable "vpc_id" {
  description = "VPC ID for the security group"
  type        = string
}

variable "key_name" {
  description = "EC2 key pair name for SSH access"
  type        = string
}

variable "iam_instance_profile_name" {
  description = "IAM instance profile name to attach to the EC2 instance"
  type        = string
}

variable "root_volume_size_gb" {
  description = "Root EBS volume size in GB — keep small for testing (10GB)"
  type        = number
  default     = 10
}

variable "ssh_allowed_cidr" {
  description = "CIDR block allowed to SSH in — use your IP e.g. 1.2.3.4/32"
  type        = string
  default     = "0.0.0.0/0"   # tighten this to your IP in prod
}

variable "metrics_allowed_cidr" {
  description = "CIDR block allowed to scrape :8000/metrics"
  type        = string
  default     = "0.0.0.0/0"
}

variable "autoscaler_threshold" {
  description = "Disk utilization % that triggers a resize"
  type        = number
  default     = 75
}

variable "autoscaler_sustained" {
  description = "Number of consecutive polls above threshold before resize fires"
  type        = number
  default     = 3
}

variable "autoscaler_cooldown" {
  description = "Cooldown in seconds between resizes (AWS limit is 6h = 21600)"
  type        = number
  default     = 21600
}
