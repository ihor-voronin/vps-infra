output "sites" {
  description = "Every project's address."
  value       = { for slug, project in var.projects : slug => "https://${project.domain}/" }
}

output "ssh" {
  description = "Log in to the server with the platform key."
  value       = "ssh -i ${var.ssh_private_key_path} -p ${var.ssh_port} ${var.ssh_user}@${var.server_ip}"
}
