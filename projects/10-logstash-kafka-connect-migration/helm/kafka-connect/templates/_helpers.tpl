{{/*
Expand the name of the chart.
*/}}
{{- define "kafka-connect.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "kafka-connect.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "kafka-connect.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "kafka-connect.labels" -}}
helm.sh/chart: {{ include "kafka-connect.chart" . }}
{{ include "kafka-connect.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "kafka-connect.selectorLabels" -}}
app.kubernetes.io/name: {{ include "kafka-connect.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Job, CronJob 파드 라벨 — selectorLabels 를 쓰면 안 된다.

Service 와 Deployment 는 selectorLabels(name + instance)로 워커 파드를 고른다.
Job 파드에 같은 라벨을 붙이면 실행 중에 Service endpoint 로 들어가, 워커로 보낸
REST 요청 일부가 8083 을 열지 않은 Job 파드 자신으로 가서 실패한다.
실측(2026-11-11, kafka-connect-pilot): register Job 이 일부 커넥터만 PUT 하고 종료했고,
실패한 요청은 워커 access log 에 없었다. curl | grep 실패가 "plugin 미인식"으로 찍히는 오탐도 났다.

그래서 name 을 빼고 component 로 구분한다. instance 는 남겨 릴리스별로 파드를 찾을 수 있게 한다
(kubectl get pods -l app.kubernetes.io/instance=<릴리스>,app.kubernetes.io/component=register).
사용: include "kafka-connect.jobPodLabels" (dict "ctx" . "component" "register")
*/}}
{{- define "kafka-connect.jobPodLabels" -}}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "kafka-connect.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "kafka-connect.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}
