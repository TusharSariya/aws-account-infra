terraform {
  required_version = ">= 1.11, < 2.0"

  required_providers {
    proxmox = {
      source  = "bpg/proxmox"
      version = "0.126.0"
    }
  }
}
