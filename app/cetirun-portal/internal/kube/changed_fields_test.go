// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"errors"
	"reflect"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestChangedFieldsNamesTheTopLevelFieldsThatDiffer(t *testing.T) {
	before := api.TeamSpec{AgentPolicyRef: "standard", SandboxRefs: []string{"kata"}, Skills: []string{"one"}}
	after := *before.DeepCopy()
	after.SandboxRefs = []string{"kata", "gvisor"}
	after.Skills = nil
	after.DefaultSandboxRef = "kata"
	if got := ChangedFields(before, after); !reflect.DeepEqual(got, []string{"defaultSandboxRef", "sandboxRefs", "skills"}) {
		t.Fatalf("ChangedFields = %v", got)
	}
	if got := ChangedFields(before, before); got == nil || len(got) != 0 {
		t.Fatalf("ChangedFields of equal specs = %#v", got)
	}
	// The fields that a new object sets.
	if got := ChangedFields(api.TeamSpec{}, before); !reflect.DeepEqual(got, []string{"agentPolicyRef", "sandboxRefs", "skills"}) {
		t.Fatalf("ChangedFields of a new spec = %v", got)
	}
	// A quantity in another notation is the same value.
	var small, same api.SandboxSpec
	small.Storage.Home.Size = resource.MustParse("1024Mi")
	same.Storage.Home.Size = resource.MustParse("1Gi")
	if got := ChangedFields(small, same); len(got) != 0 {
		t.Fatalf("ChangedFields of equal quantities = %v", got)
	}
}

func TestUpdateSpecChangesReportsTheFieldsOfTheWrite(t *testing.T) {
	ctx := context.Background()
	team := &api.Team{ObjectMeta: metav1.ObjectMeta{Name: "aks", UID: "team-uid"},
		Spec: api.TeamSpec{AgentPolicyRef: "standard", SandboxRefs: []string{"kata"}, DefaultSandboxRef: "kata"}}
	c := NewClient(newFakeClient(team))
	current, err := c.GetTeam(ctx, team.Name)
	if err != nil {
		t.Fatal(err)
	}
	desired := *current.Spec.DeepCopy()
	desired.MemberContext.Role = "Reviewer"
	desired.Skills = []string{"npm:@scope/skill"}
	// A stale version writes nothing and names no field.
	if _, changes, err := c.UpdateTeamSpecChanges(ctx, team.Name, desired, ConfigurationVersion{UID: current.UID, ResourceVersion: "stale"}); !errors.Is(err, ErrConfigurationChanged) || changes.Fields != nil {
		t.Fatalf("stale update: changes=%+v err=%v", changes, err)
	}
	// Without a coordination, the request writes its change itself.
	updated, changes, err := c.UpdateTeamSpecChanges(ctx, team.Name, desired, ConfigurationVersion{UID: current.UID, ResourceVersion: current.ResourceVersion})
	if err != nil || !reflect.DeepEqual(changes, SpecChanges{Fields: []string{"memberContext", "skills"}}) || updated.Spec.MemberContext.Role != "Reviewer" {
		t.Fatalf("update: changes=%+v err=%v", changes, err)
	}
	// Saved again without a change: no field.
	if _, changes, err := c.UpdateTeamSpecChanges(ctx, team.Name, desired, ConfigurationVersion{UID: updated.UID, ResourceVersion: updated.ResourceVersion}); err != nil || changes.Fields != nil {
		t.Fatalf("unchanged update: changes=%+v err=%v", changes, err)
	}

	// A write that fails after the version check still names its fields.
	box := &api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: "kata", UID: "sandbox-uid"}, Spec: api.SandboxSpec{Type: api.SandboxKata}}
	failing := NewClient(fake.NewClientBuilder().WithScheme(newScheme()).WithObjects(box).WithInterceptorFuncs(interceptor.Funcs{
		Patch: func(context.Context, client.WithWatch, client.Object, client.Patch, ...client.PatchOption) error {
			return errors.New("synthetic write failure")
		},
	}).Build())
	stored, err := failing.GetSandbox(ctx, box.Name)
	if err != nil {
		t.Fatal(err)
	}
	spec := *stored.Spec.DeepCopy()
	spec.Type = api.SandboxGVisor
	if _, changes, err := failing.UpdateSandboxSpecChanges(ctx, box.Name, spec, ConfigurationVersion{UID: stored.UID, ResourceVersion: stored.ResourceVersion}); err == nil || !reflect.DeepEqual(changes.Fields, []string{"type"}) {
		t.Fatalf("failed write: changes=%+v err=%v", changes, err)
	}
}
