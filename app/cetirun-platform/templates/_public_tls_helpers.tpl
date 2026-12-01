{{/*
Copyright (c) Microsoft Corporation.
Licensed under the MIT License.
*/}}

{{- define "cetirun-platform.publicTLS.validate" -}}
{{- $settings := .Values.publicTLS -}}
{{- $domain := required "publicTLS.domain is required when publicTLS.enabled is true" $settings.domain -}}
{{- if or (gt (len $domain) 253) (not (regexMatch `^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$` $domain)) -}}
{{- fail "publicTLS.domain must be one lowercase DNS hostname without a wildcard" -}}
{{- end -}}
{{- $instanceSuffix := $settings.instanceDomainSuffix | default "" -}}
{{- $legacy := $settings.legacyDomain -}}
{{- if not (kindIs "string" $legacy) -}}
{{- fail "publicTLS.legacyDomain must be a hostname string or empty" -}}
{{- end -}}
{{- if $legacy -}}
{{- if or (gt (len $legacy) 253) (not (regexMatch `^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$` $legacy)) (regexMatch `^[0-9.]+$` $legacy) -}}
{{- fail "publicTLS.legacyDomain must be one lowercase DNS hostname without a wildcard or IP address" -}}
{{- end -}}
{{- if or (eq $legacy $domain) (and $instanceSuffix (or (eq $legacy $instanceSuffix) (hasSuffix (printf ".%s" $instanceSuffix) $legacy))) -}}
{{- fail "publicTLS.legacyDomain must differ from domain and be outside instanceDomainSuffix" -}}
{{- end -}}
{{- end -}}
{{- if $instanceSuffix -}}
{{- if or (gt (len $instanceSuffix) 253) (not (regexMatch `^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$` $instanceSuffix)) -}}
{{- fail "publicTLS.instanceDomainSuffix must be one lowercase DNS hostname without a wildcard" -}}
{{- end -}}
{{- $dns := $settings.acme.azureDNS | default dict -}}
{{- range $field := list "subscriptionID" "resourceGroupName" "hostedZoneName" "managedIdentityClientID" "managedIdentityResourceID" "oidcIssuer" -}}
{{- if not (get $dns $field) -}}
{{- fail (printf "publicTLS.acme.azureDNS.%s is required for instanceDomainSuffix" $field) -}}
{{- end -}}
{{- end -}}
{{- if not (regexMatch `^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$` $dns.hostedZoneName) -}}
{{- fail "publicTLS.acme.azureDNS.hostedZoneName must be a DNS hostname" -}}
{{- end -}}
{{- end -}}
{{- if not (regexMatch `^[a-z0-9]([-a-z0-9]*[a-z0-9])?$` $settings.ingressNamespace) -}}
{{- fail "publicTLS.ingressNamespace must be a Kubernetes namespace name" -}}
{{- end -}}
{{- $serviceSuffix := printf ".%s.svc.cluster.local" $settings.ingressNamespace -}}
{{- if or (not (hasSuffix $serviceSuffix $settings.ingressServiceHostname)) (not (regexMatch `^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$` $settings.ingressServiceHostname)) -}}
{{- fail "publicTLS.ingressServiceHostname must be an explicit Service hostname in publicTLS.ingressNamespace" -}}
{{- end -}}
{{- if not (regexMatch `^[a-z0-9]([-a-z0-9]*[a-z0-9])?$` $settings.gateway.name) -}}
{{- fail "publicTLS.gateway.name must be a Kubernetes name" -}}
{{- end -}}
{{- range $setting := list $settings.acme.stagingCertificateEnabled $settings.acme.productionCertificateEnabled -}}
{{- if not (kindIs "bool" $setting) -}}
{{- fail "publicTLS.acme certificate enabled settings must be booleans" -}}
{{- end -}}
{{- if $instanceSuffix -}}
{{- range $setting := list $settings.acme.instanceStagingCertificateEnabled $settings.acme.instanceProductionCertificateEnabled -}}
{{- if not (kindIs "bool" $setting) -}}
{{- fail "publicTLS.acme instance certificate enabled settings must be booleans" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $name := list $settings.acme.stagingIssuerName $settings.acme.productionIssuerName $settings.acme.stagingCertificateName $settings.acme.productionCertificateName $settings.acme.stagingSecretName $settings.acme.productionSecretName -}}
{{- if not (regexMatch `^[a-z0-9]([-a-z0-9]*[a-z0-9])?$` $name) -}}
{{- fail "publicTLS.acme issuer, certificate, and Secret names must be Kubernetes names" -}}
{{- end -}}
{{- if $instanceSuffix -}}
{{- range $name := list $settings.acme.instanceStagingIssuerName $settings.acme.instanceProductionIssuerName $settings.acme.instanceStagingCertificateName $settings.acme.instanceProductionCertificateName $settings.acme.instanceStagingSecretName $settings.acme.instanceProductionSecretName -}}
{{- if not (regexMatch `^[a-z0-9]([-a-z0-9]*[a-z0-9])?$` $name) -}}
{{- fail "publicTLS.acme instance issuer, certificate, and Secret names must be Kubernetes names" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if eq $settings.acme.stagingIssuerName $settings.acme.productionIssuerName -}}
{{- fail "publicTLS.acme staging and production issuer names must differ" -}}
{{- end -}}
{{- if and $settings.acme.stagingCertificateEnabled $settings.acme.productionCertificateEnabled (eq $settings.acme.stagingSecretName $settings.acme.productionSecretName) -}}
{{- fail "publicTLS.acme staging and production Secret names must differ" -}}
{{- end -}}
{{- if and $settings.acme.stagingCertificateEnabled $settings.acme.productionCertificateEnabled (eq $settings.acme.stagingCertificateName $settings.acme.productionCertificateName) -}}
{{- fail "publicTLS.acme staging and production certificate names must differ" -}}
{{- end -}}
{{- end -}}

{{- define "cetirun-platform.publicTLS.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: cetirun
{{- end -}}

{{- define "cetirun-platform.publicTLS.keep" -}}
helm.sh/resource-policy: keep
{{- end -}}
