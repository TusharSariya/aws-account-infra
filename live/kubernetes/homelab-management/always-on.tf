locals {
  runner_catalog_json = jsondecode(file("${local.config}/runner-catalog.json"))
}

locals {
  # Both default to false, which leaves the rendered values unchanged.
  gemini_cutover = yamldecode(file("${local.apps_config}/gemini-cutover.yaml"))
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
        merge(gateway, { for key, value in { activityPolicy = "gemini-studio-portable" } :
          key => value if gateway.name == "gemini-gateway" && local.gemini_cutover.portableGateway
        })
        if gateway.name != "gemini-gateway" || yamldecode(file("${local.apps_config}/gemini-values.yaml")).gatewayEnabled
      ]
      coordinator = merge({
        idleSeconds = 1800
        capacity = {
          pool    = local.pool
          catalog = local.runner_catalog_json
        }
      }, { for key, value in { studioPlacement = true } : key => value if local.gemini_cutover.enabled })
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
