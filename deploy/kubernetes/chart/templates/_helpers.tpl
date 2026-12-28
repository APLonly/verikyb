{{- define "verikyb.name" -}}
{{- .Release.Name | trunc 40 | trimSuffix "-" -}}
{{- end -}}
{{- define "verikyb.labels" -}}
app.kubernetes.io/name: verikyb
app.kubernetes.io/instance: {{ .Release.Name | quote }}
{{- end -}}
{{- define "verikyb.localGuard" -}}
{{- if or (not .Values.localKind) (ne .Release.Namespace "verikyb-kind") -}}
{{- fail "This chart targets only the dedicated local verikyb-kind namespace." -}}
{{- end -}}
{{- if or (ne .Values.image.pullPolicy "Never") (ne .Values.image.repository "verikyb-local") (not (regexMatch "^dev-[a-f0-9]{7,40}$" .Values.image.tag)) -}}
{{- fail "Set image.tag to dev-<commit>, the image built from that commit and loaded into kind." -}}
{{- end -}}
{{- end -}}
