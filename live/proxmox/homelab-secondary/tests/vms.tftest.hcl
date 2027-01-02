mock_provider "proxmox" {}

run "readiness_gate" {
  command         = plan
  expect_failures = [proxmox_virtual_environment_vm.guest]
  variables {
    node_name = "secondary-pve"
  }
}

run "secondary_worker_plan" {
  command = plan
  variables {
    node_name                = "secondary-pve"
    host_readiness_confirmed = true
  }

  assert {
    condition     = output.capacity.vcpus == 38 && output.capacity.memory_gib == 96 && output.capacity.primary_disks_gib == 2400 && output.capacity.efi_disk_count == 1
    error_message = "Secondary worker must retain its 16-GiB host reserve."
  }
  assert {
    condition = (
      proxmox_virtual_environment_vm.guest["talos-worker-02"].vm_id == 103 &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].memory[0].dedicated == 96 * 1024 &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].on_boot &&
      length(proxmox_virtual_environment_vm.guest["talos-worker-02"].disk) == 2 &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].disk[0].interface == "scsi0" &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].disk[1].interface == "scsi1" &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].disk[1].size == 1200 &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].disk[1].datastore_id == "local-lvm" &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].disk[1].file_format == "raw" &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].disk[0].size == 1200 &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].network_device[0].mac_address == "02:42:00:00:01:03" &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].agent[0].enabled &&
      proxmox_virtual_environment_vm.guest["talos-worker-02"].memory[0].floating == 0
    )
    error_message = "Secondary worker must preserve the approved fixed-memory hardware contract."
  }
}
