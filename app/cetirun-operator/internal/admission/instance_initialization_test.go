// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"context"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	admissionv1 "k8s.io/api/admission/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
)

func TestInitializationMarkerAdmission(t *testing.T) {
	for _, tc := range []struct {
		name, username, before, after string
		create, finalizer, allowed    bool
	}{
		{name: "portal create", username: "system:serviceaccount:test:portal", after: "true", create: true, finalizer: true, allowed: true},
		{name: "member create", username: "member", after: "true", create: true, finalizer: true},
		{name: "invalid value", username: "administrator", after: "false", create: true, finalizer: true},
		{name: "missing finalizer", username: "administrator", after: "true", create: true},
		{name: "add to existing", username: "administrator", after: "true", finalizer: true},
		{name: "change marker", username: "administrator", before: "true", after: "false", finalizer: true},
		{name: "preserve marker", username: "member", before: "true", after: "true", finalizer: true, allowed: true},
		{name: "portal completion", username: "system:serviceaccount:test:portal", before: "true", finalizer: true, allowed: true},
		{name: "controller completion", username: testController, before: "true", finalizer: true, allowed: true},
		{name: "member completion", username: "member", before: "true", finalizer: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFixture(t)
			agent := &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: "example", Annotations: map[string]string{}},
				Spec: api.AgentSpec{Agent: api.HarnessSpec{Type: api.AgentTypeHermes}, User: api.UserSpec{Alias: "example"}}}
			if tc.finalizer {
				agent.Finalizers = []string{api.Finalizer}
				if tc.create {
					agent.Finalizers = append(agent.Finalizers, api.FinalizerInitializationWriter)
				}
			}
			var previous *api.Agent
			if !tc.create {
				previous = agent.DeepCopy()
				if tc.before != "" {
					previous.Annotations[api.AnnotationInitializationPending] = tc.before
				}
			}
			if tc.after != "" {
				agent.Annotations[api.AnnotationInitializationPending] = tc.after
			}
			if !tc.create && tc.before == "true" && tc.after == "" {
				previous.Annotations[api.AnnotationInitializationWritesDrained] = "true"
				agent.Annotations[api.AnnotationInitializationWritesDrained] = "true"
			}
			var request admission.Request
			if tc.create {
				request = requestFor(t, admissionv1.Create, agent, nil, tc.username)
			} else {
				request = requestFor(t, admissionv1.Update, agent, previous, tc.username)
			}
			requireResponse(t, f.handler.DefaultAgent(context.Background(), request), tc.allowed, "")
			requireResponse(t, f.handler.Validate(context.Background(), request), tc.allowed, "")
		})
	}
}

func TestInitializationCompletionDoesNotRequireAvailablePolicy(t *testing.T) {
	f := newFixture(t)
	old := f.agent.DeepCopy()
	old.Annotations[api.AnnotationInitializationPending] = "true"
	old.Annotations[api.AnnotationInitializationWritesDrained] = "true"
	current := old.DeepCopy()
	delete(current.Annotations, api.AnnotationInitializationPending)
	// This Agent has no authorization snapshot. Completion changes only the
	// initialization marker; normal reconciliation still enforces its policy.
	request := requestFor(t, admissionv1.Update, current, old, testController)
	requireResponse(t, f.handler.Validate(context.Background(), request), true, "initialization completion")
	current.Spec.Team = "different-team"
	request = requestFor(t, admissionv1.Update, current, old, testController)
	requireResponse(t, f.handler.Validate(context.Background(), request), false, "")
}
