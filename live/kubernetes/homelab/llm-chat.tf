resource "helm_release" "llm_chat" {
  set        = [{ name = "mainPlacementRevision", value = local.main_placement_revision }]
  postrender = { binary_path = "${path.module}/../../../kubernetes/platform/main/placement/helm-post-renderer.py", args = ["--namespace", "homelab-services"] }
  name       = "homelab-llm-chat"
  namespace  = "homelab-services"
  chart      = "${path.module}/../../../charts/homelab-llm-chat"
  values = [
    file("${local.config}/llm-chat-values.yaml"),
    yamlencode({
      chartRevision = sha256(join("", [
        for f in sort(tolist(fileset("${path.module}/../../../charts/homelab-llm-chat", "**"))) :
        filesha256("${path.module}/../../../charts/homelab-llm-chat/${f}")
      ]))
    })
  ]
  wait        = true
  replace     = true
  timeout     = 600
  max_history = 5
  lifecycle {
    prevent_destroy = true
  }
}
