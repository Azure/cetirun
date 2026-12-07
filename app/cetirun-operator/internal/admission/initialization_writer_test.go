// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"context"
	"slices"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	admissionv1 "k8s.io/api/admission/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
)

const initializationWriterPortal = "system:serviceaccount:test:portal"

func initializationWriterTestAgent() *api.Agent {
	return &api.Agent{
		ObjectMeta: metav1.ObjectMeta{
			Name: "initializing-agent", UID: "initializing-agent-uid", ResourceVersion: "1",
			Finalizers: []string{api.Finalizer, api.FinalizerInitializationWriter, "example.com/retained"},
			Annotations: map[string]string{
				api.AnnotationInitializationPending: "true",
				"example.com/note":                  "preserve",
			},
			OwnerReferences: []metav1.OwnerReference{{
				APIVersion: api.GroupVersion.String(), Kind: "Team", Name: "example-team", UID: "example-team-uid",
			}},
		},
		Spec: api.AgentSpec{Agent: api.HarnessSpec{Type: api.AgentTypeHermes}, User: api.UserSpec{Alias: "example"}},
	}
}

func acknowledgeInitializationWriter(agent *api.Agent) {
	agent.Finalizers = slices.DeleteFunc(agent.Finalizers, func(value string) bool {
		return value == api.FinalizerInitializationWriter
	})
	agent.Annotations[api.AnnotationInitializationWritesDrained] = "true"
}

func requireInitializationWriterAdmission(t *testing.T, handler *Handler, request admission.Request, allowed bool) {
	t.Helper()
	t.Run("default", func(t *testing.T) {
		response := handler.DefaultAgent(context.Background(), request)
		requireResponse(t, response, allowed, "")
		if allowed && len(response.Patches) != 0 {
			t.Fatalf("initialization metadata must not acquire unrelated defaults: %#v", response.Patches)
		}
	})
	t.Run("validate", func(t *testing.T) {
		requireResponse(t, handler.Validate(context.Background(), request), allowed, "")
	})
}

func TestInitializationWriterCreate(t *testing.T) {
	for _, tc := range []struct {
		name     string
		username string
		groups   []string
		change   func(*api.Agent)
		allowed  bool
	}{
		{name: "administrator", username: "administrator", allowed: true},
		{name: "Portal administrator", username: initializationWriterPortal, allowed: true},
		{name: "administrator group", username: "group-administrator", groups: []string{"policy-test-admins"}, allowed: true},
		{name: "member", username: "member"},
		{name: "controller", username: testController},
		{name: "anonymous", username: "system:anonymous"},
		{name: "empty identity"},
		{name: "unauthenticated administrator", username: "administrator", groups: []string{"system:unauthenticated"}},
		{name: "missing cleanup finalizer", username: "administrator", change: func(a *api.Agent) {
			a.Finalizers = []string{api.FinalizerInitializationWriter}
		}},
		{name: "missing writer finalizer", username: "administrator", change: func(a *api.Agent) {
			a.Finalizers = []string{api.Finalizer}
		}},
		{name: "writer without pending marker", username: "administrator", change: func(a *api.Agent) {
			delete(a.Annotations, api.AnnotationInitializationPending)
		}},
		{name: "false pending marker", username: "administrator", change: func(a *api.Agent) {
			a.Annotations[api.AnnotationInitializationPending] = "false"
		}},
		{name: "empty pending marker", username: "administrator", change: func(a *api.Agent) {
			a.Annotations[api.AnnotationInitializationPending] = ""
		}},
		{name: "forged drained receipt", username: initializationWriterPortal, change: func(a *api.Agent) {
			a.Annotations[api.AnnotationInitializationWritesDrained] = "true"
		}},
		{name: "false drained receipt", username: "administrator", change: func(a *api.Agent) {
			a.Annotations[api.AnnotationInitializationWritesDrained] = "false"
		}},
		{name: "empty drained receipt", username: "administrator", change: func(a *api.Agent) {
			a.Annotations[api.AnnotationInitializationWritesDrained] = ""
		}},
		{name: "drained receipt without pending or writer", username: "administrator", change: func(a *api.Agent) {
			delete(a.Annotations, api.AnnotationInitializationPending)
			acknowledgeInitializationWriter(a)
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFixture(t)
			agent := initializationWriterTestAgent()
			agent.UID, agent.ResourceVersion = "", ""
			if tc.change != nil {
				tc.change(agent)
			}
			request := requestFor(t, admissionv1.Create, agent, nil, tc.username)
			request.UserInfo.Groups = tc.groups
			requireInitializationWriterAdmission(t, f.handler, request, tc.allowed)
		})
	}
}

func TestInitializationWriterAcknowledgementAuthority(t *testing.T) {
	for _, tc := range []struct {
		name, username string
		groups         []string
		allowed        bool
	}{
		{name: "administrator", username: "administrator", allowed: true},
		{name: "Portal administrator", username: initializationWriterPortal, allowed: true},
		{name: "administrator group", username: "group-administrator", groups: []string{"policy-test-admins"}, allowed: true},
		{name: "controller", username: testController},
		{name: "member", username: "member"},
		{name: "unlisted Portal", username: "system:serviceaccount:other:portal"},
		{name: "anonymous", username: "system:anonymous"},
		{name: "anonymous administrator group", username: "system:anonymous", groups: []string{"policy-test-admins"}},
		{name: "empty identity"},
		{name: "unauthenticated Portal", username: initializationWriterPortal, groups: []string{"system:unauthenticated"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, complete := range []bool{false, true} {
				name := "retain pending"
				if complete {
					name = "complete atomically"
				}
				t.Run(name, func(t *testing.T) {
					f := newFixture(t)
					old := initializationWriterTestAgent()
					current := old.DeepCopy()
					acknowledgeInitializationWriter(current)
					if complete {
						delete(current.Annotations, api.AnnotationInitializationPending)
					}
					request := requestFor(t, admissionv1.Update, current, old, tc.username)
					request.UserInfo.Groups = tc.groups
					requireInitializationWriterAdmission(t, f.handler, request, tc.allowed)
				})
			}
		})
	}
}

func TestInitializationWriterTransitions(t *testing.T) {
	for _, tc := range []struct {
		name    string
		before  func(*api.Agent)
		change  func(*api.Agent)
		allowed bool
	}{
		{name: "registration after create", before: func(a *api.Agent) {
			a.Finalizers = []string{api.Finalizer, "example.com/retained"}
		}, change: func(a *api.Agent) {
			a.Finalizers = append(a.Finalizers, api.FinalizerInitializationWriter)
		}},
		{name: "registration on noninitializing record", before: func(a *api.Agent) {
			a.Finalizers = []string{api.Finalizer}
			delete(a.Annotations, api.AnnotationInitializationPending)
		}, change: func(a *api.Agent) {
			a.Finalizers = append(a.Finalizers, api.FinalizerInitializationWriter)
		}},
		{name: "premature pending removal", change: func(a *api.Agent) {
			delete(a.Annotations, api.AnnotationInitializationPending)
		}},
		{name: "writer removal without receipt", change: func(a *api.Agent) {
			a.Finalizers = []string{api.Finalizer, "example.com/retained"}
		}},
		{name: "pending and writer removal without receipt", change: func(a *api.Agent) {
			a.Finalizers = []string{api.Finalizer, "example.com/retained"}
			delete(a.Annotations, api.AnnotationInitializationPending)
		}},
		{name: "receipt without writer removal", change: func(a *api.Agent) {
			a.Annotations[api.AnnotationInitializationWritesDrained] = "true"
		}},
		{name: "false drained value", change: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			a.Annotations[api.AnnotationInitializationWritesDrained] = "false"
		}},
		{name: "empty drained value", change: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			a.Annotations[api.AnnotationInitializationWritesDrained] = ""
		}},
		{name: "noncanonical drained value", change: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			a.Annotations[api.AnnotationInitializationWritesDrained] = "True"
		}},
		{name: "acknowledgement without old pending", before: func(a *api.Agent) {
			delete(a.Annotations, api.AnnotationInitializationPending)
		}, change: acknowledgeInitializationWriter},
		{name: "acknowledgement with false old pending", before: func(a *api.Agent) {
			a.Annotations[api.AnnotationInitializationPending] = "false"
		}, change: acknowledgeInitializationWriter},
		{name: "writer removal with preexisting receipt", before: func(a *api.Agent) {
			a.Annotations[api.AnnotationInitializationWritesDrained] = "true"
		}, change: acknowledgeInitializationWriter},
		{name: "cannot replace malformed old receipt", before: func(a *api.Agent) {
			a.Annotations[api.AnnotationInitializationWritesDrained] = "false"
		}, change: acknowledgeInitializationWriter},
		{name: "acknowledgement changes pending value", change: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			a.Annotations[api.AnnotationInitializationPending] = "false"
		}},
		{name: "deleting acknowledgement retains pending", before: func(a *api.Agent) {
			now := metav1.Now()
			a.DeletionTimestamp = &now
		}, change: acknowledgeInitializationWriter, allowed: true},
		{name: "deleting acknowledgement cannot complete", before: func(a *api.Agent) {
			now := metav1.Now()
			a.DeletionTimestamp = &now
		}, change: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			delete(a.Annotations, api.AnnotationInitializationPending)
		}},
		{name: "completion without writer or drained receipt", before: func(a *api.Agent) {
			a.Finalizers = []string{api.Finalizer}
		}, change: func(a *api.Agent) {
			delete(a.Annotations, api.AnnotationInitializationPending)
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFixture(t)
			old := initializationWriterTestAgent()
			if tc.before != nil {
				tc.before(old)
			}
			current := old.DeepCopy()
			tc.change(current)
			request := requestFor(t, admissionv1.Update, current, old, initializationWriterPortal)
			requireInitializationWriterAdmission(t, f.handler, request, tc.allowed)
		})
	}
}

func TestInitializationWriterAcknowledgementIsMetadataOnly(t *testing.T) {
	for _, tc := range []struct {
		name    string
		change  func(*api.Agent)
		allowed bool
	}{
		{name: "only acknowledgement", allowed: true},
		{name: "managed fields bookkeeping", allowed: true, change: func(a *api.Agent) {
			a.ManagedFields = []metav1.ManagedFieldsEntry{{
				Manager: "portal", Operation: metav1.ManagedFieldsOperationUpdate, APIVersion: api.GroupVersion.String(),
			}}
		}},
		{name: "spec change", change: func(a *api.Agent) { a.Spec.User.Alias = "another-user" }},
		{name: "suspension change", change: func(a *api.Agent) { a.Spec.Suspended = true }},
		{name: "owner mutation", change: func(a *api.Agent) { a.OwnerReferences[0].UID = "other-owner-uid" }},
		{name: "owner removal", change: func(a *api.Agent) { a.OwnerReferences = nil }},
		{name: "owner addition", change: func(a *api.Agent) {
			a.OwnerReferences = append(a.OwnerReferences, metav1.OwnerReference{
				APIVersion: api.GroupVersion.String(), Kind: "Team", Name: "other-team", UID: "other-team-uid",
			})
		}},
		{name: "status mutation", change: func(a *api.Agent) { a.Status.Phase = api.PhaseReady }},
		{name: "label mutation", change: func(a *api.Agent) { a.Labels = map[string]string{"example.com/note": "changed"} }},
		{name: "unrelated annotation change", change: func(a *api.Agent) { a.Annotations["example.com/note"] = "changed" }},
		{name: "unrelated annotation removal", change: func(a *api.Agent) { delete(a.Annotations, "example.com/note") }},
		{name: "cleanup finalizer removal", change: func(a *api.Agent) { a.Finalizers = []string{"example.com/retained"} }},
		{name: "unrelated finalizer removal", change: func(a *api.Agent) { a.Finalizers = []string{api.Finalizer} }},
		{name: "unrelated finalizer addition", change: func(a *api.Agent) {
			a.Finalizers = append(a.Finalizers, "example.com/new")
		}},
		{name: "remaining finalizer reordering", change: func(a *api.Agent) { slices.Reverse(a.Finalizers) }},
		{name: "generation mutation", change: func(a *api.Agent) { a.Generation++ }},
		{name: "deletion timestamp mutation", change: func(a *api.Agent) {
			now := metav1.Now()
			a.DeletionTimestamp = &now
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFixture(t)
			old := initializationWriterTestAgent()
			current := old.DeepCopy()
			acknowledgeInitializationWriter(current)
			if tc.change != nil {
				tc.change(current)
			}
			request := requestFor(t, admissionv1.Update, current, old, initializationWriterPortal)
			requireInitializationWriterAdmission(t, f.handler, request, tc.allowed)
		})
	}
}

func TestInitializationWriterAcknowledgementPreservesUnknownFields(t *testing.T) {
	for _, section := range []string{"spec", "status", "metadata", "futureTopLevel"} {
		for _, change := range []string{"unchanged", "added", "modified", "removed"} {
			t.Run(section+"/"+change, func(t *testing.T) {
				f := newFixture(t)
				f.handler.config.ValidationMode = ValidationCompatible
				old := initializationWriterTestAgent()
				current := old.DeepCopy()
				acknowledgeInitializationWriter(current)
				request := requestFor(t, admissionv1.Update, current, old, initializationWriterPortal)
				if change != "added" {
					addUnknownField(t, &request.OldObject, section, "futureInitializationField", "original")
				}
				if change != "removed" {
					value := "original"
					if change == "modified" {
						value = "changed"
					}
					addUnknownField(t, &request.Object, section, "futureInitializationField", value)
				}
				requireInitializationWriterAdmission(t, f.handler, request, change == "unchanged")
			})
		}
	}
}

func TestInitializationWriterReceiptIsImmutable(t *testing.T) {
	for _, pending := range []bool{false, true} {
		for _, tc := range []struct {
			name    string
			change  func(*api.Agent)
			allowed bool
		}{
			{name: "preserved", allowed: true},
			{name: "removed", change: func(a *api.Agent) { delete(a.Annotations, api.AnnotationInitializationWritesDrained) }},
			{name: "changed", change: func(a *api.Agent) { a.Annotations[api.AnnotationInitializationWritesDrained] = "false" }},
			{name: "emptied", change: func(a *api.Agent) { a.Annotations[api.AnnotationInitializationWritesDrained] = "" }},
			{name: "writer registered again", change: func(a *api.Agent) {
				a.Finalizers = append(a.Finalizers, api.FinalizerInitializationWriter)
			}},
		} {
			name := "completed/"
			if pending {
				name = "pending/"
			}
			t.Run(name+tc.name, func(t *testing.T) {
				f := newFixture(t)
				old := initializationWriterTestAgent()
				acknowledgeInitializationWriter(old)
				if !pending {
					delete(old.Annotations, api.AnnotationInitializationPending)
				}
				current := old.DeepCopy()
				if tc.change != nil {
					tc.change(current)
				}
				request := requestFor(t, admissionv1.Update, current, old, initializationWriterPortal)
				requireInitializationWriterAdmission(t, f.handler, request, tc.allowed)
			})
		}
	}
}

func TestInitializationWriterAcknowledgementWithoutAvailablePolicy(t *testing.T) {
	f := newFixture(t)
	f.handler.reader = unavailableReader{}
	old := f.agent.DeepCopy()
	old.Finalizers = append(old.Finalizers, api.FinalizerInitializationWriter)
	old.Annotations[api.AnnotationInitializationPending] = "true"
	current := old.DeepCopy()
	acknowledgeInitializationWriter(current)
	request := requestFor(t, admissionv1.Update, current, old, initializationWriterPortal)
	requireInitializationWriterAdmission(t, f.handler, request, true)

	completed := current.DeepCopy()
	delete(completed.Annotations, api.AnnotationInitializationPending)
	request = requestFor(t, admissionv1.Update, completed, current, testController)
	requireInitializationWriterAdmission(t, f.handler, request, true)

	current.Spec.Suspended = true
	request = requestFor(t, admissionv1.Update, current, old, initializationWriterPortal)
	requireInitializationWriterAdmission(t, f.handler, request, false)
}

func TestInitializationWriterLegacyAdministrativeRecovery(t *testing.T) {
	for _, tc := range []struct {
		name, username string
		change         func(*api.Agent)
		allowed        bool
	}{
		{name: "administrator preserves pending and finalizers", username: "administrator", allowed: true},
		{name: "Portal preserves pending and finalizers", username: initializationWriterPortal, allowed: true},
		{name: "controller cannot recover", username: testController},
		{name: "member cannot recover", username: "member"},
		{name: "anonymous cannot recover", username: "system:anonymous"},
		{name: "cannot combine completion", username: "administrator", change: func(a *api.Agent) {
			delete(a.Annotations, api.AnnotationInitializationPending)
		}},
		{name: "cannot remove cleanup finalizer", username: "administrator", change: func(a *api.Agent) {
			a.Finalizers = []string{"example.com/retained"}
		}},
		{name: "cannot remove other finalizer", username: "administrator", change: func(a *api.Agent) {
			a.Finalizers = []string{api.Finalizer}
		}},
		{name: "cannot add finalizer", username: "administrator", change: func(a *api.Agent) {
			a.Finalizers = append(a.Finalizers, "example.com/new")
		}},
		{name: "cannot change spec", username: "administrator", change: func(a *api.Agent) {
			a.Spec.Suspended = true
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, deleting := range []bool{false, true} {
				name := "active"
				if deleting {
					name = "deleting"
				}
				t.Run(name, func(t *testing.T) {
					f := newFixture(t)
					old := initializationWriterTestAgent()
					old.Finalizers = []string{api.Finalizer, "example.com/retained"}
					if deleting {
						now := metav1.Now()
						old.DeletionTimestamp = &now
					}
					current := old.DeepCopy()
					current.Annotations[api.AnnotationInitializationWritesDrained] = "true"
					if tc.change != nil {
						tc.change(current)
					}
					request := requestFor(t, admissionv1.Update, current, old, tc.username)
					requireInitializationWriterAdmission(t, f.handler, request, tc.allowed)
				})
			}
		})
	}
}

func TestInitializationWriterStatusCannotBypassProtocol(t *testing.T) {
	for _, username := range []string{testController, "member", "system:anonymous", initializationWriterPortal} {
		for _, tc := range []struct {
			name    string
			change  func(*api.Agent)
			allowed bool
		}{
			{name: "status only retains marker and writer", allowed: true},
			{name: "forged receipt", change: func(a *api.Agent) {
				a.Annotations[api.AnnotationInitializationWritesDrained] = "true"
			}},
			{name: "writer removal", change: func(a *api.Agent) {
				a.Finalizers = []string{api.Finalizer, "example.com/retained"}
			}},
			{name: "acknowledgement bundled with status", change: acknowledgeInitializationWriter},
			{name: "premature completion", change: func(a *api.Agent) {
				delete(a.Annotations, api.AnnotationInitializationPending)
			}},
		} {
			t.Run(username+"/"+tc.name, func(t *testing.T) {
				f := newFixture(t)
				old := initializationWriterTestAgent()
				current := old.DeepCopy()
				current.Status.Phase = api.PhasePending
				if tc.change != nil {
					tc.change(current)
				}
				request := requestFor(t, admissionv1.Update, current, old, username)
				request.SubResource = "status"
				requireResponse(t, f.handler.Validate(context.Background(), request), tc.allowed, "")
			})
		}
	}
}

func TestInitializationWriterGarbageCollectorBookkeeping(t *testing.T) {
	for _, username := range []string{
		"system:kube-controller-manager",
		"system:serviceaccount:kube-system:generic-garbage-collector",
	} {
		for _, finalizer := range []string{metav1.FinalizerDeleteDependents, metav1.FinalizerOrphanDependents} {
			for _, tc := range []struct {
				name    string
				change  func(*api.Agent)
				allowed bool
			}{
				{name: "only garbage collection finalizer", allowed: true},
				{name: "writer dropped", change: func(a *api.Agent) {
					a.Finalizers = []string{api.Finalizer}
				}},
				{name: "forged receipt retaining writer", change: func(a *api.Agent) {
					a.Annotations[api.AnnotationInitializationWritesDrained] = "true"
				}},
				{name: "forged acknowledgement", change: acknowledgeInitializationWriter},
				{name: "pending removed", change: func(a *api.Agent) {
					delete(a.Annotations, api.AnnotationInitializationPending)
				}},
			} {
				t.Run(username+"/"+finalizer+"/"+tc.name, func(t *testing.T) {
					f := newFixture(t)
					f.handler.reader = unavailableReader{}
					old := f.agent.DeepCopy()
					old.Finalizers = append(old.Finalizers, api.FinalizerInitializationWriter, finalizer)
					old.Annotations[api.AnnotationInitializationPending] = "true"
					now := metav1.Now()
					old.DeletionTimestamp = &now
					current := old.DeepCopy()
					current.Finalizers = slices.DeleteFunc(current.Finalizers, func(value string) bool {
						return value == finalizer
					})
					if tc.change != nil {
						tc.change(current)
					}
					request := requestFor(t, admissionv1.Update, current, old, username)
					requireResponse(t, f.handler.Validate(context.Background(), request), tc.allowed, "")
				})
			}
		}
	}
}

func TestInitializationWriterOrdinaryUpdatesPreserveProtocol(t *testing.T) {
	for _, tc := range []struct {
		name   string
		change func(*api.Agent)
	}{
		{name: "suspend", change: func(a *api.Agent) { a.Spec.Suspended = true }},
		{name: "restart", change: func(a *api.Agent) { a.Spec.RestartRequestID = "restart-example" }},
		{name: "label", change: func(a *api.Agent) { a.Labels = map[string]string{"example.com/note": "updated"} }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, governed := range []bool{false, true} {
				name := "legacy"
				if governed {
					name = "policy bound"
				}
				t.Run(name, func(t *testing.T) {
					f := newFixture(t)
					old := initializationWriterTestAgent()
					if governed {
						f.handler.config.TeamAssignments = []TeamAssignment{{Team: f.team.Name, Users: []string{"member"}}}
						stampFixtureAuthorization(t, f)
						old = f.agent.DeepCopy()
						old.Finalizers = append(old.Finalizers, api.FinalizerInitializationWriter)
						old.Annotations[api.AnnotationInitializationPending] = "true"
					}
					current := old.DeepCopy()
					tc.change(current)
					request := requestFor(t, admissionv1.Update, current, old, "member")
					requireInitializationWriterAdmission(t, f.handler, request, true)
				})
			}
		})
	}
}

func TestInitializationWriterStatusPreservesExistingReceipt(t *testing.T) {
	for _, change := range []string{"unchanged", "removed", "modified"} {
		t.Run(change, func(t *testing.T) {
			f := newFixture(t)
			old := initializationWriterTestAgent()
			acknowledgeInitializationWriter(old)
			current := old.DeepCopy()
			current.Status.Phase = api.PhasePending
			switch change {
			case "removed":
				delete(current.Annotations, api.AnnotationInitializationWritesDrained)
			case "modified":
				current.Annotations[api.AnnotationInitializationWritesDrained] = "false"
			}
			request := requestFor(t, admissionv1.Update, current, old, testController)
			request.SubResource = "status"
			requireResponse(t, f.handler.Validate(context.Background(), request), change == "unchanged", "")
		})
	}
}

func TestInitializationWriterControllerCleanupCannotAcknowledge(t *testing.T) {
	for _, tc := range []struct {
		name   string
		change func(*api.Agent)
	}{
		{name: "remove only writer", change: func(a *api.Agent) {
			a.Finalizers = []string{api.Finalizer, "example.com/retained"}
		}},
		{name: "remove writer and cleanup", change: func(a *api.Agent) {
			a.Finalizers = []string{"example.com/retained"}
		}},
		{name: "assert writes drained", change: acknowledgeInitializationWriter},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFixture(t)
			old := initializationWriterTestAgent()
			now := metav1.Now()
			old.DeletionTimestamp = &now
			current := old.DeepCopy()
			tc.change(current)
			request := requestFor(t, admissionv1.Update, current, old, testController)
			requireInitializationWriterAdmission(t, f.handler, request, false)
		})
	}
}
