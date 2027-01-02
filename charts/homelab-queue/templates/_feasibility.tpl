{{/* Scheduler request: max(steady containers + sidecars, each ordered init
     peak), plus overhead, times the minimum indivisible replica count. */}}
{{- define "homelab-queue.effective-request" -}}
{{- $r := printf "%q" . -}}
(
  ([(p.spec.containers + p.init.filter(c, has(c.restartPolicy) && c.restartPolicy == 'Always')).map(c,
      has(c.resources) && has(c.resources.requests) && {{ $r }} in c.resources.requests
      ? quantity(c.resources.requests[{{ $r }}]).asApproximateFloat() : 0.0).sum()] +
    p.init.map(c,
      (has(c.resources) && has(c.resources.requests) && {{ $r }} in c.resources.requests
       ? quantity(c.resources.requests[{{ $r }}]).asApproximateFloat() : 0.0) +
      p.init.filter(s, has(s.restartPolicy) && s.restartPolicy == 'Always' &&
        p.init.indexOf(s) < p.init.indexOf(c)).map(s,
        has(s.resources) && has(s.resources.requests) && {{ $r }} in s.resources.requests
        ? quantity(s.resources.requests[{{ $r }}]).asApproximateFloat() : 0.0).sum())).max() +
  (has(p.spec.overhead) && {{ $r }} in p.spec.overhead
   ? quantity(p.spec.overhead[{{ $r }}]).asApproximateFloat() : 0.0)
) * double(p.count)
{{- end -}}

{{- define "homelab-queue.profile-host" -}}
(!has(p.spec.nodeName) || p.spec.nodeName == '' || p.spec.nodeName == h) &&
(!has(p.spec.nodeSelector) || !('kubernetes.io/hostname' in p.spec.nodeSelector) ||
  p.spec.nodeSelector['kubernetes.io/hostname'] == h) &&
(!has(p.spec.affinity) || !has(p.spec.affinity.nodeAffinity) ||
  !has(p.spec.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution) ||
  p.spec.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms.exists(t,
    (has(t.matchExpressions) || has(t.matchFields)) &&
    (!has(t.matchExpressions) || t.matchExpressions.all(e,
      e.key != 'kubernetes.io/hostname' ||
      (e.operator == 'In' ? h in e.values :
       e.operator == 'NotIn' ? !(h in e.values) :
       e.operator == 'Exists'))) &&
    (!has(t.matchFields) || t.matchFields.all(e,
      e.key != 'metadata.name' ||
      (e.operator == 'In' ? h in e.values : e.operator == 'NotIn' && !(h in e.values))))))
{{- end -}}
{{- define "homelab-queue.protected-ceiling" -}}
(h in variables.reserves ? [quantity(variables.profiles[h][{{ . | quote }}]).asApproximateFloat(), quantity(variables.reserves[h][{{ . | quote }}]).asApproximateFloat()].min() : 0.0)
{{- end -}}

{{- define "homelab-queue.standard-ceiling" -}}
(quantity(variables.profiles[h][{{ . | quote }}]).asApproximateFloat() - {{ include "homelab-queue.protected-ceiling" . }})
{{- end -}}
