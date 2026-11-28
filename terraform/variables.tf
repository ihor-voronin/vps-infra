variable "server_ip" {
  description = "The VPS IP address."
  type        = string
}

variable "ssh_user" {
  description = "The SSH user (root on RackNerd)."
  type        = string
  default     = "root"
}

variable "ssh_port" {
  description = "The SSH port."
  type        = number
  default     = 22
}

variable "ssh_private_key_path" {
  description = "The platform's SSH key (encrypted by git-crypt, secrets/ssh)."
  type        = string
  default     = "../secrets/ssh/id_ed25519"
}

variable "cloudflare_zone" {
  description = "The Cloudflare zone that holds the project domains (e.g. voronin.app)."
  type        = string
}

variable "disable_password_login" {
  description = "After setup, SSH sign-in is key-only (the root password no longer works)."
  type        = bool
  default     = true
}

variable "projects" {
  description = "Projects from projects/*.toml, keyed by slug (scripts/terraform.py passes them as TF_VAR_projects)."
  type = map(object({
    domain = string
  }))
}
