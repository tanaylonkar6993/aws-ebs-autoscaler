# ── EC2 Module ────────────────────────────────────────────────────────────────
# Creates:
#   - EC2 instance with the disk agent IAM role attached
#   - Security group allowing SSH + outbound only
#   - EBS volume attached to the instance for resize testing

resource "aws_instance" "disk_agent" {
  ami                    = var.ami_id
  instance_type          = var.instance_type
  subnet_id              = var.subnet_id
  iam_instance_profile   = var.iam_instance_profile_name
  key_name               = var.key_name

  # EBS root volume — this is what the autoscaler will monitor and resize
  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_size_gb
    delete_on_termination = true   # critical — don't leave orphaned volumes

    tags = {
      Name        = "${var.name_prefix}-root-volume"
      Environment = var.environment
      ManagedBy   = "terraform"
    }
  }

  vpc_security_group_ids = [aws_security_group.disk_agent.id]

  # User data — installs dependencies and starts the autoscaler on boot
  user_data = templatefile("${path.module}/userdata.sh.tpl", {
    region            = var.region
    threshold         = var.autoscaler_threshold
    sustained         = var.autoscaler_sustained
    cooldown          = var.autoscaler_cooldown
    dynamodb_endpoint = ""   # empty = real AWS DynamoDB
  })

  tags = {
    Name        = "${var.name_prefix}-disk-agent"
    Environment = var.environment
    ManagedBy   = "terraform"
    Project     = "disk-autoscaler"
  }
}

# ── Security Group ─────────────────────────────────────────────────────────────
# Minimal — SSH in, all outbound (needed for AWS API calls)
resource "aws_security_group" "disk_agent" {
  name        = "${var.name_prefix}-disk-agent-sg"
  description = "Disk autoscaler agent — SSH ingress + outbound AWS API"
  vpc_id      = var.vpc_id

  ingress {
    description = "SSH"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [var.ssh_allowed_cidr]
  }

  ingress {
    description = "Prometheus metrics scrape"
    from_port   = 8000
    to_port     = 8000
    protocol    = "tcp"
    cidr_blocks = [var.metrics_allowed_cidr]
  }

  # Outbound — needed for:
  #   boto3 → ec2.ap-south-1.amazonaws.com (ModifyVolume)
  #   boto3 → dynamodb.ap-south-1.amazonaws.com (cooldown store)
  #   EC2 metadata → 169.254.169.254 (get volume ID)
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name        = "${var.name_prefix}-disk-agent-sg"
    Environment = var.environment
    ManagedBy   = "terraform"
  }
}
