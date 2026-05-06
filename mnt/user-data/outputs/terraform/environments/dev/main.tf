# ── Dev Environment ───────────────────────────────────────────────────────────
# Workspace: dev
# Purpose:   one-time test — spin up, run autoscaler, verify, terminate
# Cost:      ~$0.50 for a full day

terraform {
  required_version = ">= 1.6.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }

  # ── Remote backend ──────────────────────────────────────────────────────────
  # State stored in S3, locking via DynamoDB
  # Create these manually once before first terraform init:
  #   aws s3api create-bucket --bucket <your-bucket-name> --region ap-south-1 \
  #     --create-bucket-configuration LocationConstraint=ap-south-1
  #   aws s3api put-bucket-versioning --bucket <your-bucket-name> \
  #     --versioning-configuration Status=Enabled
  #   aws dynamodb create-table --table-name terraform-state-lock \
  #     --attribute-definitions AttributeName=LockID,AttributeType=S \
  #     --key-schema AttributeName=LockID,KeyType=HASH \
  #     --billing-mode PAY_PER_REQUEST \
  #     --region ap-south-1
  backend "s3" {
    bucket         = "tanay-terraform-state"          # replace with your bucket
    key            = "disk-autoscaler/dev/terraform.tfstate"
    region         = "ap-south-1"
    dynamodb_table = "terraform-state-lock"
    encrypt        = true
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project     = "disk-autoscaler"
      Environment = "dev"
      ManagedBy   = "terraform"
      Workspace   = terraform.workspace
    }
  }
}

# ── Data sources ──────────────────────────────────────────────────────────────
data "aws_caller_identity" "current" {}

data "aws_vpc" "default" {
  default = true   # use the default VPC — fine for dev testing
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
}

# Latest Amazon Linux 2023 AMI — always up to date
data "aws_ami" "amazon_linux_2023" {
  most_recent = true
  owners      = ["amazon"]

  filter {
    name   = "name"
    values = ["al2023-ami-*-x86_64"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

# ── IAM module ────────────────────────────────────────────────────────────────
module "iam" {
  source = "../../modules/iam"

  name_prefix = "disk-autoscaler-dev"
  environment = "dev"
  region      = var.region
  account_id  = data.aws_caller_identity.current.account_id
}

# ── EC2 module ────────────────────────────────────────────────────────────────
module "ec2" {
  source = "../../modules/ec2"

  name_prefix               = "disk-autoscaler-dev"
  environment               = "dev"
  region                    = var.region
  ami_id                    = data.aws_ami.amazon_linux_2023.id
  instance_type             = "t3.micro"
  subnet_id                 = data.aws_subnets.default.ids[0]
  vpc_id                    = data.aws_vpc.default.id
  key_name                  = var.key_name
  iam_instance_profile_name = module.iam.instance_profile_name
  root_volume_size_gb       = 10             # small — easy to fill up for testing
  ssh_allowed_cidr          = var.my_ip_cidr # your IP only

  # Low threshold + sustained=1 so resize fires quickly during the test
  autoscaler_threshold = 1
  autoscaler_sustained = 1
  autoscaler_cooldown  = 60    # 60s cooldown in dev so you can test multiple times
}
