// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"strings"
	"testing"
	"time"

	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"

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
