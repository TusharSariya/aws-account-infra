# Replace the corresponding parent .tf file only in its reviewed handoff PR.
removed {
  from = helm_release.llm_chat
  lifecycle { destroy = false }
}
