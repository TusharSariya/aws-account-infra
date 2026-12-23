{{- define "homelab-queue.namespaces" -}}
{{- $namespaces := list -}}
{{- range .Values.queues -}}
{{- $namespaces = append $namespaces .namespace -}}
{{- end -}}
{{- $namespaces | uniq | toJson -}}
{{- end -}}
