// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"fmt"
	"slices"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

func TestRetainedReplacementSuspensionAcknowledgement(t *testing.T) {
	for _, pending := range []bool{false, true} {
		t.Run(fmt.Sprintf("shutdown-pending=%v", pending), func(t *testing.T) {
			f := newRetainedReplacementFixture(t, api.AgentTypeHermes, api.SandboxHoldFinalizer, "example.com/cleanup")
			setRetainedReplacementSuspensionAcknowledgement(t, f, pending)
			if err := f.reconcile(t); err != nil {
				t.Fatalf("pre-bootstrap suspension acknowledgement blocked cleanup: %v", err)
			}
			current := &api.Agent{}
			if err := f.storage.Get(t.Context(), client.ObjectKeyFromObject(f.agent), current); err != nil ||
				!slices.Equal(current.Finalizers, []string{"example.com/cleanup"}) {
				t.Fatalf("cleanup did not release only its own pre-execution finalizers: %v", err)
			}
		})
	}
	t.Run("later desired generation without execution", func(t *testing.T) {
		f := newRetainedReplacementFixture(t, api.AgentTypeOpenClaw, api.SandboxHoldFinalizer)
		setRetainedReplacementSuspensionAcknowledgement(t, f, false)
		f.agent.Generation++
		f.agent.Spec.Suspended = false
		if err := f.storage.Update(t.Context(), f.agent); err != nil {
			t.Fatal(err)
		}
		if err := f.reconcile(t); err != nil {
			t.Fatalf("later desired state invalidated the persisted suspension acknowledgement: %v", err)
		}
		f.assertDeleted(t)
	})
}

func TestRetainedReplacementRejectsUnprovenObservedGeneration(t *testing.T) {
	for _, scenario := range []string{"missing-condition", "true-condition", "unknown-condition", "wrong-reason",
		"stale-condition", "future-generation", "missing-generation", "wrong-phase"} {
		t.Run(scenario, func(t *testing.T) {
			f := newRetainedReplacementFixture(t, api.AgentTypeHermes, api.SandboxHoldFinalizer)
			setRetainedReplacementSuspensionAcknowledgement(t, f, false)
			switch scenario {
			case "missing-condition":
				f.agent.Status.Conditions = f.agent.Status.Conditions[1:]
			case "true-condition":
				f.agent.Status.Conditions[0].Status = metav1.ConditionTrue
			case "unknown-condition":
				f.agent.Status.Conditions[0].Status = metav1.ConditionUnknown
			case "wrong-reason":
				f.agent.Status.Conditions[0].Reason = "RuntimeUnavailable"
			case "stale-condition":
				f.agent.Status.Conditions[0].ObservedGeneration--
			case "future-generation":
				f.agent.Status.ObservedGeneration++
				for index := range f.agent.Status.Conditions {
					f.agent.Status.Conditions[index].ObservedGeneration = f.agent.Status.ObservedGeneration
				}
			case "missing-generation":
				f.agent.Generation = 0
				if err := f.storage.Update(t.Context(), f.agent); err != nil {
					t.Fatal(err)
				}
			case "wrong-phase":
				f.agent.Status.Phase = api.PhaseProvisioning
			}
			f.saveStatus(t)
			if err := f.reconcile(t); err == nil {
				t.Fatal("an unproven observed generation was accepted as a suspension acknowledgement")
			}
			f.assertFinalizer(t)
		})
	}
}

func setRetainedReplacementSuspensionAcknowledgement(t *testing.T, f *retainedReplacementFixture, pending bool) {
	t.Helper()
	f.agent.Generation = 2
	f.agent.Spec.Suspended = true
	if err := f.storage.Update(t.Context(), f.agent); err != nil {
		t.Fatal(err)
	}
	f.agent.Status.Phase = api.PhaseSuspended
	reason := "Suspended"
	if pending {
		f.agent.Status.Phase, reason = api.PhasePending, "SuspensionPending"
	}
	f.agent.Status.ObservedGeneration = f.agent.Generation
	f.agent.Status.Policy = &api.PolicyStatus{Phase: "Denied", ObservedGeneration: f.agent.Generation}
	f.agent.Status.Conditions = nil
	for _, kind := range []string{api.ConditionReady, api.ConditionPodReady, api.ConditionSandboxReady, api.ConditionIngressReady} {
		f.agent.Status.Conditions = append(f.agent.Status.Conditions, metav1.Condition{
			Type: kind, Status: metav1.ConditionFalse, Reason: reason,
			Message: "Synthetic suspension acknowledgement", ObservedGeneration: f.agent.Generation, LastTransitionTime: metav1.Now(),
		})
	}
	f.saveStatus(t)
}
