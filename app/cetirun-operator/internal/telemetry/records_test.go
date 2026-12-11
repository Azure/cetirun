// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package telemetry

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/go-logr/logr"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
)

func synthAgent() *api.Agent {
	created := metav1.NewTime(time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC))
	image := "registry.example.com/agents/hermes-gateway:1.2.3@sha256:" + strings.Repeat("a", 64)
	return &api.Agent{
		ObjectMeta: metav1.ObjectMeta{
			Name: "example", UID: types.UID("agent-uid"), CreationTimestamp: created,
			Annotations: map[string]string{
				api.AnnotationOwnerTenantID: "tenant-id", api.AnnotationOwnerObjectID: "object-id",
				"unrelated.example.com/value": "kept out",
			},
		},
		Spec: api.AgentSpec{
			Agent:      api.HarnessSpec{Type: api.AgentType("hermes"), Image: &image},
			User:       api.UserSpec{Alias: "owner", DisplayName: "Owner Example", Email: "owner@example.com"},
			Team:       "team-a",
			SandboxRef: "kata",
			Helm: api.HelmSpec{Version: "1.2.3", Values: map[string]runtime.RawExtension{
				"extraEnv": {Raw: []byte(`[{"name":"SYNTHETIC_SECRET","value":"do-not-record"}]`)},
			}},
		},
		Status: api.AgentStatus{
			Phase: "Ready", Namespace: "cetirun-example",
			Policy: &api.PolicyStatus{EffectivePolicyRef: &api.EffectivePolicyReference{
				PolicyObjectReference: api.PolicyObjectReference{Name: "policy-a"}}},
			AIGateway: &api.AIGatewayStatus{BudgetUSD: "25", BudgetDuration: "1mo", SpendUSD: "12.345678"},
		},
	}
}

func TestAgentRecordHoldsTheMappingAndNothingElse(t *testing.T) {
	record := AgentRecordOf(synthAgent())
	want := AgentRecord{
		Name: "example", UID: "agent-uid", Namespace: "cetirun-example", Type: "hermes",
		ChartVersion: "1.2.3", Image: "registry.example.com/agents/hermes-gateway:1.2.3@sha256:" + strings.Repeat("a", 64),
		Team: "team-a", Sandbox: "kata", Policy: "policy-a", Phase: "Ready", BudgetUSD: "25",
		Created: "2026-01-02T03:04:05Z",
		Owner: Owner{Alias: "owner", DisplayName: "Owner Example", Email: "owner@example.com",
			TenantID: "tenant-id", ObjectID: "object-id"},
	}
	if *record != want {
		t.Fatalf("record = %+v, want %+v", *record, want)
	}
	encoded, err := json.Marshal(record)
	if err != nil {
		t.Fatal(err)
	}
	for _, leaked := range []string{"do-not-record", "SYNTHETIC_SECRET", "kept out", "12.345678", "1mo"} {
		if strings.Contains(string(encoded), leaked) {
			t.Fatalf("record contains %q: %s", leaked, encoded)
		}
	}
	for _, field := range []string{`"chart_version":"1.2.3"`, `"image":"registry.example.com/agents/hermes-gateway:1.2.3@sha256:`} {
		if !strings.Contains(string(encoded), field) {
			t.Fatalf("record lacks %s: %s", field, encoded)
		}
	}
}

func TestAgentRecordLeavesOutTheVersionsThatTheSpecDoesNotPinYet(t *testing.T) {
	// The operator pins the chart version and the image at its first
	// reconcile; until then, the record has neither.
	agent := synthAgent()
	agent.Spec.Helm.Version, agent.Spec.Agent.Image = "", nil
	record := AgentRecordOf(agent)
	if record.ChartVersion != "" || record.Image != "" {
		t.Fatalf("record = %+v", *record)
	}
	encoded, err := json.Marshal(record)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(encoded), "chart_version") || strings.Contains(string(encoded), `"image"`) {
		t.Fatalf("record names empty versions: %s", encoded)
	}
}

func TestAgentNamespaceFallsBackToTheNamingRule(t *testing.T) {
	agent := synthAgent()
	agent.Status.Namespace = ""
	if got := AgentNamespace(agent); got != "cetirun-example" {
		t.Fatalf("namespace = %q", got)
	}
}

func TestAgentRecordUsesTheLegacyUserTeam(t *testing.T) {
	agent := synthAgent()
	agent.Spec.Team, agent.Spec.User.Team = "", "legacy-team"
	if got := AgentRecordOf(agent).Team; got != "legacy-team" {
		t.Fatalf("team = %q", got)
	}
}

func TestEventRecordClipsTheMessageAndUsesTheSeriesCount(t *testing.T) {
	first := metav1.NewTime(time.Date(2026, 1, 2, 3, 0, 0, 0, time.UTC))
	last := metav1.NewMicroTime(time.Date(2026, 1, 2, 4, 0, 0, 0, time.UTC))
	event := &corev1.Event{
		ObjectMeta:          metav1.ObjectMeta{Name: "example.1", Namespace: "cetirun-example", UID: "event-uid", ResourceVersion: "7"},
		InvolvedObject:      corev1.ObjectReference{APIVersion: "cetirun.microsoft.com/v1alpha1", Kind: "Agent", Name: "example", UID: "agent-uid"},
		Type:                corev1.EventTypeWarning,
		Reason:              "ProvisioningFailed",
		Message:             strings.Repeat("é", MaxTextLength+10),
		Count:               2,
		FirstTimestamp:      first,
		LastTimestamp:       first,
		ReportingController: "cetirun-operator",
		Series:              &corev1.EventSeries{Count: 5, LastObservedTime: last},
	}
	record := EventRecordOf(event)
	if got := len([]rune(record.Message)); got != MaxTextLength {
		t.Fatalf("message has %d characters", got)
	}
	if record.Count != 5 || record.LastTime != "2026-01-02T04:00:00Z" || record.FirstTime != "2026-01-02T03:00:00Z" {
		t.Fatalf("count/time = %d %s %s", record.Count, record.FirstTime, record.LastTime)
	}
	if record.Object.Kind != "Agent" || record.Object.UID != "agent-uid" || record.Source != "cetirun-operator" {
		t.Fatalf("object = %+v source = %q", record.Object, record.Source)
	}
}

func TestEventFilter(t *testing.T) {
	cases := []struct {
		name  string
		event corev1.Event
		want  bool
	}{
		{"platform namespace", corev1.Event{ObjectMeta: metav1.ObjectMeta{Namespace: "cetirun-system"}, Type: "Normal"}, true},
		{"agent namespace", corev1.Event{ObjectMeta: metav1.ObjectMeta{Namespace: "cetirun-example"}, Type: "Normal"}, true},
		{"cetirun resource", corev1.Event{ObjectMeta: metav1.ObjectMeta{Namespace: "default"}, Type: "Normal",
			InvolvedObject: corev1.ObjectReference{APIVersion: "cetirun.microsoft.com/v1alpha1", Kind: "Agent"}}, true},
		{"warning elsewhere", corev1.Event{ObjectMeta: metav1.ObjectMeta{Namespace: "kube-system"}, Type: "Warning"}, true},
		{"normal elsewhere", corev1.Event{ObjectMeta: metav1.ObjectMeta{Namespace: "kube-system"}, Type: "Normal",
			InvolvedObject: corev1.ObjectReference{APIVersion: "v1", Kind: "Pod"}}, false},
	}
	for _, c := range cases {
		if got := EventsWarningsAndCetiRun.Keep(&c.event); got != c.want {
			t.Errorf("%s: Keep = %v", c.name, got)
		}
		if !EventsAll.Keep(&c.event) || EventsNone.Keep(&c.event) {
			t.Errorf("%s: all/none filters are wrong", c.name)
		}
	}
	if EventFilter("everything").Valid() {
		t.Fatal("unknown filter accepted")
	}
}

func TestClipKeepsWholeCharacters(t *testing.T) {
	for _, c := range []struct {
		text  string
		limit int
		want  string
	}{{"abc", 5, "abc"}, {"abcdef", 3, "abc"}, {"日本語テキスト", 3, "日本語"}, {"", 0, ""}} {
		if got := Clip(c.text, c.limit); got != c.want {
			t.Errorf("Clip(%q, %d) = %q", c.text, c.limit, got)
		}
	}
}

func TestWriterWritesOneLinePerRecord(t *testing.T) {
	var out bytes.Buffer
	writer := NewWriter(&out)
	writer.now = func() time.Time { return time.Date(2026, 1, 2, 3, 4, 5, 6, time.UTC) }
	if err := writer.Write(LogTypeAgent, Record{Action: ActionSnapshot, Agent: AgentRecordOf(synthAgent())}); err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n")
	if len(lines) != 1 {
		t.Fatalf("got %d lines", len(lines))
	}
	var decoded map[string]any
	if err := json.Unmarshal([]byte(lines[0]), &decoded); err != nil {
		t.Fatal(err)
	}
	if decoded["log_type"] != LogTypeAgent || decoded["schema_version"] != float64(SchemaVersion) ||
		decoded["time"] != "2026-01-02T03:04:05.000000006Z" || decoded["action"] != ActionSnapshot {
		t.Fatalf("record = %v", decoded)
	}
	if _, present := decoded["event"]; present {
		t.Fatal("empty sections must be left out")
	}
}

func TestRecorderWritesChangesOnceAndSnapshotsAlways(t *testing.T) {
	var out bytes.Buffer
	recorder := &Recorder{Writer: NewWriter(&out), Events: EventsNone, Log: logr.Discard()}
	agent := synthAgent()
	kind := kinds[0]
	recorder.inventory(kind, agent, ActionUpsert)
	recorder.inventory(kind, agent, ActionUpsert)
	changed := agent.DeepCopy()
	changed.Status.Phase = "Suspended"
	recorder.inventory(kind, changed, ActionUpsert)
	recorder.inventory(kind, changed, ActionSnapshot)
	recorder.inventory(kind, changed, ActionDelete)
	var actions []string
	for _, line := range strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n") {
		var record Record
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatal(err)
		}
		actions = append(actions, record.Action+":"+record.Agent.Phase)
	}
	want := []string{"upsert:Ready", "upsert:Suspended", "snapshot:Suspended", "delete:Suspended"}
	if strings.Join(actions, ",") != strings.Join(want, ",") {
		t.Fatalf("actions = %v, want %v", actions, want)
	}
}

func TestRecorderWritesAnUpgradeOfTheChartOrTheImage(t *testing.T) {
	var out bytes.Buffer
	recorder := &Recorder{Writer: NewWriter(&out), Events: EventsNone, Log: logr.Discard()}
	agent := synthAgent()
	kind := kinds[0]
	recorder.inventory(kind, agent, ActionUpsert)
	upgraded := agent.DeepCopy()
	upgraded.Spec.Helm.Version = "1.2.4"
	recorder.inventory(kind, upgraded, ActionUpsert)
	newImage := "registry.example.com/agents/hermes-gateway:1.2.4@sha256:" + strings.Repeat("b", 64)
	repinned := upgraded.DeepCopy()
	repinned.Spec.Agent.Image = &newImage
	recorder.inventory(kind, repinned, ActionUpsert)
	recorder.inventory(kind, repinned, ActionUpsert)
	var got []string
	for _, line := range strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n") {
		var record Record
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatal(err)
		}
		got = append(got, record.Agent.ChartVersion+" "+record.Agent.Image)
	}
	oldImage := *agent.Spec.Agent.Image
	want := []string{"1.2.3 " + oldImage, "1.2.4 " + oldImage, "1.2.4 " + newImage}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("records = %v, want %v", got, want)
	}
}

func int64Pointer(value int64) *int64 { return &value }

func synthPolicy() *api.AgentPolicy {
	created := metav1.NewTime(time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC))
	return &api.AgentPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "policy-a", UID: types.UID("policy-uid"), Generation: 4,
			CreationTimestamp: created},
		Spec: api.AgentPolicySpec{
			Harnesses: api.AgentPolicyHarnesses{Allowed: []api.AgentType{"hermes"}},
			ModelAccess: api.AgentPolicyModelAccess{
				Copilot:       api.AgentPolicyCopilotAccess{Allowed: true},
				SharedModels:  api.AgentPolicySharedModelsAccess{Allowed: []string{"router-c", "gpt-b", "gpt-a"}},
				GatewayBudget: &api.AgentPolicyGatewayBudget{DefaultMonthlyUSD: "10", MaxMonthlyUSD: "50.5"},
				RateLimits: &api.AgentPolicyRateLimits{
					MaxParallelRequests: int64Pointer(4), RPM: int64Pointer(60), TPM: int64Pointer(200000),
					PerModel: map[string]api.AgentPolicyModelRateLimit{
						"gpt-b": {TPM: int64Pointer(100000)}, "gpt-a": {RPM: int64Pointer(30)}},
				},
			},
			AgentIdentity: api.AgentPolicyAgentIdentity{Allowed: true, CredentialServices: []string{"kept-out-service"}},
			Network:       api.AgentPolicyNetwork{BlockedFQDNs: []string{"kept-out.example.com"}},
		},
		Status: api.AgentPolicyStatus{Conditions: []metav1.Condition{
			{Type: "Accepted", Status: metav1.ConditionTrue, ObservedGeneration: 4}}},
	}
}

// keyBlockedProperty returns the key_blocked property of an encoded Agent
// record, or empty when the record has none.
func keyBlockedProperty(encoded []byte) string {
	for _, property := range []string{`"key_blocked":true`, `"key_blocked":false`} {
		if strings.Contains(string(encoded), property) {
			return property
		}
	}
	return ""
}

func TestAgentRecordNamesTheBlockOfTheKeyThatTheOperatorConfirmed(t *testing.T) {
	verified := metav1.NewTime(time.Date(2026, 1, 3, 4, 5, 6, 0, time.UTC))
	confirmed := func(blocked bool) *AgentRecord { return &AgentRecord{KeyBlocked: &blocked} }
	cases := []struct {
		name     string
		status   *api.AIGatewayStatus
		previous *AgentRecord
		want     string
	}{
		{"no AI Gateway status", nil, confirmed(true), ""},
		{"no key yet", &api.AIGatewayStatus{Reason: "NoModelEntitlement"}, nil, ""},
		// The operator's read found the key active.
		{"active key", &api.AIGatewayStatus{KeyID: "key-id", Phase: api.AIGatewayPhaseReady, LastVerifiedTime: &verified},
			confirmed(true), `"key_blocked":false`},
		{"block read back", &api.AIGatewayStatus{KeyID: "key-id", Reason: "Suspended", Blocked: true}, nil, `"key_blocked":true`},
		// The operator found the key blocked outside CetiRun, and set the
		// reason before status.blocked.
		{"block outside CetiRun", &api.AIGatewayStatus{KeyID: "key-id", Reason: "KeyBlocked"}, confirmed(false),
			`"key_blocked":true`},
		// The operator recorded its block, and the AI Gateway has not
		// confirmed it yet: the key stays as it was.
		{"block not applied yet", &api.AIGatewayStatus{KeyID: "key-id", Phase: api.AIGatewayPhaseReady, Reason: "Suspended"},
			confirmed(false), `"key_blocked":false`},
		{"block not applied yet, without an earlier record",
			&api.AIGatewayStatus{KeyID: "key-id", Phase: api.AIGatewayPhaseReady, Reason: "Suspended"}, nil, ""},
		// A key blocked for a policy without models gets the reason Suspended:
		// the operator clears status.blocked until its next read.
		{"new reason for a block", &api.AIGatewayStatus{KeyID: "key-id", Phase: api.AIGatewayPhaseReady, Reason: "Suspended"},
			confirmed(true), `"key_blocked":true`},
		// A failed read replaces the reason KeyBlocked of a block outside
		// CetiRun.
		{"failed read after a block", &api.AIGatewayStatus{KeyID: "key-id", Phase: api.AIGatewayPhaseDegraded,
			Reason: "GatewayUnavailable"}, confirmed(true), `"key_blocked":true`},
		{"failed read of an active key", &api.AIGatewayStatus{KeyID: "key-id", Phase: api.AIGatewayPhaseDegraded,
			Reason: "GatewayUnavailable"}, confirmed(false), `"key_blocked":false`},
		// The operator read the key back, open after an administrator lifted
		// a block, then found that the key does not reach the configured
		// CetiAdmin model.
		{"read of an open key whose model is missing", &api.AIGatewayStatus{KeyID: "key-id",
			Phase: api.AIGatewayPhaseDegraded, Reason: "ModelUnavailable"}, confirmed(true), `"key_blocked":false`},
		{"read of an open key whose model is missing, without an earlier record", &api.AIGatewayStatus{KeyID: "key-id",
			Phase: api.AIGatewayPhaseDegraded, Reason: "ModelUnavailable"}, nil, `"key_blocked":false`},
	}
	for _, c := range cases {
		agent := synthAgent()
		agent.Status.AIGateway = c.status
		encoded, err := json.Marshal(agentRecordAfter(agent, c.previous))
		if err != nil {
			t.Fatal(err)
		}
		if got := keyBlockedProperty(encoded); got != c.want {
			t.Errorf("%s: key_blocked %q, want %q: %s", c.name, got, c.want, encoded)
		}
		if c.status == nil && strings.Contains(string(encoded), "budget_usd") {
			t.Errorf("an Agent without an AI Gateway key has a budget: %s", encoded)
		}
	}
}

func TestAgentPolicyRecordHoldsTheGatewayAccessAndNothingElse(t *testing.T) {
	encoded, err := json.Marshal(AgentPolicyRecordOf(synthPolicy()))
	if err != nil {
		t.Fatal(err)
	}
	want := `{"name":"policy-a","uid":"policy-uid","generation":4,"accepted":"True",` +
		`"default_monthly_budget_usd":"10","max_monthly_budget_usd":"50.5","copilot":true,` +
		`"shared_models":["gpt-a","gpt-b","router-c"],"rate_limits":{"max_parallel_requests":4,"rpm":60,"tpm":200000,` +
		`"per_model":{"gpt-a":{"rpm":30},"gpt-b":{"tpm":100000}}},"created":"2026-01-02T03:04:05Z"}`
	if string(encoded) != want {
		t.Fatalf("record = %s\nwant     %s", encoded, want)
	}
}

func TestAgentPolicyRecordLeavesOutTheAccessThatThePolicyDoesNotSet(t *testing.T) {
	policy := synthPolicy()
	policy.Spec.ModelAccess = api.AgentPolicyModelAccess{}
	encoded, err := json.Marshal(AgentPolicyRecordOf(policy))
	if err != nil {
		t.Fatal(err)
	}
	// A policy that does not allow GitHub Copilot says so.
	want := `{"name":"policy-a","uid":"policy-uid","generation":4,"accepted":"True","copilot":false,` +
		`"created":"2026-01-02T03:04:05Z"}`
	if string(encoded) != want {
		t.Fatalf("record = %s\nwant     %s", encoded, want)
	}
}

func TestAgentPolicyRecordNamesTheAcceptanceOfItsGenerationOnly(t *testing.T) {
	policy := synthPolicy()
	// An edit: the condition is still of the generation before it.
	policy.Generation = 5
	policy.Spec.ModelAccess.GatewayBudget.MaxMonthlyUSD = "80"
	if record := AgentPolicyRecordOf(policy); record.Accepted != "" || record.MaxMonthlyBudgetUSD != "80" {
		t.Fatalf("record = %+v", *record)
	}
	policy.Status.Conditions[0].ObservedGeneration = 5
	policy.Status.Conditions[0].Status = metav1.ConditionFalse
	if record := AgentPolicyRecordOf(policy); record.Accepted != "False" {
		t.Fatalf("record = %+v", *record)
	}
}

func kindOf(t *testing.T, logType string) inventory {
	t.Helper()
	for _, kind := range kinds {
		if kind.logType == logType {
			return kind
		}
	}
	t.Fatalf("no inventory kind %s", logType)
	return inventory{}
}

func TestRecorderWritesAChangeOfTheAccessOrTheBudget(t *testing.T) {
	var out bytes.Buffer
	recorder := &Recorder{Writer: NewWriter(&out), Events: EventsNone, Log: logr.Discard()}
	policies, agents := kindOf(t, LogTypeAgentPolicy), kindOf(t, LogTypeAgent)
	policy := synthPolicy()
	recorder.inventory(policies, policy, ActionUpsert)
	reordered := policy.DeepCopy()
	reordered.Spec.ModelAccess.SharedModels.Allowed = []string{"gpt-a", "router-c", "gpt-b"}
	recorder.inventory(policies, reordered, ActionUpsert)
	raised := reordered.DeepCopy()
	raised.Spec.ModelAccess.GatewayBudget.MaxMonthlyUSD = "80"
	recorder.inventory(policies, raised, ActionUpsert)
	limited := raised.DeepCopy()
	limited.Spec.ModelAccess.RateLimits.PerModel["gpt-a"] = api.AgentPolicyModelRateLimit{RPM: int64Pointer(10)}
	recorder.inventory(policies, limited, ActionUpsert)
	agent := synthAgent()
	agent.Status.AIGateway.KeyID = "key-id"
	agent.Status.AIGateway.Phase = api.AIGatewayPhaseReady
	recorder.inventory(agents, agent, ActionUpsert)
	spent := agent.DeepCopy()
	spent.Status.AIGateway.SpendUSD = "20"
	recorder.inventory(agents, spent, ActionUpsert)
	lowered := spent.DeepCopy()
	lowered.Status.AIGateway.BudgetUSD = "5"
	recorder.inventory(agents, lowered, ActionUpsert)
	// The operator records its block before the AI Gateway applies it.
	pending := lowered.DeepCopy()
	pending.Status.AIGateway.Reason = "Suspended"
	recorder.inventory(agents, pending, ActionUpsert)
	blocked := pending.DeepCopy()
	blocked.Status.AIGateway.Blocked = true
	recorder.inventory(agents, blocked, ActionUpsert)
	// A new reason for the block clears status.blocked until the next read,
	// and a failed read confirms nothing: the key stays blocked.
	reason := blocked.DeepCopy()
	reason.Status.AIGateway.Blocked, reason.Status.AIGateway.Reason = false, "PolicyReprojection"
	recorder.inventory(agents, reason, ActionUpsert)
	failed := reason.DeepCopy()
	failed.Status.AIGateway.Phase = api.AIGatewayPhaseDegraded
	recorder.inventory(agents, failed, ActionUpsert)
	// The next read finds the key active.
	active := failed.DeepCopy()
	active.Status.AIGateway.Phase, active.Status.AIGateway.Reason = api.AIGatewayPhaseReady, ""
	recorder.inventory(agents, active, ActionUpsert)
	var got []string
	for _, line := range strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n") {
		var record Record
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatal(err)
		}
		if policy := record.AgentPolicy; policy != nil {
			got = append(got, fmt.Sprintf("policy %s %d", policy.MaxMonthlyBudgetUSD, *policy.RateLimits.PerModel["gpt-a"].RPM))
		} else {
			blocked := "unknown"
			if record.Agent.KeyBlocked != nil {
				blocked = fmt.Sprint(*record.Agent.KeyBlocked)
			}
			got = append(got, fmt.Sprintf("agent %s %s", record.Agent.BudgetUSD, blocked))
		}
	}
	want := []string{"policy 50.5 30", "policy 80 30", "policy 80 10", "agent 25 false", "agent 5 false", "agent 5 true",
		"agent 5 false"}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("records = %v, want %v", got, want)
	}
}

func TestSandboxRecordIncludesPoolWhenSet(t *testing.T) {
	created := metav1.NewTime(time.Date(2026, 12, 8, 1, 2, 3, 0, time.UTC))
	base := &api.Sandbox{
		ObjectMeta: metav1.ObjectMeta{Name: "flex-box", UID: types.UID("box-uid"), Generation: 2, CreationTimestamp: created},
		Spec:       api.SandboxSpec{Type: api.SandboxContainer, Pool: "flex-site-a"},
		Status: api.SandboxConfigurationStatus{Conditions: []metav1.Condition{
			{Type: "Ready", Status: metav1.ConditionTrue, ObservedGeneration: 2},
		}},
	}
	encoded, err := json.Marshal(SandboxRecordOf(base))
	if err != nil {
		t.Fatal(err)
	}
	want := `{"name":"flex-box","uid":"box-uid","type":"container","pool":"flex-site-a","generation":2,"ready":"True","created":"2026-12-08T01:02:03Z"}`
	if string(encoded) != want {
		t.Fatalf("record = %s\nwant     %s", encoded, want)
	}
	noPool := base.DeepCopy()
	noPool.Spec.Pool = ""
	encoded, err = json.Marshal(SandboxRecordOf(noPool))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(encoded), `"pool"`) {
		t.Fatalf("empty pool should be omitted from JSON: %s", encoded)
	}
}
