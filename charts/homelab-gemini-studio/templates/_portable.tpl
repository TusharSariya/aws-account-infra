{{- define "studio.portable.podSecurity" -}}
runAsNonRoot: true
runAsUser: 1000
runAsGroup: 1000
fsGroup: 1000
seccompProfile: {type: RuntimeDefault}
{{- end }}

{{- define "studio.portable.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: {drop: [ALL]}
{{- end }}

{{- define "studio.portable.labels" -}}
app: {{ .app }}
{{- if .queue }}
kueue.x-k8s.io/queue-name: {{ .queue }}
kueue.x-k8s.io/priority-class: {{ .priority }}
{{- end }}
{{- end }}

{{- define "studio.portable.job" -}}
apiVersion: batch/v1
kind: Job
metadata:
  labels:
{{ include "studio.portable.labels" (dict "app" .app "queue" "homelab-background" "priority" "homelab-compute") | indent 4 }}
spec:
  suspend: true
  parallelism: 1
  completions: 1
  backoffLimit: 0
  activeDeadlineSeconds: {{ .deadline }}
  ttlSecondsAfterFinished: 900
  template:
    metadata:
      # Native Job integration queues the Job. A queue label on the Pod would
      # also invoke the Pod integration.
      labels: {app: {{ .app }}}
    spec:
      restartPolicy: Never
      serviceAccountName: {{ .app }}
      automountServiceAccountToken: false
      imagePullSecrets: [{name: gemini-ghcr}]
      priorityClassName: homelab-nonpreempting
      nodeSelector: {homelab.tfdraw.dev/stateless-compute: "true"}
      terminationGracePeriodSeconds: 20
      securityContext:
{{ include "studio.portable.podSecurity" . | indent 8 }}
      containers:
        - name: {{ .role }}
          image: {{ .image | quote }}
          command: [node, --import, tsx, {{ .script | quote }}]
          resources:
{{ toYaml .resources | indent 12 }}
          securityContext:
{{ include "studio.portable.containerSecurity" . | indent 12 }}
          env:
            - {name: {{ .urlKey }}, value: "http://gemini-studio:3002"}
            - {name: {{ .batchKey }}, value: "4"}
            - name: STUDIO_BACKGROUND_TOKEN
              valueFrom: {secretKeyRef: {name: gemini-background, key: {{ .role }}}}
          volumeMounts:
            - {name: tmp, mountPath: /tmp}
      volumes:
        - name: tmp
          emptyDir: {sizeLimit: 512Mi}
{{- end }}
