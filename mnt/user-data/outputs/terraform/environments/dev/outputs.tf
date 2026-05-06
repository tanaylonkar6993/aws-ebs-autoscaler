output "instance_id" {
  description = "EC2 instance ID"
  value       = module.ec2.instance_id
}

output "ssh_command" {
  description = "SSH into the instance"
  value       = module.ec2.ssh_command
}

output "metrics_url" {
  description = "Prometheus metrics endpoint"
  value       = "http://${module.ec2.instance_public_ip}:8000/metrics"
}

output "root_volume_id" {
  description = "EBS volume ID being monitored — watch this in AWS console during test"
  value       = module.ec2.root_volume_id
}

output "dynamodb_table" {
  description = "DynamoDB cooldown table name"
  value       = module.iam.dynamodb_table_name
}

output "iam_role_arn" {
  description = "IAM role ARN attached to the instance"
  value       = module.iam.role_arn
}
