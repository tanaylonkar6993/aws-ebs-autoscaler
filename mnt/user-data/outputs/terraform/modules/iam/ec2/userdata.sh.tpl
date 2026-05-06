#!/bin/bash
set -euo pipefail

# ── Bootstrap script for disk-autoscaler agent ────────────────────────────────
# Runs on first boot via EC2 user data.
# Installs Python deps, clones the repo, starts the autoscaler.

LOG="/var/log/disk-autoscaler-bootstrap.log"
exec > >(tee -a "$LOG") 2>&1

echo "=== Bootstrap started at $(date) ==="

# ── Install system dependencies ───────────────────────────────────────────────
dnf update -y
dnf install -y python3 python3-pip git

# ── Clone the project ─────────────────────────────────────────────────────────
cd /opt
git clone https://github.com/tanaylonkar17/aws-ebs-autoscaler.git disk-autoscaler
cd disk-autoscaler

# ── Install Python dependencies ───────────────────────────────────────────────
pip3 install -r requirements.txt

# ── Create systemd service so autoscaler runs on boot and restarts on crash ───
cat > /etc/systemd/system/disk-autoscaler.service << 'EOF'
[Unit]
Description=EBS Disk Autoscaler Agent
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/disk-autoscaler
ExecStart=/usr/bin/python3 disk_autoscaler_v2.py \
  --mounts / \
  --threshold ${threshold} \
  --sustained ${sustained} \
  --cooldown ${cooldown} \
  --region ${region} \
  --dynamodb-endpoint "" \
  --no-dry-run \
  --port 8000
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

# ── Enable and start ───────────────────────────────────────────────────────────
systemctl daemon-reload
systemctl enable disk-autoscaler
systemctl start disk-autoscaler

echo "=== Bootstrap complete at $(date) ==="
echo "Check status: systemctl status disk-autoscaler"
echo "Check logs:   journalctl -u disk-autoscaler -f"
