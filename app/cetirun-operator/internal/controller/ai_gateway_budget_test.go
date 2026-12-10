// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	cetirunv1alpha1 "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/aigateway"
)

// budgetEvents drains the recorder and returns the Events about the budget.
func budgetEvents(r *AgentReconciler) []string {
	var found []string
	for events := r.EventRecorder.(*record.FakeRecorder).Events; len(events) > 0; {
		if event := <-events; strings.Contains(event, " AIGatewayBudget") {
			found = append(found, event)
		}
	}
	return found
}

func TestReconcileAIGatewayReportsASpentBudget(t *testing.T) {
	agent := aiGatewayTestAgent(testAIGatewayTeam)
	r, _, gateway := aiGatewayTestReconciler(t, agent, aiGatewayNamespace())
	ctx := context.Background()
	condition := func() *metav1.Condition {
		return apimeta.FindStatusCondition(agent.Status.Conditions, cetirunv1alpha1.ConditionAIGatewayBudgetAvailable)
	}
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	if c := condition(); c == nil || c.Status != metav1.ConditionTrue || c.Reason != aiGatewayReasonWithinBudget {
		t.Fatalf("a new key below its budget: %+v", c)
	}
	if events := budgetEvents(r); len(events) != 0 {
		t.Fatalf("a budget with room needs no Event: %q", events)
	}

	key := gateway.keys[aigateway.Token(gateway.generated[0].Key)]
	reset := time.Date(2027, time.January, 1, 0, 0, 0, 0, time.UTC)
	key.Spend, key.BudgetResetAt = ptr.To(*key.MaxBudget+0.02), &reset
	for range 2 {
		if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
			t.Fatal(err)
		}
	}
	c := condition()
	if c == nil || c.Status != metav1.ConditionFalse || c.Reason != aiGatewayReasonBudgetExceeded {
		t.Fatalf("a spent budget: %+v", c)
	}
	for _, want := range []string{"The Agent has spent 10.02 USD of its 10.00 USD budget this month.",
		"until the budget resets on 2027-01-01 00:00 UTC.", "Retrying or restarting the Agent does not help",
		"a CetiRun administrator can raise the budget sooner", "not by a model provider"} {
		if !strings.Contains(c.Message, want) {
			t.Fatalf("the message %q does not say %q", c.Message, want)
		}
	}
	// The Gateway refuses the key without a block: the key stays ready.
	if ready := apimeta.FindStatusCondition(agent.Status.Conditions, cetirunv1alpha1.ConditionAIGatewayReady); ready == nil ||
		ready.Status != metav1.ConditionTrue || agent.Status.AIGateway.Blocked {
		t.Fatalf("a spent budget is not a block of the key: %+v", ready)
	}
	if events := budgetEvents(r); len(events) != 1 || !strings.HasPrefix(events[0], "Warning AIGatewayBudgetExceeded The Agent has spent") {
		t.Fatalf("a spent budget gets one Warning Event: %q", events)
	}

	// The next period starts with no spend.
	key.Spend = ptr.To(0.0)
	if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
		t.Fatal(err)
	}
	if c := condition(); c.Status != metav1.ConditionTrue || c.Reason != aiGatewayReasonWithinBudget {
		t.Fatalf("after the reset: %+v", c)
	}
	if events := budgetEvents(r); len(events) != 1 || !strings.HasPrefix(events[0], "Normal AIGatewayBudgetAvailable ") {
		t.Fatalf("the reset gets one Event: %q", events)
	}
}

func TestReconcileAIGatewayWithholdsTheBudgetWhileTheKeyIsRefusedForAnotherReason(t *testing.T) {
	for name, test := range map[string]struct {
		refuse func(*cetirunv1alpha1.Agent, *aigateway.Key, func())
		reason string
	}{
		"record lost":         {func(_ *cetirunv1alpha1.Agent, _ *aigateway.Key, lose func()) { lose() }, aiGatewayReasonKeyRecordLost},
		"administrator block": {func(_ *cetirunv1alpha1.Agent, key *aigateway.Key, _ func()) { key.Blocked = true }, aiGatewayReasonKeyBlocked},
		"suspension":          {func(agent *cetirunv1alpha1.Agent, _ *aigateway.Key, _ func()) { agent.Spec.Suspended = true }, aiGatewayReasonSuspended},
	} {
		t.Run(name, func(t *testing.T) {
			agent := aiGatewayTestAgent(testAIGatewayTeam)
			r, _, gateway := aiGatewayTestReconciler(t, agent, aiGatewayNamespace())
			ctx := context.Background()
			if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
				t.Fatal(err)
			}
			token := aigateway.Token(gateway.generated[0].Key)
			key := gateway.keys[token]
			key.Spend = ptr.To(*key.MaxBudget + 1)
			if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
				t.Fatal(err)
			}
			budgetEvents(r)
			test.refuse(agent, key, func() { delete(gateway.keys, token) })
			// A lost record and a block outside CetiRun stop the pass with an error.
			_ = r.reconcileAIGateway(ctx, agent, true)
			c := apimeta.FindStatusCondition(agent.Status.Conditions, cetirunv1alpha1.ConditionAIGatewayBudgetAvailable)
			if c == nil || c.Status != metav1.ConditionUnknown || c.Reason != test.reason || strings.Contains(c.Message, "has spent") {
				t.Fatalf("the refused key keeps the budget verdict: %+v", c)
			}
			if events := budgetEvents(r); len(events) != 0 {
				t.Fatalf("no Event says that the budget is available again: %q", events)
			}
			if agent.Status.AIGateway.SpendUSD != "11" || agent.Status.AIGateway.BudgetUSD != "10" {
				t.Fatalf("the last spend stays for diagnosis: %+v", agent.Status.AIGateway)
			}
		})
	}
}

func TestSuspensionWithholdsTheBudgetVerdictOfARefusedKey(t *testing.T) {
	// The controller suspends a built-in Agent in suspendRegistryBuiltin, which
	// blocks the key and returns before reconcileAIGateway reads the budget.
	for name, test := range map[string]struct {
		refuse                func(*aigateway.Key, func())
		reason, resumedReason string
		resumedStatus         metav1.ConditionStatus
	}{
		"operator block": {func(*aigateway.Key, func()) {}, aiGatewayReasonSuspended,
			aiGatewayReasonBudgetExceeded, metav1.ConditionFalse},
		"administrator block": {func(key *aigateway.Key, _ func()) { key.Blocked = true }, aiGatewayReasonKeyBlocked,
			aiGatewayReasonKeyBlocked, metav1.ConditionUnknown},
		"record lost": {func(_ *aigateway.Key, lose func()) { lose() }, aiGatewayReasonKeyRecordLost,
			aiGatewayReasonKeyRecordLost, metav1.ConditionUnknown},
	} {
		t.Run(name, func(t *testing.T) {
			ctx := context.Background()
			r, agent, gateway := legacyGatewayFixture(t)
			agent.Spec.Agent.Type = cetirunv1alpha1.AgentTypeHermes
			if err := r.Update(ctx, agent); err != nil {
				t.Fatal(err)
			}
			r.HelmClient = &chartHelm{}
			if err := r.Create(ctx, &appsv1.StatefulSet{
				ObjectMeta: metav1.ObjectMeta{Name: instanceServiceName(agent.Name), Namespace: instanceNamespace(agent.Name), Generation: 1},
				Spec:       appsv1.StatefulSetSpec{Replicas: ptr.To[int32](1)},
				Status:     appsv1.StatefulSetStatus{ReadyReplicas: 1, UpdatedReplicas: 1, ObservedGeneration: 1},
			}); err != nil {
				t.Fatal(err)
			}
			req := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
			current := func() *cetirunv1alpha1.Agent {
				t.Helper()
				value := &cetirunv1alpha1.Agent{}
				if err := r.Get(ctx, req.NamespacedName, value); err != nil {
					t.Fatal(err)
				}
				return value
			}
			budget := func() *metav1.Condition {
				return apimeta.FindStatusCondition(current().Status.Conditions, cetirunv1alpha1.ConditionAIGatewayBudgetAvailable)
			}
			for range 4 {
				if _, err := r.Reconcile(ctx, req); err != nil {
					t.Fatal(err)
				}
				if current().Status.Phase == cetirunv1alpha1.PhaseReady {
					break
				}
			}
			if current().Status.Phase != cetirunv1alpha1.PhaseReady || len(gateway.generated) != 1 {
				t.Fatal("the fixture did not reach Ready with a key")
			}
			// The key spends its budget, and its next verification is due.
			token := aigateway.Token(gateway.generated[0].Key)
			key := gateway.keys[token]
			key.Spend = ptr.To(*key.MaxBudget + 1)
			stale := current()
			stale.Status.AIGateway.LastVerifiedTime = &metav1.Time{Time: time.Now().Add(-11 * time.Minute)}
			if err := r.Status().Update(ctx, stale); err != nil {
				t.Fatal(err)
			}
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatal(err)
			}
			if c := budget(); c == nil || c.Status != metav1.ConditionFalse || c.Reason != aiGatewayReasonBudgetExceeded {
				t.Fatalf("a spent budget before the suspension: %+v", c)
			}
			spend := current().Status.AIGateway.SpendUSD
			budgetEvents(r)

			test.refuse(key, func() { delete(gateway.keys, token) })
			suspended := current()
			suspended.Spec.Suspended = true
			suspended.Generation++
			if err := r.Update(ctx, suspended); err != nil {
				t.Fatal(err)
			}
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatal(err)
			}
			if current().Status.Phase != cetirunv1alpha1.PhaseSuspended {
				t.Fatalf("the Agent was not suspended: %s", current().Status.Phase)
			}
			c := budget()
			if c == nil || c.Status != metav1.ConditionUnknown || c.Reason != test.reason || strings.Contains(c.Message, "has spent") {
				t.Fatalf("the suspension kept the budget verdict: %+v", c)
			}
			if got := current().Status.AIGateway.SpendUSD; got != spend {
				t.Fatalf("the last spend %q became %q", spend, got)
			}
			if events := budgetEvents(r); len(events) != 0 {
				t.Fatalf("the suspension recorded budget Events: %q", events)
			}

			resumed := current()
			resumed.Spec.Suspended = false
			resumed.Generation++
			if err := r.Update(ctx, resumed); err != nil {
				t.Fatal(err)
			}
			for range 3 {
				_, _ = r.Reconcile(ctx, req)
			}
			if c := budget(); c == nil || c.Status != test.resumedStatus || c.Reason != test.resumedReason {
				t.Fatalf("after the resume: %+v", c)
			}
			for _, event := range budgetEvents(r) {
				if strings.Contains(event, "AIGatewayBudgetAvailable") {
					t.Fatalf("a recovery Event without a recovery: %q", event)
				}
			}
		})
	}
}

func TestPolicyHoldsWithholdTheBudgetVerdictOfARefusedKey(t *testing.T) {
	// A policy denial, reprojection, dependency outage, or migration blocks the
	// key in beginAIGatewayPolicyHold, without a reconciliation of the key.
	for name, test := range map[string]struct {
		refuse          func(*aigateway.Key, func())
		denied, failure bool
		reason          string
	}{
		"operator block":                  {func(*aigateway.Key, func()) {}, false, false, aiGatewayReasonPolicyReprojection},
		"record lost":                     {func(_ *aigateway.Key, lose func()) { lose() }, false, true, aiGatewayReasonKeyRecordLost},
		"administrator block":             {func(key *aigateway.Key, _ func()) { key.Blocked = true }, false, true, aiGatewayReasonKeyBlocked},
		"administrator block in a denial": {func(key *aigateway.Key, _ func()) { key.Blocked = true }, true, false, aiGatewayReasonKeyBlocked},
	} {
		t.Run(name, func(t *testing.T) {
			agent := aiGatewayTestAgent(testAIGatewayTeam)
			r, kube, gateway := aiGatewayTestReconciler(t, agent, aiGatewayNamespace())
			ctx := context.Background()
			if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
				t.Fatal(err)
			}
			token := aigateway.Token(gateway.generated[0].Key)
			key := gateway.keys[token]
			key.Spend = ptr.To(*key.MaxBudget + 1)
			if err := r.reconcileAIGateway(ctx, agent, true); err != nil {
				t.Fatal(err)
			}
			if err := r.updateStatus(ctx, agent); err != nil {
				t.Fatal(err)
			}
			budgetEvents(r)

			test.refuse(key, func() { delete(gateway.keys, token) })
			if err := r.beginAIGatewayPolicyHold(ctx, agent, test.denied); (err != nil) != test.failure {
				t.Fatalf("hold error = %v", err)
			}
			persisted := &cetirunv1alpha1.Agent{}
			if err := kube.Get(ctx, client.ObjectKeyFromObject(agent), persisted); err != nil {
				t.Fatal(err)
			}
			c := apimeta.FindStatusCondition(persisted.Status.Conditions, cetirunv1alpha1.ConditionAIGatewayBudgetAvailable)
			if c == nil || c.Status != metav1.ConditionUnknown || c.Reason != test.reason || strings.Contains(c.Message, "has spent") {
				t.Fatalf("the hold kept the budget verdict: %+v", c)
			}
			if persisted.Status.AIGateway.SpendUSD != "11" || persisted.Status.AIGateway.BudgetUSD != "10" {
				t.Fatalf("the last spend stays for diagnosis: %+v", persisted.Status.AIGateway)
			}
			if events := budgetEvents(r); len(events) != 0 {
				t.Fatalf("the hold recorded budget Events: %q", events)
			}
		})
	}
}

func TestReportAIGatewayBudgetReadsTheGatewaysNumbers(t *testing.T) {
	for name, test := range map[string]struct {
		budget, spend, duration string
		status                  metav1.ConditionStatus
		reason, message         string
	}{
		"no budget":           {"", "3", "", metav1.ConditionTrue, aiGatewayReasonNoBudget, "The AI Gateway key has no budget."},
		"no spend":            {"50", "", "1mo", metav1.ConditionTrue, aiGatewayReasonWithinBudget, "below the budget"},
		"spend below":         {"50", "49.99", "1mo", metav1.ConditionTrue, aiGatewayReasonWithinBudget, "below the budget"},
		"spend at the budget": {"50", "50", "1mo", metav1.ConditionFalse, aiGatewayReasonBudgetExceeded, "has spent 50.00 USD of its 50.00 USD budget this month. The AI Gateway refuses its model requests until the budget resets."},
		"another period":      {"25", "30", "7d", metav1.ConditionFalse, aiGatewayReasonBudgetExceeded, "has spent 30.00 USD of its 25.00 USD budget this period."},
		"under a cent":        {"0.0001", "0.000532712", "", metav1.ConditionFalse, aiGatewayReasonBudgetExceeded, "has spent 0.00053 USD of its 0.0001 USD budget."},
		"no exponent":         {"0.00001", "0.000012", "", metav1.ConditionFalse, aiGatewayReasonBudgetExceeded, "has spent 0.000012 USD of its 0.00001 USD budget."},
		"a residue":           {"0", "0.000000000000007105427357601002", "", metav1.ConditionFalse, aiGatewayReasonBudgetExceeded, "has spent 0.00 USD of its 0.00 USD budget."},
	} {
		t.Run(name, func(t *testing.T) {
			r := &AgentReconciler{EventRecorder: record.NewFakeRecorder(10)}
			agent := &cetirunv1alpha1.Agent{Status: cetirunv1alpha1.AgentStatus{AIGateway: &cetirunv1alpha1.AIGatewayStatus{
				BudgetUSD: test.budget, SpendUSD: test.spend, BudgetDuration: test.duration,
			}}}
			r.reportAIGatewayBudget(agent)
			c := apimeta.FindStatusCondition(agent.Status.Conditions, cetirunv1alpha1.ConditionAIGatewayBudgetAvailable)
			if c == nil || c.Status != test.status || c.Reason != test.reason || !strings.Contains(c.Message, test.message) {
				t.Fatalf("condition = %+v, want %s/%s with %q", c, test.status, test.reason, test.message)
			}
			if events := budgetEvents(r); len(events) != map[metav1.ConditionStatus]int{metav1.ConditionTrue: 0, metav1.ConditionFalse: 1}[test.status] {
				t.Fatalf("events = %q", events)
			}
		})
	}
}
