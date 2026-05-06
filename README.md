# Terraform — Disk Autoscaler Infrastructure

## Structure

```
terraform/
├── modules/
│   ├── ec2/          ← EC2 instance + security group + userdata
│   └── iam/          ← IAM role + policy + instance profile + DynamoDB table
└── environments/
    ├── dev/          ← t3.micro, 10GB EBS, threshold=1%, cooldown=60s
    └── prod/         ← t3.small, 20GB EBS, threshold=75%, cooldown=6h
```

Each environment has its own state file in S3 — isolated, no cross-contamination.

---

## One-time setup (do this before first terraform init)

```bash
# 1. Create S3 state bucket
aws s3api create-bucket \
  --bucket tanay-terraform-state \
  --region ap-south-1 \
  --create-bucket-configuration LocationConstraint=ap-south-1

# Enable versioning so you can recover previous states
aws s3api put-bucket-versioning \
  --bucket tanay-terraform-state \
  --versioning-configuration Status=Enabled

# 2. Create DynamoDB lock table
aws dynamodb create-table \
  --table-name terraform-state-lock \
  --attribute-definitions AttributeName=LockID,AttributeType=S \
  --key-schema AttributeName=LockID,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST \
  --region ap-south-1
```

---

## Dev workflow (the one you'll actually run)

```bash
cd environments/dev

# Fill in your values
vi terraform.tfvars
# key_name   = "your-key-pair-name"
# my_ip_cidr = "$(curl -s ifconfig.me)/32"

# Init — downloads providers, connects to S3 backend
terraform init

# Select dev workspace
terraform workspace new dev    # first time
terraform workspace select dev # subsequent times

# Preview
terraform plan

# Apply — spins up EC2 + IAM + DynamoDB in ~2 minutes
terraform apply

# After apply, outputs show:
#   ssh_command    → SSH into the instance
#   metrics_url    → curl this to see Prometheus metrics
#   root_volume_id → watch this in AWS console during resize test

# ── Run your test ──────────────────────────────────────────────────────────
# SSH in, fill the disk to trigger a resize, watch ModifyVolume fire
# Take a screenshot of AWS console showing volume modification

# !! IMPORTANT — terminate when done to stop billing !!
terraform destroy
```

---

## Workspace separation

```bash
# dev and prod are completely isolated
terraform workspace list
# * dev
#   prod

# Dev state:  s3://tanay-terraform-state/disk-autoscaler/dev/terraform.tfstate
# Prod state: s3://tanay-terraform-state/disk-autoscaler/prod/terraform.tfstate
```

---

## IAM permissions provisioned

| Permission | Why |
|---|---|
| `ec2:ModifyVolume` | The actual resize call |
| `ec2:DescribeVolumesModifications` | Poll until modification completes |
| `ec2:DescribeVolumes` | Get current volume info |
| `ec2:DescribeInstances` | Map instance → attached volumes |
| `dynamodb:GetItem` | Read cooldown record |
| `dynamodb:PutItem` | Write cooldown after resize |
| `dynamodb:CreateTable` | Auto-create table on first run |
| `dynamodb:DescribeTable` | wait_until_exists |
