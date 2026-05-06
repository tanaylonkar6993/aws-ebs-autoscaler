# ── Dev environment variable values ──────────────────────────────────────────
# Fill these in before running terraform apply

region     = "ap-south-1"
key_name   = "your-key-pair-name"   # replace — must exist in AWS console
my_ip_cidr = "0.0.0.0/0"           # replace with your actual IP: curl ifconfig.me
