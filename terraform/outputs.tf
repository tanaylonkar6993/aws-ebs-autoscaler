output "instance_id" {
  description = "EC2 instance ID"
  value       = aws_instance.disk_agent.id
}

output "instance_public_ip" {
  description = "Public IP of the EC2 instance"
  value       = aws_instance.disk_agent.public_ip
}

output "instance_private_ip" {
  description = "Private IP of the EC2 instance"
  value       = aws_instance.disk_agent.private_ip
}

output "security_group_id" {
  description = "Security group ID"
  value       = aws_security_group.disk_agent.id
}

output "root_volume_id" {
  description = "EBS root volume ID — this is what ModifyVolume will target"
  value       = aws_instance.disk_agent.root_block_device[0].volume_id
}

output "ssh_command" {
  description = "Ready-to-use SSH command"
  value       = "ssh -i ~/.ssh/${aws_instance.disk_agent.key_name}.pem ec2-user@${aws_instance.disk_agent.public_ip}"
}
