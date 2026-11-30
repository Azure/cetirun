// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"log/slog"
	"net/http"
	"regexp"
	"slices"
	"sync"

	cetirunv1alpha1 "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	"github.com/Azure/CetiRun/app/internal/agenttools"
)

// The Portal writes Agents, Teams, Agent Policies, Sandboxes and Secrets with
// its own service account, so the Kubernetes audit events name only the
// Portal. For each change that a user makes through the Portal, it writes one
// audit line that names the user. The line names the object and the fields
// that the change sets, never their values.
const (
	auditLogType = "cetirun.portal.audit"
	// auditBodyBytes bounds the start of an error response that the
	// middleware keeps, to read its error code.
	auditBodyBytes = 4 << 10
)

// The outcomes of a change. unknown: the Portal cannot tell whether the
// change took effect.
const (
	auditSucceeded = "succeeded"
	auditRejected  = "rejected"
	auditFailed    = "failed"
	auditUnknown   = "unknown"
)

// The kinds of the objects that changes are for.
const (
	auditAgent       = "Agent"
	auditTeam        = "Team"
	auditAgentPolicy = "AgentPolicy"
	auditSandbox     = "Sandbox"
	auditConnection  = "Connection"
)

// auditCopilotSignInCompleted is the action of a GitHub Copilot sign-in that
// completed. The poll that completes it, or that settles its outcome, is a
// GET, which the middleware does not record, so its handler writes the line.
const auditCopilotSignInCompleted = "agent.copilot_signin.complete"

// auditName says where the name of the object that a route changes comes from.
type auditName int

const (
	// nameFromHandler: the handler names the object once it knows it, for
	// example the Agent that a create request makes.
	nameFromHandler auditName = iota
	// nameFromPath: the {name} of the route.
	nameFromPath
	// nameFromID: the {id} of the route.
	nameFromID
	// nameFromAlias: the caller's alias, which names the Agent of the
	// single-Agent routes /api/v1/instance*.
	nameFromAlias
)

// auditRoute is a route that changes something: the action that names the
// change, the kind of the object that it changes, and where its name comes
// from.
type auditRoute struct {
	action string
	kind   string
	name   auditName
}

// auditRoutes are the change routes of internal/server, by their patterns.
// The chat route POST /api/v1/instances/{name}/chat/v1/chat/completions sends
// a message to an Agent; it changes nothing and has no line.
var auditRoutes = map[string]auditRoute{
	"POST /api/v1/instance":                                    {"agent.create", auditAgent, nameFromHandler},
	"POST /api/v1/instances":                                   {"agent.create", auditAgent, nameFromHandler},
	"PATCH /api/v1/instance":                                   {"agent.update", auditAgent, nameFromAlias},
	"PATCH /api/v1/instances/{name}":                           {"agent.update", auditAgent, nameFromPath},
	"DELETE /api/v1/instance":                                  {"agent.delete", auditAgent, nameFromAlias},
	"DELETE /api/v1/instances/{name}":                          {"agent.delete", auditAgent, nameFromPath},
	"POST /api/v1/instance/upgrade":                            {"agent.upgrade", auditAgent, nameFromAlias},
	"POST /api/v1/instances/{name}/upgrade":                    {"agent.upgrade", auditAgent, nameFromPath},
	"POST /api/v1/instance/restart":                            {"agent.restart", auditAgent, nameFromAlias},
	"POST /api/v1/instances/{name}/restart":                    {"agent.restart", auditAgent, nameFromPath},
	"POST /api/v1/instance/suspend":                            {"agent.suspend", auditAgent, nameFromAlias},
	"POST /api/v1/instances/{name}/suspend":                    {"agent.suspend", auditAgent, nameFromPath},
	"POST /api/v1/instance/resume":                             {"agent.resume", auditAgent, nameFromAlias},
	"POST /api/v1/instances/{name}/resume":                     {"agent.resume", auditAgent, nameFromPath},
	"PUT /api/v1/instances/{name}/registry-auth":               {"agent.registry_auth.put", auditAgent, nameFromPath},
	"DELETE /api/v1/instances/{name}/registry-auth":            {"agent.registry_auth.delete", auditAgent, nameFromPath},
	"POST /api/v1/instances/{name}/copilot/login":              {"agent.copilot_signin.start", auditAgent, nameFromPath},
	"DELETE /api/v1/instances/{name}/copilot/login":            {"agent.copilot_signin.cancel", auditAgent, nameFromPath},
	"POST /api/v1/instances/{name}/tool-identities":            {"agent.tool_identity.create", auditAgent, nameFromPath},
	"POST /api/v1/instances/{name}/connection-bindings":        {"agent.connection_binding.create", auditAgent, nameFromPath},
	"PUT /api/v1/instances/{name}/connection-bindings/{id}":    {"agent.connection_binding.update", auditAgent, nameFromPath},
	"DELETE /api/v1/instances/{name}/connection-bindings/{id}": {"agent.connection_binding.delete", auditAgent, nameFromPath},
	"POST /api/v1/connections/start":                           {"connection.start", auditConnection, nameFromHandler},
	"POST /api/v1/connections/{id}/github/installation":        {"connection.github_installation", auditConnection, nameFromID},
	"DELETE /api/v1/connections/{id}":                          {"connection.delete", auditConnection, nameFromID},
	"POST /api/v1/connections/{id}/reconnect":                  {"connection.reconnect", auditConnection, nameFromID},
	"POST /api/v1/admin/sandboxes":                             {"admin.sandbox.create", auditSandbox, nameFromHandler},
	"PUT /api/v1/admin/sandboxes/{name}":                       {"admin.sandbox.update", auditSandbox, nameFromPath},
	"DELETE /api/v1/admin/sandboxes/{name}":                    {"admin.sandbox.delete", auditSandbox, nameFromPath},
	"POST /api/v1/admin/teams":                                 {"admin.team.create", auditTeam, nameFromHandler},
	"PUT /api/v1/admin/teams/{name}":                           {"admin.team.update", auditTeam, nameFromPath},
	"DELETE /api/v1/admin/teams/{name}":                        {"admin.team.delete", auditTeam, nameFromPath},
	"POST /api/v1/admin/policies":                              {"admin.policy.create", auditAgentPolicy, nameFromHandler},
	"PUT /api/v1/admin/policies/{name}":                        {"admin.policy.update", auditAgentPolicy, nameFromPath},
	"DELETE /api/v1/admin/policies/{name}":                     {"admin.policy.delete", auditAgentPolicy, nameFromPath},
	"PATCH /api/v1/admin/instances/{name}":                     {"admin.agent.update", auditAgent, nameFromPath},
	"DELETE /api/v1/admin/instances/{name}":                    {"admin.agent.delete", auditAgent, nameFromPath},
}

// auditRouteMux matches a request against the change routes. The middleware
// uses it for a request that the Portal refused before it reached its route,
// for example an administrator route of a user who is not an administrator.
var auditRouteMux = func() *http.ServeMux {
	mux := http.NewServeMux()
	for pattern := range auditRoutes {
		mux.HandleFunc(pattern, func(http.ResponseWriter, *http.Request) {})
	}
	return mux
}()

// auditUncertainCodes are the error codes of the 503 answers that leave the
// outcome of a coordinated configuration write unknown.
var auditUncertainCodes = map[string]bool{
	"configuration_change_unavailable": true,
	"policy_change_unavailable":        true,
}

// auditCodePattern is the form of an error code that a line may carry.
var auditCodePattern = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,64}$`)

type auditKey struct{}

// auditRecord holds what the handler of a change knows about it. The copies of
// the request that a handler makes with WithContext share it.
type auditRecord struct {
	mu     sync.Mutex
	name   string
	uid    string
	fields []string
}

func auditRecordOf(r *http.Request) *auditRecord {
	record, _ := r.Context().Value(auditKey{}).(*auditRecord)
	return record
}

// auditTarget names the object of the change of the request, where its route
// does not, and gives its UID. An empty value keeps the one known before.
// Outside the audit middleware, it does nothing.
func auditTarget(r *http.Request, name, uid string) {
	if record := auditRecordOf(r); record != nil {
		record.mu.Lock()
		defer record.mu.Unlock()
		if name != "" {
			record.name = name
		}
		if uid != "" {
			record.uid = uid
		}
	}
}

// auditFields records the names of the fields that the change of the request
// sets or changes. Outside the audit middleware, it does nothing.
func auditFields(r *http.Request, fields ...string) {
	if record := auditRecordOf(r); record != nil {
		record.mu.Lock()
		defer record.mu.Unlock()
		record.fields = slices.Clone(fields)
	}
}

// requestFields returns the sorted names of the top-level fields of a JSON
// request body, without the ones in skip.
func requestFields(fields map[string]json.RawMessage, skip ...string) []string {
	names := make([]string, 0, len(fields))
	for name := range fields {
		if !slices.Contains(skip, name) {
			names = append(names, name)
		}
	}
	slices.Sort(names)
	return names
}

// AuditChanges writes one audit line for each request that can change
// something through the Portal: a POST, PUT, PATCH or DELETE of a change
// route, also when the Portal refuses it. It runs inside the authentication
// middleware, so the line names the signed-in user. A request that matches no
// route changes nothing and has no line.
func AuditChanges(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method {
		case http.MethodPost, http.MethodPut, http.MethodPatch, http.MethodDelete:
		default:
			next.ServeHTTP(w, r)
			return
		}
		record := &auditRecord{}
		r = r.WithContext(context.WithValue(r.Context(), auditKey{}, record))
		response := &auditResponse{ResponseWriter: w}
		completed := false
		// Deferred: a handler that panics still gets its line.
		defer func() { record.write(r, response, completed) }()
		next.ServeHTTP(response, r)
		completed = true
	})
}

func (record *auditRecord) write(r *http.Request, response *auditResponse, completed bool) {
	matched, route, ok := auditRouteOf(r)
	if !ok {
		return
	}
	claims, _ := auth.ClaimsFromContext(r.Context())
	target := auditObject{kind: route.kind}
	switch route.name {
	case nameFromPath:
		target.name = matched.PathValue("name")
	case nameFromID:
		target.name = matched.PathValue("id")
	case nameFromAlias:
		target.name = claims.Alias
	}
	record.mu.Lock()
	if record.name != "" {
		target.name = record.name
	}
	target.uid = record.uid
	fields := record.fields
	record.mu.Unlock()

	status := response.status
	if status == 0 && completed {
		// The server answers 200 for a handler that wrote nothing.
		status = http.StatusOK
	}
	code := ""
	if status >= http.StatusBadRequest {
		code = auditErrorCode(response.body)
	}
	outcome := auditOutcome(status, code)
	if !completed {
		// The handler stopped with a panic, possibly after its write.
		outcome = auditUnknown
	}
	writeAuditLine(r.Context(), auditLine{action: route.action, route: matched.Pattern, target: target,
		fields: fields, status: status, outcome: outcome, errorCode: code})
}

// auditRouteOf returns the change route of a request, and the request as that
// route matched it, with its path values. The innermost ServeMux that served
// the request set its pattern.
func auditRouteOf(r *http.Request) (*http.Request, auditRoute, bool) {
	if route, ok := auditRoutes[r.Pattern]; ok {
		return r, route, true
	}
	if r.Pattern == "" {
		// No route matched the request.
		return nil, auditRoute{}, false
	}
	// A middleware refused the request before a change route matched it.
	matched := r.WithContext(r.Context())
	auditRouteMux.ServeHTTP(&auditDiscard{header: http.Header{}}, matched)
	route, ok := auditRoutes[matched.Pattern]
	return matched, route, ok
}

func auditOutcome(status int, code string) string {
	switch {
	case status == http.StatusServiceUnavailable && auditUncertainCodes[code]:
		return auditUnknown
	case status >= http.StatusInternalServerError:
		return auditFailed
	case status >= http.StatusBadRequest:
		return auditRejected
	case status >= http.StatusOK && status < http.StatusMultipleChoices:
		return auditSucceeded
	}
	return auditUnknown
}

// auditErrorCode reads error.code from the start of a JSON error response,
// {"error":{"code":"...","message":"..."}}. It reads no other value, and a
// body in another form has no code.
func auditErrorCode(body []byte) string {
	decoder := json.NewDecoder(bytes.NewReader(body))
	if !auditDelim(decoder, '{') {
		return ""
	}
	for decoder.More() {
		key, err := decoder.Token()
		if err != nil {
			return ""
		}
		if key != "error" {
			if decoder.Decode(new(json.RawMessage)) != nil {
				return ""
			}
			continue
		}
		if !auditDelim(decoder, '{') {
			return ""
		}
		for decoder.More() {
			field, err := decoder.Token()
			if err != nil {
				return ""
			}
			if field != "code" {
				if decoder.Decode(new(json.RawMessage)) != nil {
					return ""
				}
				continue
			}
			var code string
			if decoder.Decode(&code) != nil || !auditCodePattern.MatchString(code) {
				return ""
			}
			return code
		}
		return ""
	}
	return ""
}

func auditDelim(decoder *json.Decoder, delim json.Delim) bool {
	token, err := decoder.Token()
	return err == nil && token == delim
}

// auditResponse records the status of a response and the start of an error
// body. Unwrap keeps http.ResponseController working through it, for example
// for the flushes and deadlines of a chat stream.
type auditResponse struct {
	http.ResponseWriter
	status int
	body   []byte
}

func (w *auditResponse) WriteHeader(status int) {
	// A 1xx answer comes before the final status.
	if w.status == 0 && status >= http.StatusOK {
		w.status = status
	}
	w.ResponseWriter.WriteHeader(status)
}

func (w *auditResponse) Write(data []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	if w.status >= http.StatusBadRequest && len(w.body) < auditBodyBytes {
		w.body = append(w.body, data[:min(len(data), auditBodyBytes-len(w.body))]...)
	}
	return w.ResponseWriter.Write(data)
}

func (w *auditResponse) Unwrap() http.ResponseWriter {
	return w.ResponseWriter
}

// auditDiscard is the response of a request that the middleware only matches
// against the change routes.
type auditDiscard struct{ header http.Header }

func (d *auditDiscard) Header() http.Header          { return d.header }
func (*auditDiscard) Write(data []byte) (int, error) { return len(data), nil }
func (*auditDiscard) WriteHeader(int)                {}

// auditObject is the object that a change is for.
type auditObject struct {
	kind, name, uid string
}

// auditLine is one change made through the Portal.
type auditLine struct {
	action, route string
	target        auditObject
	fields        []string
	status        int
	outcome       string
	errorCode     string
}

// writeAuditLine writes the audit line of a change. The actor is the
// signed-in user: the alias, and the Entra tenant and object IDs when the
// Portal verifies the user's token. It never names the user's email, display
// name, or subject.
func writeAuditLine(ctx context.Context, line auditLine) {
	claims, _ := auth.ClaimsFromContext(ctx)
	namespace := ""
	if line.target.kind == auditAgent && line.target.name != "" {
		// An Agent is cluster-scoped; its workload runs in this namespace.
		namespace = kube.InstanceNamespace(line.target.name)
	}
	fields := []string{}
	for _, field := range slices.Compact(slices.Sorted(slices.Values(line.fields))) {
		if len(fields) < 64 {
			fields = append(fields, agenttools.AuditText(field, 128))
		}
	}
	slog.Info("Portal change",
		"log_type", auditLogType,
		"audit_id", rand.Text(),
		slog.Group("actor",
			"alias", claims.Alias,
			"tenant_id", claims.TenantID,
			"object_id", claims.ObjectID,
			"admin", claims.IsAdmin),
		"action", line.action,
		"route", line.route,
		slog.Group("target",
			"kind", line.target.kind,
			"name", agenttools.AuditText(line.target.name, 253),
			"namespace", agenttools.AuditText(namespace, 253),
			"uid", agenttools.AuditText(line.target.uid, 128)),
		"fields", fields,
		"status", line.status,
		"outcome", line.outcome,
		"error_code", line.errorCode)
}

// auditCopilotSignIn writes the audit line of a GitHub Copilot sign-in that a
// poll completed: with outcome succeeded, or unknown when the poll could not
// read back whether its completion took effect. A poll that settles the
// outcome of a sign-in whose completion did not report it, and finds that it
// completed, writes the line with outcome succeeded when its own versioned
// write publishes that outcome. Only one request can publish it, so the
// settlement has one line.
func auditCopilotSignIn(r *http.Request, instance *cetirunv1alpha1.Agent, outcome string) {
	writeAuditLine(r.Context(), auditLine{
		action: auditCopilotSignInCompleted,
		route:  r.Pattern,
		target: auditObject{kind: auditAgent, name: instance.Name, uid: string(instance.UID)},
		status: http.StatusOK, outcome: outcome,
	})
}
