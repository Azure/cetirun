{{/*
Copyright (c) Microsoft Corporation.
Licensed under the MIT License.
*/}}
{{- $config := deepCopy .Values.hermes.config }}
{{- $model := required "secrets.model must be set by the CetiRun operator or Helm values" .Values.secrets.model }}
{{- $gateway := .Values.aiGateway | default dict }}
{{- /* On the platform AI Gateway: one provider holding the models the Gateway
   offers this Agent, with their context windows. Hermes reads the Agent's key
   from the container environment, so the key is in neither this file nor
   Hermes' .env. Discovery stays off: the list is the operator's. A model the
   Gateway reports as accepting images gets them with a request; for the
   others, Hermes has a model describe the image first. The others are left
   unmarked, not marked false: false would stop Hermes from asking the model
   itself to describe an image. */}}
{{- $models := dict }}
{{- $visionModels := dig "visionModels" (list) $gateway }}
{{- range (dig "models" (list) $gateway) }}
{{- $entry := dict }}
{{- if .contextWindow }}
{{- $_ := set $entry "context_length" (int .contextWindow) }}
{{- end }}
{{- if has .id $visionModels }}
{{- $_ := set $entry "supports_vision" true }}
{{- end }}
{{- $_ := set $models (printf "%v" .id) $entry }}
{{- end }}
{{- if not (hasKey $models $model) }}
{{- $_ := set $models $model (dict) }}
{{- end }}
{{- $providers := dict }}
{{- $_ := set $providers "cetirun-gateway" (dict
      "name" "CetiRun AI Gateway"
      "api" (required "secrets.apiBase must be set for the AI Gateway" .Values.secrets.apiBase)
      "key_env" (dig "hermes" "keyEnv" "CETIRUN_GATEWAY_API_KEY" $gateway)
      "transport" "chat_completions"
      "default_model" $model
      "discover_models" false
      "models" $models) }}
{{- $_ := set $config "providers" $providers }}
{{- $_ := set $config "model" (dict "default" $model "provider" "cetirun-gateway") }}
{{- /* Whether each Gateway model reasons, from aiGateway.reasoningModels:
   Hermes sends its default reasoning effort, medium, only to a model that
   does, and its Webapp offers reasoning levels only for those. Hermes reads
   the request's value under its runtime provider, custom, and the Webapp's
   under the provider's name. An effort the owner sets reaches any model;
   the Gateway sends each a level it takes. Hermes takes the entry of a
   model's exact name, else of a name that differs in case only, first in
   order; and the provider's _default, else the global one, only for a model
   without an entry, as these providers have no catalog. So the flag joins
   the entry that Hermes would take, and a new entry starts from that
   _default, without its context_window: Hermes takes the context window
   of an entry over the Gateway's, and that of a _default only where
   nothing else gives one. A range over a map visits its names in sorted
   order. */}}
{{- $reasoningModels := dig "reasoningModels" (list) $gateway }}
{{- $overrides := dig "model_overrides" (dict) $config }}
{{- range $provider := list "custom" "cetirun-gateway" }}
{{- $section := dig $provider (dict) $overrides }}
{{- if not (kindIs "map" $section) }}
{{- $section = dict }}
{{- end }}
{{- $default := index $section "_default" }}
{{- if not (kindIs "map" $default) }}
{{- $default = dig "_default" (dict) $overrides }}
{{- end }}
{{- range (dig "models" (list) $gateway) }}
{{- $id := printf "%v" .id }}
{{- $key := "" }}
{{- if kindIs "map" (index $section $id) }}
{{- $key = $id }}
{{- else }}
{{- range $name, $entry := $section }}
{{- if and (not $key) (ne $name "_default") (eq (lower $name) (lower $id)) (kindIs "map" $entry) }}
{{- $key = $name }}
{{- end }}
{{- end }}
{{- end }}
{{- $override := dict }}
{{- if $key }}
{{- $override = index $section $key }}
{{- else }}
{{- $key = $id }}
{{- if kindIs "map" $default }}
{{- $override = deepCopy $default }}
{{- $_ := unset $override "context_window" }}
{{- end }}
{{- end }}
{{- $_ := set $override "supports_reasoning" (has .id $reasoningModels) }}
{{- $_ := set $section $key $override }}
{{- end }}
{{- $_ := set $overrides $provider $section }}
{{- end }}
{{- $_ := set $config "model_overrides" $overrides }}
{{- /* Ends a turn at the AI Gateway's answer that a provider refused its
   credentials, which Hermes would otherwise retry for minutes. */}}
{{- $plugins := dig "plugins" (dict) $config }}
{{- $_ := set $plugins "enabled" (append (dig "enabled" (list) $plugins) "cetirun-gateway-errors" | uniq) }}
{{- $_ := set $config "plugins" $plugins }}
{{- $contextSkills := and (or (not .Values.sandboxWorkload) (dig "reconciled" false (.Values.sandboxWorkload | default dict))) (dig "enabled" false (.Values.memoryContext | default dict)) }}
{{- if or .Values.skills.shared $contextSkills }}
{{- $skills := dig "skills" (dict) $config }}
{{- $existingDirs := dig "external_dirs" (list) $skills }}
{{- if .Values.skills.shared }}{{- $existingDirs = append $existingDirs .Values.skills.mountPath }}{{- end }}
{{- if $contextSkills }}{{- $existingDirs = append $existingDirs "/home/vibe/.agents/skills" }}{{- end }}
{{- if $contextSkills }}{{- $existingDirs = append $existingDirs "/opt/cetirun-memory/skills" }}{{- end }}
{{- $_ := set $skills "external_dirs" ($existingDirs | uniq) }}
{{- $_ := set $config "skills" $skills }}
{{- end }}
{{- if .Values.skills.npm }}
{{- $skills := dig "skills" (dict) $config }}
{{- $existingDirs := dig "external_dirs" (list) $skills }}
{{- $npmDirs := .SkillDirs }}
{{- $_ := set $skills "external_dirs" (concat $existingDirs $npmDirs | uniq) }}
{{- $_ := set $config "skills" $skills }}
{{- end }}
{{- if $contextSkills }}
{{- $plugins := dig "plugins" (dict) $config }}
{{- $_ := set $plugins "enabled" (append (dig "enabled" (list) $plugins) "cetirun-memory-context" | uniq) }}
{{- $_ := set $config "plugins" $plugins }}
{{- end }}
{{- /* The CetiRun session log: the logger sidecar copies what this plugin writes. */}}
{{- if .Values.logger.enabled }}
{{- $plugins := dig "plugins" (dict) $config }}
{{- $_ := set $plugins "enabled" (append (dig "enabled" (list) $plugins) "cetirun-session-log" | uniq) }}
{{- $_ := set $config "plugins" $plugins }}
{{- end }}
{{- if .Values.connectionsMCP.enabled }}
{{- $servers := dig "mcp_servers" (dict) $config }}
{{- $_ := set $servers "cetirun-connections" (dict "url" .Values.connectionsMCP.url "transport" "streamable-http" "strict_redirect_headers" true "ssl_verify" true) }}
{{- $_ := set $config "mcp_servers" $servers }}
{{- else }}
{{- $servers := dig "mcp_servers" (dict) $config }}
{{- $_ := unset $servers "cetirun-connections" }}
{{- end }}
{{ $config | toYaml }}
