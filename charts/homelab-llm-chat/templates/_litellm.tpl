{{- define "homelab-chat.litellmConfig" -}}
{{- dict
  "model_list" .Values.litellm.models
  "general_settings" (dict "master_key" "os.environ/LITELLM_MASTER_KEY")
  "litellm_settings" (dict "drop_params" true)
  | toYaml -}}
{{- end -}}

{{- define "homelab-chat.litellmContainer" -}}
{{- $litellmImage := required "litellm.image is required" .values.litellm.image -}}
{{- if not (contains "@sha256:" $litellmImage) }}
{{- fail "litellm.image must carry an immutable @sha256: digest" }}
{{- end }}
- name: litellm
  image: {{ $litellmImage | quote }}
  args:
    - --config
    - /etc/litellm/config.yaml
    - --port
    - {{ .values.litellm.port | quote }}
    - --host
    - "0.0.0.0"
  ports:
    - name: {{ ternary "litellm-http" "http" .grouped }}
      containerPort: {{ .values.litellm.port }}
  env:
    - name: HOME
      value: /tmp
    - name: TMPDIR
      value: /tmp
    - name: XDG_CACHE_HOME
      value: /tmp/.cache
    - name: TIKTOKEN_CACHE_DIR
      value: /tmp/tiktoken
    - name: LITELLM_TELEMETRY
      value: "False"
    - name: LITELLM_LOG
      value: INFO
  {{- if .values.portable }}
    {{- range list "LITELLM_MASTER_KEY" "OPENAI_API_KEY" "DEEPSEEK_API_KEY" "GEMINI_API_KEY" "ANTHROPIC_API_KEY" }}
    - name: {{ . }}
      valueFrom:
        secretKeyRef:
          name: {{ $.values.secretName }}
          key: {{ . }}
          optional: {{ ne . "LITELLM_MASTER_KEY" }}
    {{- end }}
  {{- else }}
  envFrom:
    - secretRef:
        name: {{ .values.secretName }}
  {{- end }}
  resources:
{{ toYaml .values.litellm.resources | indent 4 }}
  securityContext:
  {{- if .grouped }}
    runAsNonRoot: true
    runAsUser: 65532
    runAsGroup: 65532
  {{- end }}
    allowPrivilegeEscalation: false
    capabilities:
      drop:
        - ALL
  readinessProbe:
    httpGet:
      path: /health/liveliness
      port: {{ ternary "litellm-http" "http" .grouped }}
    initialDelaySeconds: 10
    periodSeconds: 10
  livenessProbe:
    httpGet:
      path: /health/liveliness
      port: {{ ternary "litellm-http" "http" .grouped }}
    initialDelaySeconds: 20
    periodSeconds: 20
  volumeMounts:
    - name: config
      mountPath: /etc/litellm
      readOnly: true
    - name: {{ ternary "litellm-tmp" "tmp" .grouped }}
      mountPath: /tmp
{{- end -}}
