// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package server

import (
	"io/fs"
	"net/http"

	"github.com/Azure/CetiRun/app/cetirun-portal/internal/handler"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/instanceauth"
)

// New creates and configures the HTTP server mux.
func New(
	staticFS fs.FS,
	instanceHandler *handler.InstanceHandler,
	healthHandler *handler.HealthHandler,
	featuresHandler *handler.FeaturesHandler,
	configHandler *handler.ConfigHandler,
	meHandler *handler.MeHandler,
	adminTeamHandler *handler.AdminTeamHandler,
	adminInstanceHandler *handler.AdminInstanceHandler,
	adminPolicyHandler *handler.AdminPolicyHandler,
	authMiddleware func(http.Handler) http.Handler,
	requireAdmin func(http.Handler) http.Handler,
	toolConnectionsHandlers ...*handler.ToolConnectionsHandler,
) *http.ServeMux {
	mux := http.NewServeMux()

	// Health endpoints (no auth at pod level; external access may be restricted at ingress/gateway).
	mux.HandleFunc("GET /healthz", healthHandler.Liveness)
	mux.HandleFunc("GET /readyz", healthHandler.Readiness)

	// Features endpoint: no auth required, safe to expose publicly.
	mux.HandleFunc("GET /api/features", featuresHandler.GetFeatures)

	// Public config endpoint (no auth required — serves static portal configuration).
	mux.HandleFunc("GET /api/v1/config", configHandler.GetConfig)

	if instanceHandler.InstanceAuth != nil {
		mux.HandleFunc("GET "+instanceauth.AuthPrefix+"start", instanceHandler.InstanceAuth.Start)
		mux.HandleFunc("GET "+instanceauth.AuthPrefix+"callback", instanceHandler.InstanceAuth.Callback)
		mux.HandleFunc("GET /oauth2/sign_out", instanceHandler.InstanceAuth.SignOutPage)
		mux.HandleFunc("POST "+instanceauth.LogoutPath, instanceHandler.InstanceAuth.Logout)
	}

	var toolConnectionsHandler *handler.ToolConnectionsHandler
	if len(toolConnectionsHandlers) > 0 {
		toolConnectionsHandler = toolConnectionsHandlers[0]
	}
	if toolConnectionsHandler != nil {
		// The callbacks of the connection providers, outside the Portal's
		// sign-in.
		mux.HandleFunc("GET /api/v1/connections/callback", toolConnectionsHandler.ConnectionCallback)
		mux.HandleFunc("POST /api/v1/connections/callback", toolConnectionsHandler.ConnectionCallback)
		mux.HandleFunc("GET /api/v1/connections/github-app/setup", toolConnectionsHandler.GitHubAppSetup)
	}

	// API endpoints (auth headers validated by middleware).
	api := newAPI(instanceHandler, meHandler, adminTeamHandler, adminInstanceHandler, adminPolicyHandler, requireAdmin, toolConnectionsHandler)

	// Inside the authentication: each change writes an audit line that names
	// the signed-in user.
	var apiHandler http.Handler = handler.AuditChanges(api)
	if instanceHandler.InstanceAuth != nil {
		apiHandler = instanceHandler.InstanceAuth.ObservePortal(apiHandler)
	}
	mux.Handle("/api/", authMiddleware(portalBrowserBoundary(instanceHandler.Config.PortalOrigin, apiHandler)))

	// Internal endpoint for Istio EnvoyFilter ownership check.
	// Intentionally NOT registered here — served on a separate internal port (:8081)
	// that is not exposed via Istio VirtualService, preventing external access.
	// See NewInternalMux().

	// SPA: serve static files, fallback to index.html for client-side routing.
	fileServer := http.FileServer(http.FS(staticFS))
	mux.Handle("/", spaHandler(fileServer, staticFS))

	return mux
}

// newAPI registers the routes of the Portal API, which need a signed-in user.
// Each route that can change something names the change of its audit line.
func newAPI(
	instanceHandler *handler.InstanceHandler,
	meHandler *handler.MeHandler,
	adminTeamHandler *handler.AdminTeamHandler,
	adminInstanceHandler *handler.AdminInstanceHandler,
	adminPolicyHandler *handler.AdminPolicyHandler,
	requireAdmin func(http.Handler) http.Handler,
	toolConnectionsHandler *handler.ToolConnectionsHandler,
) *handler.APIMux {
	api := handler.NewAPIMux()
	if instanceHandler.InstanceAuth != nil {
		api.HandleFunc("GET "+instanceauth.AuthorizePath, instanceHandler.InstanceAuth.Authorize)
	}
	chatHandler := handler.NewChatHandler(instanceHandler)
	api.HandleFunc("GET /api/v1/instances/{name}/chat", chatHandler.Describe)
	api.HandleFunc("GET /api/v1/instances/{name}/chat/v1/models", chatHandler.Models)
	// A chat message changes nothing.
	api.HandleNoChange("POST /api/v1/instances/{name}/chat/v1/chat/completions", chatHandler.Complete)
	api.HandleFunc("GET /api/v1/me", meHandler.GetMe)
	api.HandleFunc("GET /api/v1/instance/create-options", instanceHandler.GetCreateOptions)
	api.HandleFunc("GET /api/v1/instance", instanceHandler.GetInstance)
	api.HandleChange("POST /api/v1/instance", handler.AgentChange("agent.create", handler.NameFromHandler), instanceHandler.CreateInstance)
	api.HandleChange("PATCH /api/v1/instance", handler.AgentChange("agent.update", handler.NameFromAlias), instanceHandler.UpdateInstance)
	api.HandleChange("DELETE /api/v1/instance", handler.AgentChange("agent.delete", handler.NameFromAlias), instanceHandler.DeleteInstance)
	api.HandleChange("POST /api/v1/instance/upgrade", handler.AgentChange("agent.upgrade", handler.NameFromAlias), instanceHandler.UpgradeInstance)
	api.HandleChange("POST /api/v1/instance/restart", handler.AgentChange("agent.restart", handler.NameFromAlias), instanceHandler.RestartInstance)
	api.HandleChange("POST /api/v1/instance/suspend", handler.AgentChange("agent.suspend", handler.NameFromAlias), instanceHandler.SuspendInstance)
	api.HandleChange("POST /api/v1/instance/resume", handler.AgentChange("agent.resume", handler.NameFromAlias), instanceHandler.ResumeInstance)
	api.HandleFunc("GET /api/v1/instance/status", instanceHandler.GetInstanceStatus)

	// Multi-instance API
	api.HandleFunc("GET /api/v1/instances", instanceHandler.ListInstances)
	api.HandleChange("POST /api/v1/instances", handler.AgentChange("agent.create", handler.NameFromHandler), instanceHandler.CreateInstance)
	api.HandleFunc("GET /api/v1/instances/{name}", instanceHandler.GetInstanceByName)
	api.HandleChange("PATCH /api/v1/instances/{name}", handler.AgentChange("agent.update", handler.NameFromPath), instanceHandler.UpdateInstanceByName)
	api.HandleChange("DELETE /api/v1/instances/{name}", handler.AgentChange("agent.delete", handler.NameFromPath), instanceHandler.DeleteInstanceByName)
	api.HandleChange("PUT /api/v1/instances/{name}/registry-auth", handler.AgentChange("agent.registry_auth.put", handler.NameFromPath), instanceHandler.PutRegistryAuth)
	api.HandleChange("DELETE /api/v1/instances/{name}/registry-auth", handler.AgentChange("agent.registry_auth.delete", handler.NameFromPath), instanceHandler.DeleteRegistryAuth)
	api.HandleChange("POST /api/v1/instances/{name}/upgrade", handler.AgentChange("agent.upgrade", handler.NameFromPath), instanceHandler.UpgradeInstanceByName)
	api.HandleChange("POST /api/v1/instances/{name}/restart", handler.AgentChange("agent.restart", handler.NameFromPath), instanceHandler.RestartInstanceByName)
	api.HandleChange("POST /api/v1/instances/{name}/suspend", handler.AgentChange("agent.suspend", handler.NameFromPath), instanceHandler.SuspendInstanceByName)
	api.HandleChange("POST /api/v1/instances/{name}/resume", handler.AgentChange("agent.resume", handler.NameFromPath), instanceHandler.ResumeInstanceByName)
	api.HandleFunc("GET /api/v1/instances/{name}/status", instanceHandler.GetInstanceStatusByName)
	api.HandleFunc("GET /api/v1/teams", instanceHandler.ListTeams)
	api.HandleFunc("GET /api/v1/ai-gateway/catalog", instanceHandler.GetAIGatewayCatalog)
	api.HandleChange("POST /api/v1/instances/{name}/copilot/login", handler.AgentChange("agent.copilot_signin.start", handler.NameFromPath), instanceHandler.StartCopilotLogin)
	// A poll writes the audit line of a sign-in that it completes or settles.
	api.HandleFunc("GET /api/v1/instances/{name}/copilot/login", instanceHandler.PollCopilotLogin)
	api.HandleChange("DELETE /api/v1/instances/{name}/copilot/login", handler.AgentChange("agent.copilot_signin.cancel", handler.NameFromPath), instanceHandler.CancelCopilotLogin)
	// The AI Gateway usage from Azure Data Explorer.
	usageHandler := handler.NewUsageHandler(instanceHandler)
	api.HandleFunc("GET /api/v1/usage", usageHandler.GetUsage)
	api.HandleFunc("GET /api/v1/instances/{name}/usage", usageHandler.GetInstanceUsage)
	if toolConnectionsHandler != nil {
		api.HandleFunc("GET /api/v1/connections", toolConnectionsHandler.ListConnections)
		api.HandleChange("POST /api/v1/connections/start", handler.ConnectionChange("connection.start", handler.NameFromHandler), toolConnectionsHandler.StartConnection)
		// Keep this exact route before the parameterized connection routes. The
		// App configuration is not a connection named "github-app".
		api.HandleFunc("GET /api/v1/connections/github-app/config", toolConnectionsHandler.GitHubAppConfig)
		api.HandleFunc("GET /api/v1/connections/{id}", toolConnectionsHandler.GetConnection)
		api.HandleFunc("GET /api/v1/connections/{id}/github/installations", toolConnectionsHandler.ListGitHubInstallations)
		api.HandleFunc("GET /api/v1/connections/{id}/github/repositories", toolConnectionsHandler.ListGitHubRepositories)
		api.HandleChange("POST /api/v1/connections/{id}/github/installation", handler.ConnectionChange("connection.github_installation", handler.NameFromID), toolConnectionsHandler.SelectGitHubInstallation)
		api.HandleFunc("GET /api/v1/connection-authorizations/{id}", toolConnectionsHandler.GetConnectionAuthorization)
		api.HandleFunc("GET /api/v1/connections/{id}/usage", toolConnectionsHandler.GetConnectionUsage)
		api.HandleChange("DELETE /api/v1/connections/{id}", handler.ConnectionChange("connection.delete", handler.NameFromID), toolConnectionsHandler.DeleteConnection)
		api.HandleChange("POST /api/v1/connections/{id}/reconnect", handler.ConnectionChange("connection.reconnect", handler.NameFromID), toolConnectionsHandler.ReconnectConnection)
		api.HandleFunc("GET /api/v1/instances/{name}/connection-bindings", toolConnectionsHandler.ListConnectionBindings)
		api.HandleChange("POST /api/v1/instances/{name}/tool-identities", handler.AgentChange("agent.tool_identity.create", handler.NameFromPath), toolConnectionsHandler.CreateToolIdentity)
		api.HandleChange("POST /api/v1/instances/{name}/connection-bindings", handler.AgentChange("agent.connection_binding.create", handler.NameFromPath), toolConnectionsHandler.CreateConnectionBinding)
		api.HandleChange("PUT /api/v1/instances/{name}/connection-bindings/{id}", handler.AgentChange("agent.connection_binding.update", handler.NameFromPath), toolConnectionsHandler.UpdateConnectionBinding)
		api.HandleChange("DELETE /api/v1/instances/{name}/connection-bindings/{id}", handler.AgentChange("agent.connection_binding.delete", handler.NameFromPath), toolConnectionsHandler.DeleteConnectionBinding)
	}

	// Admin API: gated by RequireAdmin (in addition to the auth middleware
	// applied to the entire /api/ subtree). Mounted on a child mux so
	// requireAdmin only wraps these routes.
	adminMux := api.Subtree("/api/v1/admin/", requireAdmin)
	adminSandboxHandler := &handler.AdminSandboxHandler{Kube: adminTeamHandler.Kube, Config: adminTeamHandler.Config}
	adminMux.HandleFunc("GET /api/v1/admin/sandbox-storage-options", adminSandboxHandler.GetStorageOptions)
	adminMux.HandleFunc("GET /api/v1/admin/sandboxes", adminSandboxHandler.ListSandboxes)
	adminMux.HandleChange("POST /api/v1/admin/sandboxes", handler.SandboxChange("admin.sandbox.create", handler.NameFromHandler), adminSandboxHandler.CreateSandbox)
	adminMux.HandleFunc("GET /api/v1/admin/sandboxes/{name}", adminSandboxHandler.GetSandbox)
	adminMux.HandleChange("PUT /api/v1/admin/sandboxes/{name}", handler.SandboxChange("admin.sandbox.update", handler.NameFromPath), adminSandboxHandler.UpdateSandbox)
	adminMux.HandleChange("DELETE /api/v1/admin/sandboxes/{name}", handler.SandboxChange("admin.sandbox.delete", handler.NameFromPath), adminSandboxHandler.DeleteSandbox)
	adminMux.HandleFunc("GET /api/v1/admin/teams", adminTeamHandler.ListTeams)
	adminMux.HandleChange("POST /api/v1/admin/teams", handler.TeamChange("admin.team.create", handler.NameFromHandler), adminTeamHandler.CreateTeam)
	adminMux.HandleFunc("GET /api/v1/admin/teams/{name}", adminTeamHandler.GetTeam)
	adminMux.HandleChange("PUT /api/v1/admin/teams/{name}", handler.TeamChange("admin.team.update", handler.NameFromPath), adminTeamHandler.UpdateTeam)
	adminMux.HandleChange("DELETE /api/v1/admin/teams/{name}", handler.TeamChange("admin.team.delete", handler.NameFromPath), adminTeamHandler.DeleteTeam)
	adminMux.HandleFunc("GET /api/v1/admin/policies", adminPolicyHandler.ListPolicies)
	adminMux.HandleChange("POST /api/v1/admin/policies", handler.AgentPolicyChange("admin.policy.create", handler.NameFromHandler), adminPolicyHandler.CreatePolicy)
	adminMux.HandleFunc("GET /api/v1/admin/policies/{name}", adminPolicyHandler.GetPolicy)
	adminMux.HandleChange("PUT /api/v1/admin/policies/{name}", handler.AgentPolicyChange("admin.policy.update", handler.NameFromPath), adminPolicyHandler.UpdatePolicy)
	adminMux.HandleChange("DELETE /api/v1/admin/policies/{name}", handler.AgentPolicyChange("admin.policy.delete", handler.NameFromPath), adminPolicyHandler.DeletePolicy)
	// The Skill Marketplace catalog Team skills are chosen from; it shares
	// the Team handler's client and configuration.
	adminSkillMarketplaceHandler := &handler.AdminSkillMarketplaceHandler{Kube: adminTeamHandler.Kube, Config: adminTeamHandler.Config}
	adminMux.HandleFunc("GET /api/v1/admin/skill-marketplace", adminSkillMarketplaceHandler.GetSkillMarketplace)
	adminMux.HandleFunc("GET /api/v1/admin/instances", adminInstanceHandler.ListAllInstances)
	adminMux.HandleFunc("GET /api/v1/admin/instances/{name}", adminInstanceHandler.GetInstance)
	adminMux.HandleFunc("GET /api/v1/admin/instances/{name}/status", adminInstanceHandler.GetInstanceStatus)
	adminMux.HandleChange("PATCH /api/v1/admin/instances/{name}", handler.AgentChange("admin.agent.update", handler.NameFromPath), adminInstanceHandler.UpdateInstance)
	adminMux.HandleChange("DELETE /api/v1/admin/instances/{name}", handler.AgentChange("admin.agent.delete", handler.NameFromPath), adminInstanceHandler.DeleteInstance)
	adminMux.HandleFunc("GET /api/v1/admin/instances/{name}/usage", usageHandler.GetAdminInstanceUsage)
	adminMux.HandleFunc("GET /api/v1/admin/usage", usageHandler.GetAdminUsage)
	return api
}

// spaHandler serves static files when they exist, otherwise falls back to index.html.
func spaHandler(fileServer http.Handler, fsys fs.FS) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		if path == "/" {
			path = "index.html"
		} else {
			path = path[1:] // strip leading slash
		}
		if _, err := fs.Stat(fsys, path); err != nil {
			// File not found: serve index.html for SPA routing.
			r.URL.Path = "/"
		}
		fileServer.ServeHTTP(w, r)
	})
}

// NewInternalMux creates the internal-only HTTP mux served on :8081.
// This port must NOT be reachable from outside the cluster — it is not exposed via
// the Istio VirtualService. Only the Istio EnvoyFilter Lua script calls it directly
// via cluster-internal DNS (portal_auth_cluster), preventing external information leakage.
func NewInternalMux(instanceHandler *handler.InstanceHandler) *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /internal/auth", instanceHandler.InternalAuth)
	if instanceHandler.InstanceAuth != nil {
		mux.HandleFunc("/internal/instance-auth", instanceHandler.InstanceAuth.Check)
		mux.HandleFunc("/internal/instance-auth/", instanceHandler.InstanceAuth.Check)
	}
	return mux
}
