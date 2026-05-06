# ── IAM Module ────────────────────────────────────────────────────────────────
# Creates:
#   - IAM role assumable by EC2
#   - Policy with least-privilege permissions for the disk autoscaler
#   - Instance profile (wrapper that lets EC2 assume the role)
#   - DynamoDB table for cooldown state (belongs here — it's infra, not app)

# ── Trust policy — allows EC2 service to assume this role ─────────────────────
data "aws_iam_policy_document" "ec2_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "disk_agent" {
  name               = "${var.name_prefix}-disk-agent-role"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume_role.json

  tags = {
    Name        = "${var.name_prefix}-disk-agent-role"
    Environment = var.environment
    ManagedBy   = "terraform"
    Project     = "disk-autoscaler"
  }
}

# ── Least-privilege policy ─────────────────────────────────────────────────────
data "aws_iam_policy_document" "disk_agent_permissions" {

  # EC2 — resize volumes and check modification status
  statement {
    sid    = "EBSModifyVolume"
    effect = "Allow"
    actions = [
      "ec2:ModifyVolume",                  # the actual resize call
      "ec2:DescribeVolumesModifications",  # poll until modification completes
      "ec2:DescribeVolumes",               # get current volume info
      "ec2:DescribeInstances",             # map instance → attached volumes
    ]
    resources = ["*"]
    # Note: ModifyVolume doesn't support resource-level restrictions
    # You can't scope it to a specific volume ARN — AWS limitation
  }

  # DynamoDB — cooldown state persistence
  statement {
    sid    = "DynamoDBCooldownStore"
    effect = "Allow"
    actions = [
      "dynamodb:CreateTable",    # auto-create table on first run
      "dynamodb:DescribeTable",  # wait_until_exists uses this
      "dynamodb:GetItem",        # read cooldown record
      "dynamodb:PutItem",        # write cooldown record after resize
    ]
    resources = [
      "arn:aws:dynamodb:${var.region}:${var.account_id}:table/disk_autoscaler_cooldowns"
    ]
    # DynamoDB CAN be scoped to a specific table ARN — do it
  }
}

resource "aws_iam_policy" "disk_agent" {
  name        = "${var.name_prefix}-disk-agent-policy"
  description = "Least-privilege policy for EBS disk autoscaler agent"
  policy      = data.aws_iam_policy_document.disk_agent_permissions.json

  tags = {
    Name        = "${var.name_prefix}-disk-agent-policy"
    Environment = var.environment
    ManagedBy   = "terraform"
  }
}

resource "aws_iam_role_policy_attachment" "disk_agent" {
  role       = aws_iam_role.disk_agent.name
  policy_arn = aws_iam_policy.disk_agent.arn
}

# ── Instance profile — wrapper required for EC2 to use an IAM role ────────────
resource "aws_iam_instance_profile" "disk_agent" {
  name = "${var.name_prefix}-disk-agent-profile"
  role = aws_iam_role.disk_agent.name

  tags = {
    Name        = "${var.name_prefix}-disk-agent-profile"
    Environment = var.environment
    ManagedBy   = "terraform"
  }
}

# ── DynamoDB cooldown table ────────────────────────────────────────────────────
# Provisioned here via Terraform rather than auto-created by the Python script
# This is the production-correct approach — infra is owned by IaC, not by app code
resource "aws_dynamodb_table" "cooldowns" {
  name         = "disk_autoscaler_cooldowns"
  billing_mode = "PAY_PER_REQUEST"   # no capacity planning — usage is very low
  hash_key     = "mount_point"

  attribute {
    name = "mount_point"
    type = "S"
  }

  # Automatically delete cooldown records after 24h
  # Prevents stale records if a volume is detached/deleted
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  tags = {
    Name        = "disk_autoscaler_cooldowns"
    Environment = var.environment
    ManagedBy   = "terraform"
    Project     = "disk-autoscaler"
  }
}
