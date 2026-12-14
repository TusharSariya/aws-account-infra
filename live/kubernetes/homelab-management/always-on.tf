locals {
  lifecycle_values    = yamldecode(file("${local.apps_config}/lifecycle-values.yaml"))
  runner_catalog_json = jsondecode(file("${local.config}/runner-catalog.json"))
}

resource "helm_release" "always_on" {
  depends_on = [helm_release.queue]
  name       = "homelab-always-on"
  namespace  = "homelab-platform"
  chart      = "${path.module}/../../../charts/homelab-always-on"
  values = [
    file("${local.apps_config}/coordinator-values.yaml"),
    yamlencode({
      gatewayCode = file("${path.module}/../../../controllers/homelab-capacity/src/homelab_capacity/gateway.py")
      gateways    = jsondecode(file("${path.module}/../../../platform/automatic-power/gateways.json"))
      coordinator = {
        idleSeconds = local.lifecycle_values.config.idleTimeoutSeconds
        capacity = {
          pool    = local.pool
          catalog = local.runner_catalog_json
        }
      }
      chartRevision = sha256(join("", [
        for f in sort(tolist(fileset("${path.module}/../../../charts/homelab-always-on", "**"))) :
        filesha256("${path.module}/../../../charts/homelab-always-on/${f}")
      ]))
    })
  ]
  wait        = true
  timeout     = 300
  max_history = 5
  lifecycle { prevent_destroy = true }
}
