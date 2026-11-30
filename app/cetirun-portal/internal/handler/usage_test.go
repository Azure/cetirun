// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	cetirunv1alpha1 "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/usage"
)

// fakeUsageReport records the requests of the handler and answers them.
type fakeUsageReport struct {
	mu              sync.Mutex
	status          usage.Status
	requests        []usage.Request
	agentUIDs       []string
	agentPeriods    []usage.Period
	coveragePeriods []usage.Period
	result          *usage.Result
	err             error
	coverageErr     error
}

func (f *fakeUsageReport) Status() usage.Status { return f.status }

func (f *fakeUsageReport) Usage(_ context.Context, request usage.Request) (*usage.Result, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.requests = append(f.requests, request)
	if f.err != nil {
		return nil, f.err
	}
	result := &usage.Result{Page: max(request.Page, 1), PageSize: usage.PageSize, Groups: []usage.Group{}}
	if f.result != nil {
		copied := *f.result
		copied.Groups = slices.Clone(f.result.Groups)
		result = &copied
	}
	return result, nil
}

func (f *fakeUsageReport) AgentUsage(_ context.Context, agentUID string, period usage.Period) (*usage.AgentResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.agentUIDs = append(f.agentUIDs, agentUID)
	f.agentPeriods = append(f.agentPeriods, period)
	if f.err != nil {
		return nil, f.err
	}
	return &usage.AgentResult{
		Totals: usage.Metrics{Answered: 9, FailedAttempts: 1, SpendUSD: 0.5},
		Models: []usage.ModelUsage{{Model: "gpt-5.4-nano", Metrics: usage.Metrics{Answered: 9, SpendUSD: 0.5}}},
		Days:   []usage.DayUsage{{Day: "2026-11-28", Metrics: usage.Metrics{Answered: 9, SpendUSD: 0.5}}},
	}, nil
}

func (f *fakeUsageReport) Coverage(_ context.Context, period usage.Period, now time.Time) (*usage.Coverage, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.coveragePeriods = append(f.coveragePeriods, period)
	if f.coverageErr != nil {
		return nil, f.coverageErr
	}
	coveredUntil := now.Add(-5 * time.Minute)
	return &usage.Coverage{CoveredUntil: &coveredUntil, Gaps: []usage.Gap{}, IncompleteDays: []string{}}, nil
}

func (f *fakeUsageReport) calls() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.requests) + len(f.agentUIDs) + len(f.coveragePeriods)
}

var usageNow = time.Date(2026, 11, 29, 10, 2, 0, 0, time.UTC)

func usageAgent(name, uid, alias, tenant, object string) *cetirunv1alpha1.Agent {
	agent := &cetirunv1alpha1.Agent{
		ObjectMeta: metav1.ObjectMeta{Name: name, UID: types.UID(uid),
			Annotations: map[string]string{kube.AnnotationAgentDisplayName: "The " + name}},
		Spec: cetirunv1alpha1.AgentSpec{User: cetirunv1alpha1.UserSpec{Alias: alias, DisplayName: alias + "@example.com"}},
	}
	if tenant != "" {
		agent.Annotations[cetirunv1alpha1.AnnotationOwnerTenantID] = tenant
		agent.Annotations[cetirunv1alpha1.AnnotationOwnerObjectID] = object
	}
	return agent
}

// usageAgents are two Agents and the CetiAdmin Agent of alice, an Agent of
// bob, an Agent of carol without owner IDs, and a CetiAdmin Agent of dave,
// who has no other Agent.
func usageAgents() []*cetirunv1alpha1.Agent {
	cetiAdmin := func(name, uid, alias, object string) *cetirunv1alpha1.Agent {
		agent := usageAgent(name, uid, alias, "tenant-1", object)
		agent.Annotations[kube.AnnotationCetiAdminInstallationUID] = "installation"
		agent.Spec.User.DisplayName = "CetiAdmin"
		return agent
	}
	return []*cetirunv1alpha1.Agent{
		cetiAdmin("cetiadmin", "uid-cetiadmin", "alice", "object-alice"),
		cetiAdmin("a-dave-admin", "uid-dave-admin", "dave", "object-dave"),
		usageAgent("alice-oc", "uid-alice-oc", "alice", "tenant-1", "object-alice"),
		usageAgent("alice-hm", "uid-alice-hm", "alice", "tenant-1", "object-alice"),
		usageAgent("bob-oc", "uid-bob-oc", "bob", "tenant-1", "object-bob"),
		usageAgent("carol-oc", "uid-carol-oc", "carol", "", ""),
	}
}

var (
	usageAlice = auth.Claims{Alias: "alice", TenantID: "TENANT-1", ObjectID: "Object-Alice"}
	usageBob   = auth.Claims{Alias: "bob", TenantID: "tenant-1", ObjectID: "object-bob"}
	usageAdmin = auth.Claims{Alias: "admin", TenantID: "tenant-1", ObjectID: "object-admin", IsAdmin: true}
	// carol signs in to a Portal without a token verifier: no verified IDs.
	usageCarol = auth.Claims{Alias: "carol"}
)

func newUsageHandler(report UsageReport) *UsageHandler {
	objects := []client.Object{}
	for _, agent := range usageAgents() {
		objects = append(objects, agent)
	}
	instances := &InstanceHandler{Kube: kube.NewClient(newFakeClient(objects...)), Usage: report, Now: func() time.Time { return usageNow }}
	return NewUsageHandler(instances)
}

func serveUsage(serve http.HandlerFunc, claims auth.Claims, target, name string) (*httptest.ResponseRecorder, map[string]any) {
	request := httptest.NewRequest(http.MethodGet, target, nil)
	if name != "" {
		request.SetPathValue("name", name)
	}
	request = request.WithContext(auth.NewContext(request.Context(), claims))
	recorder := httptest.NewRecorder()
	serve(recorder, request)
	body := map[string]any{}
	_ = json.Unmarshal(recorder.Body.Bytes(), &body)
	return recorder, body
}

func TestInstanceUsageIsForTheOwnerAndPortalAdministrators(t *testing.T) {
	report := &fakeUsageReport{status: usage.Status{State: usage.StateReady}}
	handler := newUsageHandler(report)

	recorder, body := serveUsage(handler.GetInstanceUsage, usageAlice, "/api/v1/instances/alice-oc/usage?days=7", "alice-oc")
	if recorder.Code != http.StatusOK || recorder.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("owner: %d %s", recorder.Code, recorder.Body.String())
	}
	week, _ := usage.LastDays(7, usageNow)
	if !reflect.DeepEqual(report.agentUIDs, []string{"uid-alice-oc"}) || !reflect.DeepEqual(report.agentPeriods, []usage.Period{week}) ||
		!reflect.DeepEqual(report.coveragePeriods, []usage.Period{week}) {
		t.Fatalf("report calls %v %v %v", report.agentUIDs, report.agentPeriods, report.coveragePeriods)
	}
	period, _ := body["period"].(map[string]any)
	if body["available"] != true || period["fromDay"] != "2026-11-23" || period["toDay"] != "2026-11-29" ||
		body["totals"] == nil || body["models"] == nil || body["days"] == nil || body["coverage"] == nil {
		t.Fatalf("owner body %v", body)
	}

	// Another user may not read it; the request reads nothing.
	calls := report.calls()
	if recorder, _ := serveUsage(handler.GetInstanceUsage, usageBob, "/api/v1/instances/alice-oc/usage", "alice-oc"); recorder.Code != http.StatusForbidden || report.calls() != calls {
		t.Fatalf("other user: %d, %d calls", recorder.Code, report.calls()-calls)
	}
	// A Portal administrator reads any Agent through the admin route.
	if recorder, _ := serveUsage(handler.GetAdminInstanceUsage, usageAdmin, "/api/v1/admin/instances/bob-oc/usage", "bob-oc"); recorder.Code != http.StatusOK ||
		report.agentUIDs[len(report.agentUIDs)-1] != "uid-bob-oc" {
		t.Fatalf("administrator: %d %v", recorder.Code, report.agentUIDs)
	}
	// Without days, the last 30 days.
	if recorder, _ := serveUsage(handler.GetInstanceUsage, usageAlice, "/api/v1/instances/alice-hm/usage", "alice-hm"); recorder.Code != http.StatusOK ||
		report.agentPeriods[len(report.agentPeriods)-1].Days() != 30 {
		t.Fatalf("default days: %d %v", recorder.Code, report.agentPeriods)
	}
	if recorder, _ := serveUsage(handler.GetInstanceUsage, usageAlice, "/api/v1/instances/gone/usage", "gone"); recorder.Code != http.StatusNotFound {
		t.Fatalf("unknown Agent: %d", recorder.Code)
	}
	calls = report.calls()
	for _, target := range []string{"?days=0", "?days=401", "?days=week", "?days=7&days=8", "?from=2026-11-01"} {
		if recorder, _ := serveUsage(handler.GetInstanceUsage, usageAlice, "/api/v1/instances/alice-oc/usage"+target, "alice-oc"); recorder.Code != http.StatusBadRequest {
			t.Errorf("%s: %d %s", target, recorder.Code, recorder.Body.String())
		}
	}
	if report.calls() != calls {
		t.Fatalf("refused requests read the report: %d calls", report.calls()-calls)
	}
}

func TestUsageWithoutAReadyReportNamesItsState(t *testing.T) {
	for _, tc := range []struct {
		name       string
		report     UsageReport
		off        string
		wantState  string
		wantReason string
	}{
		{"not configured", nil, "", "disabled", "the usage report is not configured"},
		{"unusable configuration", nil, "the ADX endpoint must be the query URI of the Kusto cluster", "off", "the ADX endpoint must be the query URI of the Kusto cluster"},
		{"checking", &fakeUsageReport{status: usage.Status{State: usage.StateChecking, Reason: "the Kusto query failed with HTTP 403"}}, "", "checking", "the Kusto query failed with HTTP 403"},
		{"rows of another cluster", &fakeUsageReport{status: usage.Status{State: usage.StateOff, Reason: `rows of the cluster "e2e"`}}, "", "off", `rows of the cluster "e2e"`},
	} {
		handler := newUsageHandler(tc.report)
		handler.instances.UsageOff = tc.off
		for _, route := range []struct {
			serve  http.HandlerFunc
			claims auth.Claims
			target string
			name   string
		}{
			{handler.GetInstanceUsage, usageAlice, "/api/v1/instances/alice-oc/usage", "alice-oc"},
			{handler.GetUsage, usageAlice, "/api/v1/usage", ""},
			{handler.GetAdminUsage, usageAdmin, "/api/v1/admin/usage", ""},
			{handler.GetAdminInstanceUsage, usageAdmin, "/api/v1/admin/instances/alice-oc/usage", "alice-oc"},
		} {
			recorder, body := serveUsage(route.serve, route.claims, route.target, route.name)
			// Only Portal administrators get the reason.
			wantReason := ""
			if route.claims.IsAdmin {
				wantReason = tc.wantReason
			}
			reason, _ := body["reason"].(string)
			if recorder.Code != http.StatusOK || body["available"] != false || body["state"] != tc.wantState || reason != wantReason || body["totals"] != nil {
				t.Errorf("%s, %s: %d %v", tc.name, route.target, recorder.Code, body)
			}
		}
		if fake, ok := tc.report.(*fakeUsageReport); ok && fake.calls() != 0 {
			t.Errorf("%s: %d calls", tc.name, fake.calls())
		}
	}
}

func sortedScope(scope usage.Scope) usage.Scope {
	scope.AgentUIDs = slices.Clone(scope.AgentUIDs)
	slices.Sort(scope.AgentUIDs)
	return scope
}

func TestUserUsageReadsTheCallersRowsOnly(t *testing.T) {
	report := &fakeUsageReport{status: usage.Status{State: usage.StateReady}}
	handler := newUsageHandler(report)
	recorder, body := serveUsage(handler.GetUsage, usageAlice,
		"/api/v1/usage?fromDay=2026-11-01&toDay=2026-11-28&groupBy=model&agent=uid-alice-oc&model=gpt-5.4-nano&copilot=true&page=2", "")
	if recorder.Code != http.StatusOK || body["groupBy"] != "model" || body["available"] != true {
		t.Fatalf("%d %s", recorder.Code, recorder.Body.String())
	}
	november, _ := usage.ParsePeriod("2026-11-01", "2026-11-28", usageNow)
	// The verified IDs of the caller, and the caller's current Agents, with
	// the CetiAdmin Agent of the caller.
	copilot := true
	want := usage.Request{
		Scope:  usage.Scope{UserID: "tenant-1/object-alice", AgentUIDs: []string{"uid-alice-hm", "uid-alice-oc", "uid-cetiadmin"}},
		Period: november, GroupBy: usage.GroupByModel, Page: 2,
		Filter: usage.Filter{Agent: "uid-alice-oc", Model: "gpt-5.4-nano", Copilot: &copilot},
	}
	if got := report.requests[0]; !reflect.DeepEqual(got.Filter, want.Filter) || !reflect.DeepEqual(sortedScope(got.Scope), want.Scope) ||
		got.Period != want.Period || got.GroupBy != want.GroupBy || got.Page != want.Page {
		t.Fatalf("request %+v", got)
	}

	// Without verified IDs, the caller's current Agents only. Without
	// parameters, the current month by Agent.
	if recorder, _ := serveUsage(handler.GetUsage, usageCarol, "/api/v1/usage", ""); recorder.Code != http.StatusOK {
		t.Fatalf("carol: %d %s", recorder.Code, recorder.Body.String())
	}
	month, _ := usage.ParsePeriod("", "", usageNow)
	if got := report.requests[1]; !reflect.DeepEqual(got.Scope, usage.Scope{AgentUIDs: []string{"uid-carol-oc"}}) ||
		got.Period != month || got.GroupBy != usage.GroupByAgent || got.Page != 1 {
		t.Fatalf("carol's request %+v", got)
	}

	// A user cannot widen the scope or group by Team or user.
	calls := report.calls()
	for _, target := range []string{"?user=tenant-1/object-bob", "?team=sm-team", "?groupBy=user", "?groupBy=team", "?page=0",
		"?fromDay=2026-11", "?toDay=2026-11-30", "?model=a&model=b", "?copilot=yes", "?copilot=1", "?copilot=TRUE", "?copilot=true&copilot=false"} {
		if recorder, _ := serveUsage(handler.GetUsage, usageAlice, "/api/v1/usage"+target, ""); recorder.Code != http.StatusBadRequest {
			t.Errorf("%s: %d %s", target, recorder.Code, recorder.Body.String())
		}
	}
	if report.calls() != calls {
		t.Fatalf("refused requests read the report: %d calls", report.calls()-calls)
	}
}

func TestAdminUsageReadsTheClusterAndNamesTheGroups(t *testing.T) {
	report := &fakeUsageReport{status: usage.Status{State: usage.StateReady}, result: &usage.Result{Page: 1, PageSize: usage.PageSize,
		Groups: []usage.Group{{Key: "uid-bob-oc", Agent: "bob-oc"}, {Key: "uid-gone", Agent: "gone"}, {Key: ""}}}}
	handler := newUsageHandler(report)
	recorder, body := serveUsage(handler.GetAdminUsage, usageAdmin,
		"/api/v1/admin/usage?groupBy=agent&team=sm-team&user=tenant-1/object-bob&agent=uid-bob-oc&model=gpt-6-sol", "")
	if recorder.Code != http.StatusOK {
		t.Fatalf("%d %s", recorder.Code, recorder.Body.String())
	}
	got := report.requests[0]
	if !reflect.DeepEqual(got.Scope, usage.Scope{All: true}) ||
		got.Filter != (usage.Filter{Team: "sm-team", User: "tenant-1/object-bob", Agent: "uid-bob-oc", Model: "gpt-6-sol"}) {
		t.Fatalf("request %+v", got)
	}
	groups, _ := body["groups"].([]any)
	if len(groups) != 3 {
		t.Fatalf("groups %v", body["groups"])
	}
	current, gone, other := groups[0].(map[string]any), groups[1].(map[string]any), groups[2].(map[string]any)
	if current["current"] != true || current["displayName"] != "The bob-oc" || gone["current"] != false || gone["displayName"] != nil ||
		other["current"] != nil || other["key"] != "" {
		t.Fatalf("groups %v", groups)
	}

	// The users are named from their Agents, not from a CetiAdmin Agent.
	report.result.Groups = []usage.Group{{Key: "tenant-1/object-alice"}, {Key: "agent:uid-carol-oc"}, {Key: "alice-before-v020"},
		{Key: "tenant-1/object-dave"}}
	_, body = serveUsage(handler.GetAdminUsage, usageAdmin, "/api/v1/admin/usage?groupBy=user", "")
	groups, _ = body["groups"].([]any)
	names := []any{}
	for _, group := range groups {
		names = append(names, group.(map[string]any)["displayName"])
	}
	if !reflect.DeepEqual(names, []any{"alice@example.com", "carol@example.com", nil, nil}) {
		t.Fatalf("user names %v", names)
	}
	if recorder, _ := serveUsage(handler.GetAdminUsage, usageAdmin, "/api/v1/admin/usage?groupBy=owner", ""); recorder.Code != http.StatusBadRequest {
		t.Fatalf("unknown grouping: %d", recorder.Code)
	}
	// The route filter of an administrator's report.
	if recorder, _ := serveUsage(handler.GetAdminUsage, usageAdmin, "/api/v1/admin/usage?groupBy=day&model=gpt-6-astra&copilot=false", ""); recorder.Code != http.StatusOK {
		t.Fatalf("route filter: %d %s", recorder.Code, recorder.Body.String())
	}
	if got := report.requests[len(report.requests)-1].Filter; got.Model != "gpt-6-astra" || got.Copilot == nil || *got.Copilot {
		t.Fatalf("route filter %+v", got)
	}
}

// newUsageHandlerWithoutAgents serves the usage with a Kubernetes API that
// cannot list the Agents.
func newUsageHandlerWithoutAgents(report UsageReport) *UsageHandler {
	failing := interceptor.NewClient(newFakeClient().(client.WithWatch), interceptor.Funcs{
		List: func(context.Context, client.WithWatch, client.ObjectList, ...client.ListOption) error {
			return errors.New("the API server is unavailable")
		},
	})
	instances := &InstanceHandler{Kube: kube.NewClient(failing), Usage: report, Now: func() time.Time { return usageNow }}
	return NewUsageHandler(instances)
}

func TestAdminUsageByDayModelOrTeamDoesNotNeedTheAgents(t *testing.T) {
	report := &fakeUsageReport{status: usage.Status{State: usage.StateReady}}
	handler := newUsageHandlerWithoutAgents(report)
	for _, groupBy := range []string{"day", "model", "team"} {
		if recorder, _ := serveUsage(handler.GetAdminUsage, usageAdmin, "/api/v1/admin/usage?groupBy="+groupBy, ""); recorder.Code != http.StatusOK {
			t.Errorf("%s: %d %s", groupBy, recorder.Code, recorder.Body.String())
		}
	}
	// The groups of Agents and users are named from the Agents, and a user's
	// scope comes from them: without them, these requests fail.
	for _, tc := range []struct {
		serve  http.HandlerFunc
		claims auth.Claims
		target string
	}{
		{handler.GetAdminUsage, usageAdmin, "/api/v1/admin/usage?groupBy=agent"},
		{handler.GetAdminUsage, usageAdmin, "/api/v1/admin/usage?groupBy=user"},
		{handler.GetUsage, usageAlice, "/api/v1/usage?groupBy=day"},
	} {
		if recorder, _ := serveUsage(tc.serve, tc.claims, tc.target, ""); recorder.Code != http.StatusInternalServerError {
			t.Errorf("%s: %d %s", tc.target, recorder.Code, recorder.Body.String())
		}
	}
	if len(report.requests) != 3 {
		t.Fatalf("%d usage requests, want the 3 of the reports by day, model and Team", len(report.requests))
	}
}

func TestUsageQueryFailuresAreBadGateways(t *testing.T) {
	report := &fakeUsageReport{status: usage.Status{State: usage.StateReady}, err: &usage.QueryError{Status: 429, Code: "TooManyRequests"}}
	handler := newUsageHandler(report)
	for _, tc := range []struct {
		serve  http.HandlerFunc
		claims auth.Claims
		target string
		name   string
	}{
		{handler.GetUsage, usageAlice, "/api/v1/usage", ""},
		{handler.GetInstanceUsage, usageAlice, "/api/v1/instances/alice-oc/usage", "alice-oc"},
		{handler.GetAdminUsage, usageAdmin, "/api/v1/admin/usage", ""},
	} {
		recorder, body := serveUsage(tc.serve, tc.claims, tc.target, tc.name)
		detail, _ := body["error"].(map[string]any)
		message, _ := detail["message"].(string)
		// Only Portal administrators get the error of the query.
		if recorder.Code != http.StatusBadGateway || detail["code"] != "usage_query_failed" ||
			strings.Contains(message, "TooManyRequests") != tc.claims.IsAdmin {
			t.Errorf("%s: %d %v", tc.target, recorder.Code, body)
		}
	}
	report.err = &usage.RequestError{Message: "page must be a number from 1 to 10"}
	if recorder, _ := serveUsage(handler.GetAdminUsage, usageAdmin, "/api/v1/admin/usage?page=11", ""); recorder.Code != http.StatusBadRequest {
		t.Fatalf("refused page: %d", recorder.Code)
	}
}

func TestUsageWithoutItsCoverageStillAnswers(t *testing.T) {
	// For example, a logs database without the coverage view.
	report := &fakeUsageReport{status: usage.Status{State: usage.StateReady},
		coverageErr: &usage.QueryError{Status: 400, Code: "General_BadRequest", Message: "Failed to resolve scalar expression named 'GatewayCoverageGaps'"}}
	handler := newUsageHandler(report)
	for _, tc := range []struct {
		serve  http.HandlerFunc
		target string
		name   string
	}{
		{handler.GetUsage, "/api/v1/usage", ""},
		{handler.GetInstanceUsage, "/api/v1/instances/alice-oc/usage", "alice-oc"},
	} {
		recorder, body := serveUsage(tc.serve, usageAlice, tc.target, tc.name)
		if _, ok := body["coverage"]; recorder.Code != http.StatusOK || body["available"] != true || body["totals"] == nil || ok {
			t.Errorf("%s: %d %v", tc.target, recorder.Code, body)
		}
	}
}
