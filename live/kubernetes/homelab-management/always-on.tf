locals {
  runner_catalog_json = jsondecode(file("${local.config}/runner-catalog.json"))
}

resource "helm_release" "always_on" {
  depends_on = [helm_release.queue, helm_release.tailscale_operator]
  name       = "homelab-always-on"
  namespace  = "homelab-platform"
  chart      = "${path.module}/../../../charts/homelab-always-on"
  values = [
    file("${local.apps_config}/coordinator-values.yaml"),
    yamlencode({
      dns = {
        enabled = false
      }
      gatewayCode = file("${path.module}/../../../controllers/homelab-capacity/src/homelab_capacity/gateway.py")
      gateways = [for gateway in jsondecode(file("${path.module}/../../../platform/automatic-power/gateways.json")) :
        gateway if gateway.name != "gemini-gateway" || yamldecode(file("${local.apps_config}/gemini-values.yaml")).gatewayEnabled
      ]
      coordinator = {
        idleSeconds = 1800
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
