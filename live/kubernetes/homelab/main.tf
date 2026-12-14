variable "kubeconfig_path" {
  description = "Private ephemeral kubeconfig for the existing homelab"
  type        = string
  sensitive   = true
  ephemeral   = true
}
provider "helm" {
  kubernetes = { config_path = var.kubeconfig_path }
}
locals {
  config = "${path.module}/../../../config/environments/kubernetes/homelab"
}

resource "helm_release" "capacity" {
  set        = [{ name = "mainPlacementRevision", value = local.main_placement_revision }]
  postrender = { binary_path = "${path.module}/../../../kubernetes/platform/main/placement/helm-post-renderer.py", args = ["--namespace", "kube-system"] }
  name       = "homelab-capacity"
  namespace  = "kube-system"
  chart      = "${path.module}/../../../charts/homelab-capacity"
  values = [file("${local.config}/capacity-values.yaml"), yamlencode({
    config        = { cacheProjects = jsondecode(file("${local.config}/../homelab-ci/cache-storage.json")) }
    chartRevision = sha256(join("", [for f in sort(tolist(fileset("${path.module}/../../../charts/homelab-capacity", "**"))) : filesha256("${path.module}/../../../charts/homelab-capacity/${f}")]))
    code          = { for f in fileset("${path.module}/../../../apps/platform/storage", "*.py") : f => file("${path.module}/../../../apps/platform/storage/${f}") }
  })]
  wait        = true
  timeout     = 300
  max_history = 5
  lifecycle {
    prevent_destroy = true
  }
}
