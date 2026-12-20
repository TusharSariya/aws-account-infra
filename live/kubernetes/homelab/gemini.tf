locals {
  gemini       = yamldecode(file("${local.config}/gemini-values.yaml"))
  gemini_chart = "${path.module}/../../../charts/homelab-gemini-studio"
}
resource "helm_release" "gemini" {
  count     = local.gemini.enabled ? 1 : 0
  name      = "homelab-gemini-studio"
  namespace = "homelab-services"
  chart     = local.gemini_chart
  values = [
    file("${local.config}/gemini-values.yaml"),
    yamlencode({
      chartRevision = sha256(join("", [for f in sort(tolist(fileset(local.gemini_chart, "**"))) : filesha256("${local.gemini_chart}/${f}")]))
    })
  ]
  postrender  = { binary_path = "${path.module}/../../../kubernetes/platform/main/placement/helm-post-renderer.py", args = ["--namespace", "homelab-services"] }
  wait        = true
  timeout     = 900
  max_history = 5
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = !local.gemini.expose || local.gemini.gatewayEnabled
      error_message = "Deploy and validate the private wake gateway before enabling ingress."
    }
  }
}
