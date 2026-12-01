// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base32"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"regexp"
	"slices"
	"strings"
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
// change took effect. observed: the change took effect, but another request
// wrote it; this request found the same update in the configuration
// coordination and only confirmed it.
const (
	auditSucceeded = "succeeded"
	auditRejected  = "rejected"
	auditFailed    = "failed"
	auditUnknown   = "unknown"
	auditObserved  = "observed"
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

// auditCreateRetried is the action of a retry of an Agent create with private
// registry credentials that finds the Agent that the first request created.
// The retry saves the credentials, when they are not saved yet, and creates
// nothing.
const auditCreateRetried = "agent.create.retry"

// NameSource says where the name of the object that a change route changes
// comes from.
type NameSource int

const (
	// NameFromHandler: the handler names the object once it knows it, for
	// example the Agent that a create request makes.
	NameFromHandler NameSource = iota
	// NameFromPath: the {name} of the route.
	NameFromPath
	// NameFromID: the {id} of the route.
	NameFromID
	// NameFromAlias: the caller's alias, which names the Agent of the
	// single-Agent routes /api/v1/instance*.
	NameFromAlias
)

// Change is what a route changes, for its audit line: the action that names
// the change, the kind of the object that it changes, and where the name of
// the object comes from. Queries of the audit lines select changes by their
// actions, so an action stays stable.
type Change struct {
	action string
	kind   string
	name   NameSource
}

// AgentChange is a change of an Agent.
func AgentChange(action string, name NameSource) Change {
	return Change{action, auditAgent, name}
}

// TeamChange is a change of a Team.
func TeamChange(action string, name NameSource) Change {
	return Change{action, auditTeam, name}
}

// AgentPolicyChange is a change of an Agent Policy.
func AgentPolicyChange(action string, name NameSource) Change {
	return Change{action, auditAgentPolicy, name}
}

// SandboxChange is a change of a Sandbox.
func SandboxChange(action string, name NameSource) Change {
	return Change{action, auditSandbox, name}
}

// ConnectionChange is a change of a connection of the user.
func ConnectionChange(action string, name NameSource) Change {
	return Change{action, auditConnection, name}
}

// APIMux registers the routes of the Portal API, which AuditChanges serves. A
// route that can change something, one for POST, PUT, PATCH or DELETE or for
// every method, is registered with HandleChange, which names its change, or
// with HandleNoChange when it changes nothing. HandleFunc refuses such a
// route, so that no change route is registered without its audit line.
// Register every route before the mux serves requests.
type APIMux struct {
	mux    *http.ServeMux
	routes *apiRoutes
}

// apiRoutes are the routes of an APIMux and of its subtrees that can change
// something.
type apiRoutes struct {
	// changes are the changes of the change routes, by pattern.
	changes map[string]Change
	// noChanges are the patterns of the routes that change nothing.
	noChanges map[string]bool
	// matcher matches a request against the change routes. The middleware
	// uses it for a request that the Portal refused before it reached its
	// route, for example an administrator route of a user who is not an
	// administrator.
	matcher *http.ServeMux
}

// NewAPIMux returns an APIMux without routes.
func NewAPIMux() *APIMux {
	return &APIMux{mux: http.NewServeMux(), routes: &apiRoutes{
		changes:   map[string]Change{},
		noChanges: map[string]bool{},
		matcher:   http.NewServeMux(),
	}}
}

// HandleFunc registers a route that cannot change anything, such as a GET.
func (m *APIMux) HandleFunc(pattern string, handler http.HandlerFunc) {
	if canChange(pattern) {
		panic(fmt.Sprintf("audit: %q can change something; register it with HandleChange or HandleNoChange", pattern))
	}
	m.mux.HandleFunc(pattern, handler)
}

// HandleChange registers a route that changes something, with the change that
// its audit line names. Its method is POST, PUT, PATCH or DELETE.
func (m *APIMux) HandleChange(pattern string, change Change, handler http.HandlerFunc) {
	if !auditedMethod(patternMethod(pattern)) || change.action == "" {
		panic(fmt.Sprintf("audit: the change route %q needs a POST, PUT, PATCH or DELETE method and an action", pattern))
	}
	m.mux.HandleFunc(pattern, handler)
	m.routes.matcher.HandleFunc(pattern, func(http.ResponseWriter, *http.Request) {})
	m.routes.changes[pattern] = change
}

// HandleNoChange registers a route whose method could change something, but
// that changes nothing, such as the route that sends a chat message to an
// Agent. It has no audit line.
func (m *APIMux) HandleNoChange(pattern string, handler http.HandlerFunc) {
	if !canChange(pattern) {
		panic(fmt.Sprintf("audit: %q cannot change anything; register it with HandleFunc", pattern))
	}
	m.mux.HandleFunc(pattern, handler)
	m.routes.noChanges[pattern] = true
}

// Subtree registers the routes under pattern, a path that ends in a slash, on
// a mux of their own behind wrap, for example a check that only
// administrators pass. Its change routes have their audit lines too, also
// for a request that wrap refuses before the request reaches its route.
func (m *APIMux) Subtree(pattern string, wrap func(http.Handler) http.Handler) *APIMux {
	subtree := &APIMux{mux: http.NewServeMux(), routes: m.routes}
	m.mux.Handle(pattern, wrap(subtree.mux))
	return subtree
}

// Actions returns the audit action of each route of the mux and its subtrees
// that can change something, by pattern. A route that HandleNoChange
// registered has no action.
func (m *APIMux) Actions() map[string]string {
	actions := map[string]string{}
	for pattern, change := range m.routes.changes {
		actions[pattern] = change.action
	}
	for pattern := range m.routes.noChanges {
		actions[pattern] = ""
	}
	return actions
}

// auditedMethod reports whether a request with the method can change
// something: a POST, PUT, PATCH or DELETE.
func auditedMethod(method string) bool {
	switch method {
	case http.MethodPost, http.MethodPut, http.MethodPatch, http.MethodDelete:
		return true
	}
	return false
}

// patternMethod returns the method of a ServeMux pattern, empty for a pattern
// of every method.
func patternMethod(pattern string) string {
	if i := strings.IndexAny(pattern, " \t"); i >= 0 {
		return pattern[:i]
	}
	return ""
}

// canChange reports whether a route can change something: one for POST, PUT,
// PATCH or DELETE, or for every method.
func canChange(pattern string) bool {
	method := patternMethod(pattern)
	return method == "" || auditedMethod(method)
}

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
	// action replaces the action of the route, for a request that made
	// another change.
	action string
	// applied: the change took effect before a later step of the request
	// failed.
	applied bool
	// appliedFields are the fields whose writes took effect before the
	// request failed, when only part of its change did.
	appliedFields []string
	// observed: another request wrote the change, and this one only
	// confirmed it.
	observed bool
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

// auditApplied records that the change of the request took effect, although
// a later step of the request can still fail, as when an Agent create cannot
// save the registry credentials of the Agent that it created. The line then
// has the outcome succeeded, with the status and the error code of the
// response. Outside the audit middleware, it does nothing.
func auditApplied(r *http.Request) {
	if record := auditRecordOf(r); record != nil {
		record.mu.Lock()
		defer record.mu.Unlock()
		record.applied = true
	}
}

// auditAction records that the request made another change than the one of
// its route: its line has this action. Outside the audit middleware, it does
// nothing.
func auditAction(r *http.Request, action string) {
	if record := auditRecordOf(r); record != nil {
		record.mu.Lock()
		defer record.mu.Unlock()
		record.action = action
	}
}

// auditSpecChanges records what an update of a Team, a Sandbox or an Agent
// Policy changes: its spec fields, and whether another request wrote them, as
// auditObservedChange does. Outside the audit middleware, it does nothing.
func auditSpecChanges(r *http.Request, changes kube.SpecChanges) {
	auditFields(r, changes.Fields...)
	auditObservedChange(r, changes.Observed)
}

// auditObservedChange records an update or a deletion of a Team, a Sandbox
// or an Agent Policy that the configuration coordination found submitted by
// another request with the same change: this request only confirmed its
// outcome. Its line has the outcome observed, so that the change counts for
// the request that made it. When observed is false, or outside the audit
// middleware, it does nothing.
func auditObservedChange(r *http.Request, observed bool) {
	if record := auditRecordOf(r); record != nil && observed {
		record.mu.Lock()
		defer record.mu.Unlock()
		record.observed = true
	}
}

// auditWrites records what err says took effect before the request failed,
// as kube.AppliedError reports it: the fields whose writes took effect, or
// else the change of the request. The line keeps the status and the error
// code of the answer. An error that says nothing took effect records nothing.
func auditWrites(r *http.Request, err error) {
	fields, ok := kube.Applied(err)
	if !ok {
		return
	}
	if len(fields) == 0 {
		auditApplied(r)
		return
	}
	auditAppliedParts(r, fields...)
}

// The parts of a change, besides the fields of a request, that applied_fields
// names when their writes took effect before the request failed.
const (
	// auditPartSignIn: a start ended the GitHub Copilot sign-in that it
	// replaces, or saved its own, which a poll can then complete; or a cancel
	// cleared or ended the sign-in.
	auditPartSignIn = "signIn"
	// auditPartRegistryOperation: a PUT of registry credentials recorded its
	// operation on the Agent, which the earlier credentials no longer match.
	auditPartRegistryOperation = "registryOperation"
)

// auditAppliedParts records parts of the change of the request whose writes
// took effect before it failed: fields of the request, or the parts above.
// The line names them in applied_fields and keeps the outcome of the answer.
// Outside the audit middleware, it does nothing.
func auditAppliedParts(r *http.Request, parts ...string) {
	if record := auditRecordOf(r); record != nil {
		record.mu.Lock()
		defer record.mu.Unlock()
		record.appliedFields = append(record.appliedFields, parts...)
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

// AuditChanges serves the routes of api and writes one audit line for each
// request that can change something through the Portal: a POST, PUT, PATCH
// or DELETE of a change route, also when the Portal refuses it. It runs
// inside the authentication middleware, so the line names the signed-in
// user. A request that matches no change route changes nothing and has no
// line.
func AuditChanges(api *APIMux) http.Handler {
	next, routes := api.mux, api.routes
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !auditedMethod(r.Method) {
			next.ServeHTTP(w, r)
			return
		}
		record := &auditRecord{}
		r = r.WithContext(context.WithValue(r.Context(), auditKey{}, record))
		response := &auditResponse{ResponseWriter: w}
		completed := false
		// Deferred: a handler that panics still gets its line.
		defer func() { record.write(r, response, completed, routes) }()
		next.ServeHTTP(response, r)
		completed = true
	})
}

func (record *auditRecord) write(r *http.Request, response *auditResponse, completed bool, routes *apiRoutes) {
	matched, change, ok := routes.match(r)
	if !ok {
		return
	}
	claims, _ := auth.ClaimsFromContext(r.Context())
	target := auditObject{kind: change.kind}
	switch change.name {
	case NameFromPath:
		target.name = matched.PathValue("name")
	case NameFromID:
		target.name = matched.PathValue("id")
	case NameFromAlias:
		target.name = claims.Alias
	}
	record.mu.Lock()
	if record.name != "" {
		target.name = record.name
	}
	target.uid = record.uid
	fields := record.fields
	action := change.action
	if record.action != "" {
		action = record.action
	}
	applied := record.applied
	appliedFields := record.appliedFields
	observed := record.observed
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
	if applied {
		outcome = auditSucceeded
	}
	// Also when a later step failed: the change is in effect, but this
	// request did not write it.
	if observed {
		outcome = auditObserved
	}
	writeAuditLine(r.Context(), auditLine{action: action, route: matched.Pattern, target: target,
		fields: fields, appliedFields: appliedFields, status: status, outcome: outcome, errorCode: code})
}

// match returns the change route of a request, and the request as that route
// matched it, with its path values. The innermost ServeMux that served the
// request set its pattern.
func (routes *apiRoutes) match(r *http.Request) (*http.Request, Change, bool) {
	if change, ok := routes.changes[r.Pattern]; ok {
		return r, change, true
	}
	if r.Pattern == "" {
		// No route matched the request.
		return nil, Change{}, false
	}
	// A middleware refused the request before a change route matched it.
	matched := r.WithContext(r.Context())
	routes.matcher.ServeHTTP(&auditDiscard{header: http.Header{}}, matched)
	change, ok := routes.changes[matched.Pattern]
	return matched, change, ok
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
	// id is the audit ID of the line; empty for a random one.
	id            string
	action, route string
	target        auditObject
	fields        []string
	// appliedFields are the fields whose writes took effect before the
	// request failed, when only part of its change did.
	appliedFields []string
	status        int
	outcome       string
	errorCode     string
}

// auditNames returns names sorted, once each, cut to the length and the
// number that a line keeps.
func auditNames(names []string) []string {
	kept := []string{}
	for _, name := range slices.Compact(slices.Sorted(slices.Values(names))) {
		if len(kept) < 64 {
			kept = append(kept, agenttools.AuditText(name, 128))
		}
	}
	return kept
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
	id := line.id
	if id == "" {
		id = rand.Text()
	}
	slog.Info("Portal change",
		"log_type", auditLogType,
		"audit_id", id,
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
		"fields", auditNames(line.fields),
		"applied_fields", auditNames(line.appliedFields),
		"status", line.status,
		"outcome", line.outcome,
		"error_code", line.errorCode)
}

// auditCopilotSignIn writes the audit line of a GitHub Copilot sign-in that
// completed: with outcome succeeded, or unknown when the poll that completed
// it could not read back whether its completion took effect. A request that
// settles a sign-in and finds it completed writes the line with outcome
// succeeded, also when it cannot publish that outcome: a poll, a cancel, or a
// start that replaces a sign-in whose outcome no request settled. More than
// one request can therefore find the same completion. Their lines have the
// same audit ID, from the Agent, the sign-in's generation and the outcome, and
// PortalChanges() keeps a line of an ID once.
func auditCopilotSignIn(r *http.Request, instance *cetirunv1alpha1.Agent, generation, outcome string) {
	id := ""
	if generation != "" {
		id = copilotCompletionAuditID(string(instance.UID), generation, outcome)
	}
	writeAuditLine(r.Context(), auditLine{
		id:     id,
		action: auditCopilotSignInCompleted,
		route:  r.Pattern,
		target: auditObject{kind: auditAgent, name: instance.Name, uid: string(instance.UID)},
		status: http.StatusOK, outcome: outcome,
	})
}

// copilotCompletionAuditID is the audit ID of the line of a GitHub Copilot
// sign-in's completion: 26 characters of base32, as a random ID has.
func copilotCompletionAuditID(uid, generation, outcome string) string {
	sum := sha256.Sum256([]byte(strings.Join([]string{auditCopilotSignInCompleted, uid, generation, outcome}, "\x00")))
	return base32.StdEncoding.WithPadding(base32.NoPadding).EncodeToString(sum[:16])
}
