{{/*
Expand the name of the chart.
*/}}
{{- define "dsh-agents-as-service.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "dsh-agents-as-service.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "dsh-agents-as-service.labels" -}}
helm.sh/chart: {{ include "dsh-agents-as-service.chart" . }}
{{ include "dsh-agents-as-service.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "dsh-agents-as-service.selectorLabels" -}}
app.kubernetes.io/name: {{ include "dsh-agents-as-service.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}
