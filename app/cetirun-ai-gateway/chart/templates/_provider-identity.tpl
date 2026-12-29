{{/*
Copyright (c) Microsoft Corporation.
Licensed under the MIT License.
*/}}

{{/*
Credentials and selectors that must not become process-wide defaults for
routes using Workload Identity. Explicit per-model authentication stays intact.
Keep this contract aligned with the deployment preflight.
LiteLLM requires a callable azure_ad_token_provider; a YAML string is not one.
*/}}
{{- define "cetirun-ai-gateway.providerIdentityCredentialKeys" -}}
{{- $reserved := dict -}}
{{- if dig "enabled" false (.Values.providerIdentity | default dict) -}}
{{- range .Values.models -}}
{{- $params := .litellm_params | default dict -}}
{{- $model := get $params "model" | toString -}}
{{- $explicit := false -}}
{{- range $group := list (list "api_key") (list "azure_ad_token") (list "tenant_id" "client_id" "client_secret") (list "client_id" "azure_username" "azure_password") -}}
{{- $complete := true -}}
{{- range $key := $group -}}
{{- $value := get $params $key -}}
{{- if or (not (kindIs "string" $value)) (not $value) -}}
{{- $complete = false -}}
{{- end -}}
{{- end -}}
{{- if $complete -}}{{- $explicit = true -}}{{- end -}}
{{- end -}}
{{- if and (not $explicit) (or (hasPrefix "azure_ai/" $model) (hasPrefix "azure/" $model)) -}}
{{- range list "AZURE_CLIENT_SECRET" "AZURE_AD_TOKEN" "AZURE_USERNAME" "AZURE_PASSWORD" "AZURE_CLIENT_CERTIFICATE_PATH" "AZURE_CLIENT_CERTIFICATE_PASSWORD" "AZURE_CLIENT_SEND_CERTIFICATE_CHAIN" "AZURE_CERTIFICATE_PATH" "AZURE_CERTIFICATE_PASSWORD" "AZURE_CREDENTIAL" "AZURE_TOKEN_CREDENTIALS" "AZURE_SCOPE" -}}
{{- $_ := set $reserved . true -}}
{{- end -}}
{{- if hasPrefix "azure_ai/" $model -}}
{{- $_ := set $reserved "AZURE_AI_API_KEY" true -}}
{{- else -}}
{{- $_ := set $reserved "AZURE_API_KEY" true -}}
{{- $_ = set $reserved "AZURE_OPENAI_API_KEY" true -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- dict "keys" (keys $reserved | sortAlpha) | toJson -}}
{{- end -}}

{{/*
Standalone installs and upgrades inspect the existing Secret before submitting
workloads. Client-only renders cannot inspect external Secrets: their default
capabilities omit discovered resource kinds such as v1/Secret. Inline values
are checked in both modes. Lookup errors (including denied reads) fail Helm.
*/}}
{{- define "cetirun-ai-gateway.validateProviderIdentityCredentials" -}}
{{- $reserved := (include "cetirun-ai-gateway.providerIdentityCredentialKeys" . | fromJson).keys -}}
{{- if $reserved -}}
{{- $present := keys (.Values.providerCredentials.inline | default dict) -}}
{{- with .Values.providerCredentials.existingSecret -}}
{{- $secret := lookup "v1" "Secret" $.Release.Namespace . -}}
{{- if $secret -}}
{{- $present = concat (keys ($secret.data | default dict)) (keys ($secret.stringData | default dict)) -}}
{{- else if $.Capabilities.APIVersions.Has "v1/Secret" -}}
{{- fail (printf "providerIdentity requires existing provider Secret %s/%s before installation or upgrade" $.Release.Namespace .) -}}
{{- end -}}
{{- end -}}
{{- $conflicts := list -}}
{{- range $reserved -}}
{{- if has . $present -}}{{- $conflicts = append $conflicts . -}}{{- end -}}
{{- end -}}
{{- if $conflicts -}}
{{- fail (printf "Keyless Azure routes using providerIdentity conflict with provider Secret keys: %s; use distinct Secret keys and explicit per-model os.environ references for other credentials" (join ", " $conflicts)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
