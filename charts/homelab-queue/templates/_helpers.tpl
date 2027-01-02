{{- define "homelab-queue.namespaces" -}}
{{- $namespaces := list -}}
{{- range .Values.queues -}}
{{- $namespaces = append $namespaces .namespace -}}
{{- end -}}
{{- $namespaces | uniq | toJson -}}
{{- end -}}

{{- define "homelab-queue.interactive-apps" -}}
['open-webui', 'litellm', 'gemini-studio', 'gemini-generation']
{{- end -}}
