// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	cetirunv1alpha1 "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// auditEntry is one audit line, as Azure Data Explorer receives it.
type auditEntry struct {
	Msg     string `json:"msg"`
	LogType string `json:"log_type"`
	AuditID string `json:"audit_id"`
	Actor   struct {
		Alias    string `json:"alias"`
		TenantID string `json:"tenant_id"`
		ObjectID string `json:"object_id"`
		Admin    bool   `json:"admin"`
	} `json:"actor"`
	Action string `json:"action"`
	Route  string `json:"route"`
	Target struct {
		Kind      string `json:"kind"`
		Name      string `json:"name"`
		Namespace string `json:"namespace"`
		UID       string `json:"uid"`
	} `json:"target"`
	Fields        []string `json:"fields"`
	AppliedFields []string `json:"applied_fields"`
	Status        int      `json:"status"`
	Outcome       string   `json:"outcome"`
	ErrorCode     string   `json:"error_code"`
	// raw is the line as written.
	raw string
}

// captureLogs sends the Portal's log lines to a buffer for the test.
func captureLogs(t *testing.T) *bytes.Buffer {
	t.Helper()
	var logs bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return &logs
}

// auditEntries returns the audit lines among the captured log lines.
func auditEntries(t *testing.T, logs *bytes.Buffer) []auditEntry {
	t.Helper()
	var entries []auditEntry
	for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
		if line == "" {
			continue
		}
		var entry auditEntry
		if err := json.Unmarshal([]byte(line), &entry); err != nil {
			t.Fatalf("decode log line %q: %v", line, err)
		}
		if entry.LogType == auditLogType {
			entry.raw = line
			entries = append(entries, entry)
		}
	}
	return entries
}

// oneAuditEntry returns the only audit line.
func oneAuditEntry(t *testing.T, logs *bytes.Buffer) auditEntry {
	t.Helper()
	entries := auditEntries(t, logs)
	if len(entries) != 1 {
		t.Fatalf("want one audit line, got %d: %s", len(entries), logs.String())
	}
	return entries[0]
}

// audited serves requests the way internal/server does: the authentication
// middleware, here a stand-in that attaches claims, then AuditChanges, then
// the routes that register adds to an APIMux.
func audited(claims auth.Claims, register func(api *APIMux)) http.Handler {
	api := NewAPIMux()
	register(api)
	changes := AuditChanges(api)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		changes.ServeHTTP(w, r.WithContext(auth.NewContext(r.Context(), claims)))
	})
}

func serveAudited(handler http.Handler, method, path, body string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	return w
}

func ownerClaims() auth.Claims {
	return auth.Claims{Alias: "alice", DisplayName: "Alice Example", Email: "alice@example.com", Subject: "alice-subject",
		LoginHint: "alice-hint", TenantID: managementTenant, ObjectID: managementOwner}
}

func TestAuditOwnerAgentUpdateRecordsTheNamesOfItsFields(t *testing.T) {
	logs := captureLogs(t)
	h := customManagementHandler(customManagementInstance())
	server := audited(ownerClaims(), func(api *APIMux) {
		api.HandleChange("PATCH /api/v1/instances/{name}", AgentChange("agent.update", NameFromPath), h.UpdateInstanceByName)
	})
	w := serveAudited(server, http.MethodPatch, "/api/v1/instances/alice",
		`{"uid":"agent-alice","resourceVersion":"1","displayName":"Synthetic display","model":"synthetic-model"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("update: %d %s", w.Code, w.Body.String())
	}
	entry := oneAuditEntry(t, logs)
	if entry.Msg != "Portal change" || entry.Action != "agent.update" || entry.Route != "PATCH /api/v1/instances/{name}" ||
		entry.Actor.Alias != "alice" || entry.Actor.TenantID != managementTenant || entry.Actor.ObjectID != managementOwner || entry.Actor.Admin ||
		entry.Target.Kind != "Agent" || entry.Target.Name != "alice" || entry.Target.Namespace != "cetirun-alice" || entry.Target.UID != "agent-alice" ||
		!reflect.DeepEqual(entry.Fields, []string{"displayName", "model"}) || entry.AppliedFields == nil || len(entry.AppliedFields) != 0 ||
		entry.Status != http.StatusOK || entry.Outcome != "succeeded" || entry.ErrorCode != "" || len(entry.AuditID) < 16 {
		t.Fatalf("unexpected audit line: %s", entry.raw)
	}
	// The line has exactly these keys: never the values of the fields, nor
	// the user's email, display name, sign-in hint, or subject.
	var keys map[string]json.RawMessage
	if err := json.Unmarshal([]byte(entry.raw), &keys); err != nil {
		t.Fatal(err)
	}
	if names, want := slices.Sorted(maps.Keys(keys)), []string{"action", "actor", "applied_fields", "audit_id", "error_code", "fields", "level", "log_type", "msg", "outcome", "route", "status", "target", "time"}; !reflect.DeepEqual(names, want) {
		t.Fatalf("audit line keys = %v, want %v", names, want)
	}
	for _, value := range []string{"Synthetic display", "synthetic-model", "alice@example.com", "Alice Example", "alice-subject", "alice-hint"} {
		if strings.Contains(entry.raw, value) {
			t.Fatalf("the audit line names %q: %s", value, entry.raw)
		}
	}
}

func TestAuditAdminPolicyUpdateRecordsOnlyTheChangedSpecFields(t *testing.T) {
	logs := captureLogs(t)
	policy := &cetirunv1alpha1.AgentPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "standard", UID: "policy-uid"},
		Spec:       toAgentPolicySpec(validPolicyRequest()),
	}
	h := newAdminPolicyHandler(policy)
	current, err := h.Kube.GetAgentPolicy(context.Background(), policy.Name)
	if err != nil {
		t.Fatal(err)
	}
	server := audited(auth.Claims{Alias: "administrator", TenantID: managementTenant, ObjectID: "33333333-3333-3333-3333-333333333333", IsAdmin: true},
		func(api *APIMux) {
			api.HandleChange("PUT /api/v1/admin/policies/{name}", AgentPolicyChange("admin.policy.update", NameFromPath), h.UpdatePolicy)
		})
	// The PUT body carries every field; only the agent types change.
	req := validPolicyRequest()
	req.Name, req.UID, req.ResourceVersion = "", string(current.UID), current.ResourceVersion
	req.Harnesses.Allowed = []cetirunv1alpha1.AgentType{cetirunv1alpha1.AgentTypeHermes}
	body, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	if w := serveAudited(server, http.MethodPut, "/api/v1/admin/policies/standard", string(body)); w.Code != http.StatusOK {
		t.Fatalf("update: %d %s", w.Code, w.Body.String())
	}
	entry := oneAuditEntry(t, logs)
	if entry.Action != "admin.policy.update" || entry.Route != "PUT /api/v1/admin/policies/{name}" || !entry.Actor.Admin ||
		entry.Target.Kind != "AgentPolicy" || entry.Target.Name != "standard" || entry.Target.Namespace != "" || entry.Target.UID != "policy-uid" ||
		!reflect.DeepEqual(entry.Fields, []string{"harnesses"}) || entry.Outcome != "succeeded" {
		t.Fatalf("unexpected audit line: %s", entry.raw)
	}

	// Saved again without a change: a line, without fields.
	logs.Reset()
	current, err = h.Kube.GetAgentPolicy(context.Background(), policy.Name)
	if err != nil {
		t.Fatal(err)
	}
	req.UID, req.ResourceVersion = string(current.UID), current.ResourceVersion
	body, _ = json.Marshal(req)
	if w := serveAudited(server, http.MethodPut, "/api/v1/admin/policies/standard", string(body)); w.Code != http.StatusOK {
		t.Fatalf("unchanged update: %d %s", w.Code, w.Body.String())
	}
	if entry := oneAuditEntry(t, logs); entry.Fields == nil || len(entry.Fields) != 0 || entry.Outcome != "succeeded" {
		t.Fatalf("unexpected audit line of an unchanged save: %s", entry.raw)
	}
}

func TestAuditRefusedChangeRecordsTheErrorCodeAndNotTheMessage(t *testing.T) {
	logs := captureLogs(t)
	h := customManagementHandler(customManagementInstance())
	server := audited(ownerClaims(), func(api *APIMux) {
		api.HandleChange("PATCH /api/v1/instances/{name}", AgentChange("agent.update", NameFromPath), h.UpdateInstanceByName)
	})
	w := serveAudited(server, http.MethodPatch, "/api/v1/instances/alice", `{"uid":"old-uid","resourceVersion":"1","displayName":"Synthetic display"}`)
	if w.Code != http.StatusConflict {
		t.Fatalf("stale update: %d %s", w.Code, w.Body.String())
	}
	entry := oneAuditEntry(t, logs)
	if entry.Status != http.StatusConflict || entry.Outcome != "rejected" || entry.ErrorCode != "instance_changed" ||
		entry.Target.UID != "old-uid" || !reflect.DeepEqual(entry.Fields, []string{"displayName"}) {
		t.Fatalf("unexpected audit line: %s", entry.raw)
	}
	if strings.Contains(entry.raw, kube.ErrInstanceChanged.Error()) || strings.Contains(entry.raw, "reload") {
		t.Fatalf("the audit line holds the error message: %s", entry.raw)
	}
}

func TestAuditOutcomesFollowTheStatusAndTheUncertainWrites(t *testing.T) {
	for _, tc := range []struct {
		name    string
		serve   http.HandlerFunc
		status  int
		outcome string
		code    string
	}{
		{"accepted", func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusNoContent) },
			http.StatusNoContent, "succeeded", ""},
		{"nothing written", func(http.ResponseWriter, *http.Request) {}, http.StatusOK, "succeeded", ""},
		{"plain text refusal", func(w http.ResponseWriter, r *http.Request) { http.Error(w, "forbidden", http.StatusForbidden) },
			http.StatusForbidden, "rejected", ""},
		{"failed", func(w http.ResponseWriter, r *http.Request) {
			writeError(w, http.StatusInternalServerError, "internal_error", "Failed to delete agent policy")
		}, http.StatusInternalServerError, "failed", "internal_error"},
		{"uncertain policy write", func(w http.ResponseWriter, r *http.Request) {
			writeError(w, http.StatusServiceUnavailable, "policy_change_unavailable", "the delete outcome is uncertain")
		}, http.StatusServiceUnavailable, "unknown", "policy_change_unavailable"},
		{"uncertain configuration write", func(w http.ResponseWriter, r *http.Request) {
			writeError(w, http.StatusServiceUnavailable, "configuration_change_unavailable", "the write outcome is uncertain")
		}, http.StatusServiceUnavailable, "unknown", "configuration_change_unavailable"},
		{"other unavailable dependency", func(w http.ResponseWriter, r *http.Request) {
			writeError(w, http.StatusServiceUnavailable, "dependency_unavailable", "Agent Tools service is unavailable")
		}, http.StatusServiceUnavailable, "failed", "dependency_unavailable"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := captureLogs(t)
			server := audited(auth.Claims{Alias: "administrator", IsAdmin: true}, func(api *APIMux) {
				api.HandleChange("DELETE /api/v1/admin/policies/{name}", AgentPolicyChange("admin.policy.delete", NameFromPath), tc.serve)
			})
			serveAudited(server, http.MethodDelete, "/api/v1/admin/policies/standard", `{}`)
			entry := oneAuditEntry(t, logs)
			if entry.Status != tc.status || entry.Outcome != tc.outcome || entry.ErrorCode != tc.code ||
				entry.Action != "admin.policy.delete" || entry.Target.Name != "standard" {
				t.Fatalf("unexpected audit line: %s", entry.raw)
			}
			if strings.Contains(entry.raw, "uncertain") || strings.Contains(entry.raw, "Failed") {
				t.Fatalf("the audit line holds the error message: %s", entry.raw)
			}
		})
	}
}

func TestAuditCreateRecordsTheNewAgent(t *testing.T) {
	logs := captureLogs(t)
	h := customManagementHandler()
	server := audited(ownerClaims(), func(api *APIMux) {
		api.HandleChange("POST /api/v1/instances", AgentChange("agent.create", NameFromHandler), h.CreateInstance)
	})
	w := serveAudited(server, http.MethodPost, "/api/v1/instances",
		`{"instanceName":"research","agent":{"type":"custom","image":"`+managementImage+`","username":"assistant"},"displayName":"Research Assistant","team":"aks"}`)
	if w.Code != http.StatusCreated {
		t.Fatalf("create: %d %s", w.Code, w.Body.String())
	}
	entry := oneAuditEntry(t, logs)
	if entry.Action != "agent.create" || entry.Route != "POST /api/v1/instances" ||
		entry.Target.Kind != "Agent" || entry.Target.Name != "alice-research" || entry.Target.Namespace != "cetirun-alice-research" ||
		entry.Target.UID != "test-alice-research" || !reflect.DeepEqual(entry.Fields, []string{"agent", "displayName", "instanceName", "team"}) ||
		entry.Status != http.StatusCreated || entry.Outcome != "succeeded" {
		t.Fatalf("unexpected audit line: %s", entry.raw)
	}
	if strings.Contains(entry.raw, "Research Assistant") || strings.Contains(entry.raw, managementImage) {
		t.Fatalf("the audit line holds a value: %s", entry.raw)
	}

	// A refused create names no Agent that it did not validate.
	logs.Reset()
	w = serveAudited(server, http.MethodPost, "/api/v1/instances", `{"instanceName":"Not A Name","agent":{"type":"custom","image":"`+managementImage+`"}}`)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("invalid create: %d %s", w.Code, w.Body.String())
	}
	if entry := oneAuditEntry(t, logs); entry.Target.Name != "" || entry.ErrorCode != "invalid_name" || entry.Outcome != "rejected" {
		t.Fatalf("unexpected audit line of a refused create: %s", entry.raw)
	}
}

func TestAuditLegacyRoutesNameTheCallersAgent(t *testing.T) {
	logs := captureLogs(t)
	h := customManagementHandler(customManagementInstance())
	server := audited(ownerClaims(), func(api *APIMux) {
		api.HandleChange("PATCH /api/v1/instance", AgentChange("agent.update", NameFromAlias), h.UpdateInstance)
		api.HandleChange("POST /api/v1/instance/restart", AgentChange("agent.restart", NameFromAlias), h.RestartInstance)
	})
	if w := serveAudited(server, http.MethodPatch, "/api/v1/instance", `{"uid":"agent-alice","resourceVersion":"1","displayName":"Renamed"}`); w.Code != http.StatusOK {
		t.Fatalf("legacy update: %d %s", w.Code, w.Body.String())
	}
	serveAudited(server, http.MethodPost, "/api/v1/instance/restart", `{"uid":"agent-alice"}`)
	entries := auditEntries(t, logs)
	if len(entries) != 2 {
		t.Fatalf("want two audit lines: %s", logs.String())
	}
	for i, action := range []string{"agent.update", "agent.restart"} {
		if entry := entries[i]; entry.Action != action || entry.Target.Name != "alice" || entry.Target.Namespace != "cetirun-alice" || entry.Target.UID != "agent-alice" {
			t.Fatalf("unexpected audit line: %s", entry.raw)
		}
	}
	if entries[1].Status != http.StatusPreconditionRequired || entries[1].ErrorCode != "version_required" {
		t.Fatalf("unexpected audit line of a restart without a version: %s", entries[1].raw)
	}
}

func TestAuditSkipsReadsChatAndUnknownRoutes(t *testing.T) {
	logs := captureLogs(t)
	h := customManagementHandler(customManagementInstance())
	chat := func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]string{"id": "chat"})
	}
	server := audited(ownerClaims(), func(api *APIMux) {
		api.HandleFunc("GET /api/v1/instances/{name}", h.GetInstanceByName)
		api.HandleNoChange("POST /api/v1/instances/{name}/chat/v1/chat/completions", chat)
	})
	for _, request := range []struct{ method, path string }{
		{http.MethodGet, "/api/v1/instances/alice"},
		{http.MethodPost, "/api/v1/instances/alice/chat/v1/chat/completions"},
		{http.MethodPost, "/api/v1/instances/alice/unknown"},
		{http.MethodDelete, "/api/v1/instances/alice/chat/v1/chat/completions"},
	} {
		serveAudited(server, request.method, request.path, `{}`)
	}
	if entries := auditEntries(t, logs); len(entries) != 0 {
		t.Fatalf("reads, chat and unknown routes must not be audited: %s", logs.String())
	}
}

func TestAuditResponseKeepsFlushesAndDeadlinesOfAStream(t *testing.T) {
	logs := captureLogs(t)
	release := make(chan struct{})
	controllerErrors := make(chan error, 2)
	stream := func(w http.ResponseWriter, r *http.Request) {
		controller := http.NewResponseController(w)
		controllerErrors <- controller.SetWriteDeadline(time.Now().Add(time.Minute))
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: first\n\n")
		controllerErrors <- controller.Flush()
		<-release
		_, _ = io.WriteString(w, "data: second\n\n")
	}
	server := httptest.NewServer(audited(ownerClaims(), func(api *APIMux) {
		api.HandleNoChange("POST /api/v1/instances/{name}/chat/v1/chat/completions", stream)
	}))
	defer server.Close()
	// The handler holds the rest of the stream until the first chunk arrived:
	// only a flush through the middleware delivers it.
	first := make(chan string, 1)
	go func() {
		response, err := server.Client().Post(server.URL+"/api/v1/instances/alice/chat/v1/chat/completions", "application/json", strings.NewReader(`{}`))
		if err != nil {
			first <- err.Error()
			return
		}
		defer response.Body.Close()
		line, _ := bufio.NewReader(response.Body).ReadString('\n')
		first <- line
	}()
	line := ""
	select {
	case line = <-first:
	case <-time.After(10 * time.Second):
	}
	close(release)
	if line != "data: first\n" {
		t.Fatalf("the first chunk was not flushed through the audit middleware: %q", line)
	}
	for range 2 {
		if err := <-controllerErrors; err != nil {
			t.Fatalf("response controller through the audit middleware: %v", err)
		}
	}
	if entries := auditEntries(t, logs); len(entries) != 0 {
		t.Fatalf("a chat request is not a change: %s", logs.String())
	}
}

func TestAuditCopilotSignInCompletionWritesItsOwnLine(t *testing.T) {
	f := newLoginFixture(t)
	if w, _ := f.call(http.MethodPost, "alice"); w.Code != http.StatusOK {
		t.Fatalf("start: %d %s", w.Code, w.Body.String())
	}
	logs := captureLogs(t)
	f.gh.answers = []map[string]any{{"access_token": "gho_alice"}}
	f.clock = f.clock.Add(6 * time.Second)
	// The poll as the Portal routes it: a GET, which the middleware skips.
	api := NewAPIMux()
	api.HandleFunc("GET /api/v1/instances/{name}/copilot/login", f.h.PollCopilotLogin)
	poll := func() CopilotLoginResponse {
		r := withClaims(httptest.NewRequest(http.MethodGet, "/api/v1/instances/alice-gw/copilot/login", nil), "alice", "Alice Example", "alice@example.com")
		w := httptest.NewRecorder()
		AuditChanges(api).ServeHTTP(w, r)
		var resp CopilotLoginResponse
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("decode %s: %v", w.Body.String(), err)
		}
		return resp
	}
	if resp := poll(); resp.State != copilotLoginSucceeded {
		t.Fatalf("poll: %+v", resp)
	}
	entry := oneAuditEntry(t, logs)
	if entry.Action != "agent.copilot_signin.complete" || entry.Route != "GET /api/v1/instances/{name}/copilot/login" ||
		entry.Actor.Alias != "alice" || entry.Target.Kind != "Agent" || entry.Target.Name != "alice-gw" ||
		entry.Target.Namespace != "cetirun-alice-gw" || entry.Target.UID != "uid-1" || entry.Fields == nil || len(entry.Fields) != 0 ||
		entry.Status != http.StatusOK || entry.Outcome != "succeeded" || entry.ErrorCode != "" {
		t.Fatalf("unexpected audit line: %s", entry.raw)
	}
	if strings.Contains(entry.raw, "gho_alice") || strings.Contains(entry.raw, "WXYZ-9876") {
		t.Fatalf("the audit line holds a credential or a code: %s", entry.raw)
	}
	// The ID of the line names the completion, so that the lines of requests
	// that find the same completion count once.
	generation := f.secret(cetirunv1alpha1.CopilotTokenSecretName).Annotations[cetirunv1alpha1.AnnotationCopilotSignInGeneration]
	if want := copilotCompletionAuditID("uid-1", generation, auditSucceeded); generation == "" || entry.AuditID != want || len(want) != 26 ||
		want == copilotCompletionAuditID("uid-1", generation, auditUnknown) || want == copilotCompletionAuditID("uid-2", generation, auditSucceeded) {
		t.Fatalf("audit ID %q of the completion %q", entry.AuditID, generation)
	}
	// Reading the outcome again changes nothing.
	logs.Reset()
	if resp := poll(); resp.State != copilotLoginSucceeded {
		t.Fatalf("second poll: %+v", resp)
	}
	if entries := auditEntries(t, logs); len(entries) != 0 {
		t.Fatalf("a poll that changes nothing has no line: %s", logs.String())
	}
}

func TestAuditHandlerThatPanicsStillGetsItsLine(t *testing.T) {
	logs := captureLogs(t)
	server := audited(ownerClaims(), func(api *APIMux) {
		api.HandleChange("POST /api/v1/instances/{name}/restart", AgentChange("agent.restart", NameFromPath),
			func(http.ResponseWriter, *http.Request) { panic("synthetic handler failure") })
	})
	func() {
		defer func() {
			if recover() == nil {
				t.Fatal("the panic must continue past the audit middleware")
			}
		}()
		serveAudited(server, http.MethodPost, "/api/v1/instances/alice/restart", `{}`)
	}()
	if entry := oneAuditEntry(t, logs); entry.Action != "agent.restart" || entry.Status != 0 || entry.Outcome != "unknown" {
		t.Fatalf("unexpected audit line of a handler that panicked: %s", entry.raw)
	}
}

// A route that can change something, by its method, is registered with the
// change that its audit line names, or as changing nothing. The APIMux
// refuses it otherwise, so a change route cannot be registered without its
// line.
func TestAPIMuxRefusesAChangeRouteWithoutItsLine(t *testing.T) {
	serve := func(http.ResponseWriter, *http.Request) {}
	change := AgentChange("agent.example", NameFromPath)
	accepted := func(register func(api *APIMux)) (ok bool) {
		defer func() { ok = recover() == nil }()
		register(NewAPIMux())
		return true
	}
	for _, tc := range []struct {
		pattern string
		// Whether HandleFunc, HandleChange and HandleNoChange accept it.
		plain, change, noChange bool
	}{
		{"GET /api/v1/example", true, false, false},
		{"HEAD /api/v1/example", true, false, false},
		{"OPTIONS /api/v1/example", true, false, false},
		{"POST /api/v1/example", false, true, true},
		{"PUT /api/v1/example", false, true, true},
		{"PATCH /api/v1/example", false, true, true},
		{"DELETE /api/v1/example", false, true, true},
		{"POST\t/api/v1/example", false, true, true},
		// A route for every method.
		{"/api/v1/example", false, false, true},
	} {
		if got := accepted(func(api *APIMux) { api.HandleFunc(tc.pattern, serve) }); got != tc.plain {
			t.Errorf("HandleFunc(%q) accepted %v, want %v", tc.pattern, got, tc.plain)
		}
		if got := accepted(func(api *APIMux) { api.HandleChange(tc.pattern, change, serve) }); got != tc.change {
			t.Errorf("HandleChange(%q) accepted %v, want %v", tc.pattern, got, tc.change)
		}
		if got := accepted(func(api *APIMux) { api.HandleNoChange(tc.pattern, serve) }); got != tc.noChange {
			t.Errorf("HandleNoChange(%q) accepted %v, want %v", tc.pattern, got, tc.noChange)
		}
	}
	if accepted(func(api *APIMux) { api.HandleChange("POST /api/v1/example", Change{}, serve) }) {
		t.Error("HandleChange accepted a change without an action")
	}
	if accepted(func(api *APIMux) {
		api.Subtree("/api/v1/admin/", func(next http.Handler) http.Handler { return next }).HandleFunc("DELETE /api/v1/admin/example", serve)
	}) {
		t.Error("a subtree accepted a change route without its line")
	}
}

// The change routes of a subtree have their lines too, also for a request
// that the middleware of the subtree refuses before the request reaches its
// route: the audit middleware matches the request against the change routes
// that the muxes registered.
func TestAuditSubtreeRecordsAChangeThatItsMiddlewareRefused(t *testing.T) {
	logs := captureLogs(t)
	refuse := func(http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			writeError(w, http.StatusForbidden, "forbidden_admin", "Administrator access required")
		})
	}
	serve := func(http.ResponseWriter, *http.Request) {}
	var root *APIMux
	server := audited(ownerClaims(), func(api *APIMux) {
		root = api
		api.HandleNoChange("POST /api/v1/instances/{name}/chat/v1/chat/completions", serve)
		admin := api.Subtree("/api/v1/admin/", refuse)
		admin.HandleFunc("GET /api/v1/admin/policies/{name}", serve)
		admin.HandleChange("PUT /api/v1/admin/policies/{name}", AgentPolicyChange("admin.policy.update", NameFromPath), serve)
	})
	if w := serveAudited(server, http.MethodPut, "/api/v1/admin/policies/standard", `{}`); w.Code != http.StatusForbidden {
		t.Fatalf("refused update: %d %s", w.Code, w.Body.String())
	}
	entry := oneAuditEntry(t, logs)
	if entry.Action != "admin.policy.update" || entry.Route != "PUT /api/v1/admin/policies/{name}" ||
		entry.Target.Kind != "AgentPolicy" || entry.Target.Name != "standard" ||
		entry.Status != http.StatusForbidden || entry.Outcome != "rejected" || entry.ErrorCode != "forbidden_admin" {
		t.Fatalf("unexpected audit line: %s", entry.raw)
	}
	// A refused request that matches no change route changes nothing.
	logs.Reset()
	serveAudited(server, http.MethodPost, "/api/v1/admin/unknown", `{}`)
	serveAudited(server, http.MethodGet, "/api/v1/admin/policies/standard", "")
	if entries := auditEntries(t, logs); len(entries) != 0 {
		t.Fatalf("unexpected audit lines: %s", logs.String())
	}
	// The routes that can change something, of the subtree too.
	if got, want := root.Actions(), map[string]string{
		"PUT /api/v1/admin/policies/{name}":                      "admin.policy.update",
		"POST /api/v1/instances/{name}/chat/v1/chat/completions": "",
	}; !maps.Equal(got, want) {
		t.Fatalf("Actions() = %v, want %v", got, want)
	}
}

func TestAuditErrorCodeReadsOnlyTheCode(t *testing.T) {
	long := strings.Repeat("x", 2*auditBodyBytes)
	for _, tc := range []struct {
		name string
		body string
		want string
	}{
		{"code first", `{"error":{"code":"instance_changed","message":"Agent changed"}}`, "instance_changed"},
		{"message first", `{"error":{"message":"Agent changed","code":"instance_changed"}}`, "instance_changed"},
		{"other fields first", `{"uid":"u","error":{"details":[{"field":"a"}],"code":"configuration_incompatible"}}`, "configuration_incompatible"},
		{"cut after the code", `{"error":{"code":"configuration_incompatible","message":"` + long, "configuration_incompatible"},
		{"cut before the code", `{"error":{"message":"` + long + `","code":"late"}}`, ""},
		{"plain text", "forbidden\n", ""},
		{"no error object", `{"code":"top_level"}`, ""},
		{"code that is no code", `{"error":{"code":"Agent changed or was replaced"}}`, ""},
		{"code too long", `{"error":{"code":"` + strings.Repeat("a", 65) + `"}}`, ""},
		{"code of another type", `{"error":{"code":409}}`, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := []byte(tc.body)
			if len(body) > auditBodyBytes {
				body = body[:auditBodyBytes]
			}
			if got := auditErrorCode(body); got != tc.want {
				t.Fatalf("auditErrorCode = %q, want %q", got, tc.want)
			}
		})
	}
}
