output "role_arn" {
  description = "ARN of the disk agent IAM role"
  value       = aws_iam_role.disk_agent.arn
}

output "role_name" {
  description = "Name of the disk agent IAM role"
  value       = aws_iam_role.disk_agent.name
}

output "instance_profile_name" {
  description = "Instance profile name — pass this to the EC2 module"
  value       = aws_iam_instance_profile.disk_agent.name
}

output "dynamodb_table_name" {
  description = "DynamoDB cooldown table name"
  value       = aws_dynamodb_table.cooldowns.name
}

output "dynamodb_table_arn" {
  description = "DynamoDB cooldown table ARN"
  value       = aws_dynamodb_table.cooldowns.arn
}
