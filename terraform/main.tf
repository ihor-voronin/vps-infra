# The VPS shared by every project (RackNerd, run by hand and rarely: scripts/terraform.py).
#
# RackNerd has no API for Terraform, so Terraform doesn't create the server itself: it brings
# the existing VPS to the desired state over SSH (bootstrap) and keeps one DNS record per
# project in Cloudflare (dns.tf). Everything that changes more often — Postgres, Caddy, the
# project databases, cron, deploy keys — is scripts/deploy_platform.py; the apps deploy
# themselves through .github/workflows/deploy-app.yml.

locals {
  # The script runs on Linux: strip \r in case git on Windows added it.
  bootstrap = replace(file("${path.module}/files/bootstrap.sh"), "\r\n", "\n")
}

resource "terraform_data" "bootstrap" {
  triggers_replace = [sha256(local.bootstrap), var.disable_password_login]

  connection {
    type        = "ssh"
    host        = var.server_ip
    port        = var.ssh_port
    user        = var.ssh_user
    private_key = file(var.ssh_private_key_path)
  }

  provisioner "file" {
    content     = local.bootstrap
    destination = "/tmp/vps-bootstrap.sh"
  }

  provisioner "remote-exec" {
    inline = [
      "bash /tmp/vps-bootstrap.sh ${var.disable_password_login}",
      "rm -f /tmp/vps-bootstrap.sh",
    ]
  }
}
