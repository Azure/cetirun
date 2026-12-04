// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"errors"
	"reflect"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/configurationcoordination"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

// confirmingCoordination writes the update to storage and confirms it: as
// the submission of this request, or as the submission of another request
// with the same update. Or it fails without writing. With recover, the
// recovery before the update finds the same update, written by another
// request, and confirms it. With unreleased, the confirmation is followed by a
// failed release of the reservation. With unobserved, the API server accepts
// the write, and the observation of its outcome fails.
type confirmingCoordination struct {
	storage    client.Client
	confirmed  bool
	observe    bool
	recover    bool
	fail       error
	unreleased error
	unobserved error
	updates    int
}

func (c *confirmingCoordination) RecoverUpdateWithResult(ctx context.Context, _, after client.Object) (configurationcoordination.Result, error) {
	if !c.recover {
		return configurationcoordination.Result{}, nil
	}
	if err := c.storage.Update(ctx, after.DeepCopyObject().(client.Object)); err != nil {
		return configurationcoordination.Result{}, err
	}
	c.confirmed = true
	return configurationcoordination.Result{Applied: true}, c.unreleased
}

func (c *confirmingCoordination) UpdateWithResult(ctx context.Context, _, after client.Object) (configurationcoordination.Result, error) {
	c.updates++
	if c.fail != nil {
		return configurationcoordination.Result{}, c.fail
	}
	if err := c.storage.Update(ctx, after); err != nil {
		return configurationcoordination.Result{}, err
	}
	if c.unobserved != nil {
		return configurationcoordination.Result{Submitted: true}, c.unobserved
	}
	c.confirmed = true
	return configurationcoordination.Result{Applied: true, Submitted: !c.observe}, c.unreleased
}

func (c *confirmingCoordination) DeleteWithResult(ctx context.Context, before client.Object) (configurationcoordination.Result, error) {
	if c.fail != nil {
		return configurationcoordination.Result{}, c.fail
	}
	if err := c.storage.Delete(ctx, before); err != nil {
		return configurationcoordination.Result{}, err
	}
	if c.unobserved != nil {
		return configurationcoordination.Result{Submitted: true}, c.unobserved
	}
	c.confirmed = true
	return configurationcoordination.Result{Applied: true, Submitted: !c.observe}, c.unreleased
}

// Team, Sandbox and Agent Policy updates share one decision of what a
// coordinated write did. A write that the coordinator confirmed took effect,
// also when the read of the updated object or the release of its reservation
// fails afterwards, and so did a write that the API server accepted, also when
// the coordinator could not observe its outcome: the error says so, without
// fields. A write that the
// coordinator confirmed for another request, which had submitted the same
// update, is observed, also when the recovery before the update found it:
// the request then writes nothing. A coordinator that fails leaves the
// outcome as it was.
func TestCoordinatedSpecUpdatesShareWhatTheWriteDid(t *testing.T) {
	ctx := context.Background()
	for _, kind := range []string{"AgentPolicy", "Team", "Sandbox"} {
		for _, tc := range []struct {
			name                                                string
			observe, recover, readFails, fail, held, unobserved bool
			applied                                             bool
		}{
			{name: "submitted"},
			{name: "submitted, the observation fails", unobserved: true, applied: true},
			{name: "observed", observe: true},
			{name: "submitted, the read fails", readFails: true, applied: true},
			{name: "observed, the read fails", observe: true, readFails: true, applied: true},
			{name: "submitted, the release fails", held: true, applied: true},
			{name: "observed, the release fails", observe: true, held: true, applied: true},
			{name: "the recovery observed it", observe: true, recover: true},
			{name: "the recovery observed it, the read fails", observe: true, recover: true, readFails: true, applied: true},
			{name: "the recovery observed it, the release fails", observe: true, recover: true, held: true, applied: true},
			{name: "the coordination fails", fail: true},
		} {
			t.Run(kind+", "+tc.name, func(t *testing.T) {
				var object client.Object
				switch kind {
				case "AgentPolicy":
					object = &api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "example", UID: "uid-example"},
						Spec: api.AgentPolicySpec{Harnesses: api.AgentPolicyHarnesses{Allowed: []api.AgentType{api.AgentTypeOpenClaw}}}}
				case "Team":
					object = &api.Team{ObjectMeta: metav1.ObjectMeta{Name: "example", UID: "uid-example"},
						Spec: api.TeamSpec{AgentPolicyRef: "standard", SandboxRefs: []string{"kata"}, DefaultSandboxRef: "kata"}}
				default:
					object = &api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: "example", UID: "uid-example"},
						Spec: api.SandboxSpec{Type: api.SandboxKata}}
				}
				storage := newFakeClient(object)
				coordination := &confirmingCoordination{storage: storage, observe: tc.observe, recover: tc.recover}
				if tc.fail {
					coordination.fail = errors.New("synthetic coordination failure")
				}
				if tc.held {
					coordination.unreleased = errors.New("synthetic failed release")
				}
				if tc.unobserved {
					coordination.unobserved = errors.New("synthetic failed observation")
				}
				portal := NewClient(interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
					Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
						if tc.readFails && coordination.confirmed && key.Name == "example" {
							return errors.New("synthetic read failure")
						}
						return c.Get(ctx, key, obj, opts...)
					},
				}))
				portal.SetConfigurationCoordination(coordination)
				var changes SpecChanges
				var err error
				switch kind {
				case "AgentPolicy":
					current, getErr := portal.GetAgentPolicy(ctx, "example")
					if getErr != nil {
						t.Fatal(getErr)
					}
					desired := *current.Spec.DeepCopy()
					desired.Harnesses.Allowed = []api.AgentType{api.AgentTypeHermes}
					_, changes, err = portal.UpdateAgentPolicySpecChanges(ctx, "example", desired,
						AgentPolicyVersion{UID: current.UID, ResourceVersion: current.ResourceVersion})
				case "Team":
					current, getErr := portal.GetTeam(ctx, "example")
					if getErr != nil {
						t.Fatal(getErr)
					}
					desired := *current.Spec.DeepCopy()
					desired.MemberContext.Role = "Reviewer"
					_, changes, err = portal.UpdateTeamSpecChanges(ctx, "example", desired,
						ConfigurationVersion{UID: current.UID, ResourceVersion: current.ResourceVersion})
				default:
					current, getErr := portal.GetSandbox(ctx, "example")
					if getErr != nil {
						t.Fatal(getErr)
					}
					desired := *current.Spec.DeepCopy()
					desired.Type = api.SandboxGVisor
					_, changes, err = portal.UpdateSandboxSpecChanges(ctx, "example", desired,
						ConfigurationVersion{UID: current.UID, ResourceVersion: current.ResourceVersion})
				}
				fields, applied := Applied(err)
				if (err != nil) != (tc.readFails || tc.fail || tc.held || tc.unobserved) || applied != tc.applied || len(fields) != 0 ||
					changes.Observed != tc.observe || len(changes.Fields) != 1 {
					t.Fatalf("changes %+v, err %v, applied %v, fields %v", changes, err, applied, fields)
				}
				if tc.held && !errors.Is(err, coordination.unreleased) {
					t.Fatalf("the error of the release is lost: %v", err)
				}
				// A request whose update the recovery confirmed does not
				// write it again.
				if wantUpdates := map[bool]int{true: 0, false: 1}[tc.recover]; coordination.updates != wantUpdates {
					t.Fatalf("%d coordinated updates, want %d", coordination.updates, wantUpdates)
				}
			})
		}
	}
}

// Team, Sandbox and Agent Policy deletions share one decision of what a
// coordinated deletion did: a deletion that the coordinator confirmed for
// another request, which had submitted the same deletion, is observed. A
// deletion that the coordinator confirmed took effect, also when the release
// of its reservation fails afterwards, and so did a Delete that the API server
// accepted, also when the coordinator could not observe its outcome: the
// error says so.
func TestCoordinatedDeletionsShareWhatTheDeletionDid(t *testing.T) {
	ctx := context.Background()
	for _, kind := range []string{"AgentPolicy", "Team", "Sandbox"} {
		for _, tc := range []struct {
			name                            string
			observe, fail, held, unobserved bool
		}{
			{name: "submitted"},
			{name: "submitted, the observation fails", unobserved: true},
			{name: "observed", observe: true},
			{name: "submitted, the release fails", held: true},
			{name: "observed, the release fails", observe: true, held: true},
			{name: "the coordination fails", fail: true},
		} {
			t.Run(kind+", "+tc.name, func(t *testing.T) {
				var object client.Object
				switch kind {
				case "AgentPolicy":
					object = &api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "example", UID: "uid-example"}}
				case "Team":
					object = &api.Team{ObjectMeta: metav1.ObjectMeta{Name: "example", UID: "uid-example"}}
				default:
					object = &api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: "example", UID: "uid-example"}, Spec: api.SandboxSpec{Type: api.SandboxKata}}
				}
				storage := newFakeClient(object)
				if err := storage.Get(ctx, client.ObjectKeyFromObject(object), object); err != nil {
					t.Fatal(err)
				}
				coordination := &confirmingCoordination{storage: storage, observe: tc.observe}
				if tc.fail {
					coordination.fail = errors.New("synthetic coordination failure")
				}
				if tc.held {
					coordination.unreleased = errors.New("synthetic failed release")
				}
				if tc.unobserved {
					coordination.unobserved = errors.New("synthetic failed observation")
				}
				portal := NewClient(storage)
				portal.SetConfigurationCoordination(coordination)
				var observed bool
				var err error
				switch kind {
				case "AgentPolicy":
					observed, err = portal.DeleteAgentPolicy(ctx, "example", AgentPolicyVersion{UID: object.GetUID(), ResourceVersion: object.GetResourceVersion()})
				case "Team":
					observed, err = portal.DeleteTeam(ctx, "example", ConfigurationVersion{UID: object.GetUID(), ResourceVersion: object.GetResourceVersion()})
				default:
					observed, err = portal.DeleteSandbox(ctx, "example", ConfigurationVersion{UID: object.GetUID(), ResourceVersion: object.GetResourceVersion()})
				}
				fields, applied := Applied(err)
				if (err != nil) != (tc.fail || tc.held || tc.unobserved) || observed != tc.observe ||
					applied != (tc.held || tc.unobserved) || len(fields) != 0 {
					t.Fatalf("observed %v, err %v, applied %v, fields %v", observed, err, applied, fields)
				}
				if tc.held && !errors.Is(err, coordination.unreleased) {
					t.Fatalf("the error of the release is lost: %v", err)
				}
			})
		}
	}
}

// Credential initialization starts only after Agent creation. A creation conflict
// writes no credentials; a later initialization failure returns the persisted
// Agent and an error that records the successful creation.
func TestCreateInstanceTellsWhatTookEffectBeforeAFailure(t *testing.T) {
	ctx := context.Background()
	create := func(c *Client, gatewayToken, tailscaleKey string) (*api.Agent, error) {
		return c.CreateInstance(ctx, "alice", "Alice", "example-team", "alice@example.com", "alice-example",
			api.HarnessSpec{Type: api.AgentTypeOpenClaw}, gatewayToken, tailscaleKey, "", CreateInstanceOptions{})
	}
	failing := func(funcs interceptor.Funcs) *Client {
		writer := interceptor.NewClient(newFakeClient().(client.WithWatch), funcs)
		return NewClient(writer, writer.Create)
	}
	exists := apierrors.NewAlreadyExists(schema.GroupResource{Group: "cetirun.microsoft.com", Resource: "agents"}, "alice-example")
	refuseAgent := interceptor.Funcs{Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
		if _, ok := obj.(*api.Agent); ok {
			return exists
		}
		return c.Create(ctx, obj, opts...)
	}}
	for _, tc := range []struct {
		name         string
		gatewayToken string
		tailscaleKey string
	}{
		{"neither credential written on conflict", "token", "tskey"},
		{"gateway token not written on conflict", "token", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent, err := create(failing(refuseAgent), tc.gatewayToken, tc.tailscaleKey)
			fields, applied := Applied(err)
			if agent != nil || applied || len(fields) != 0 || !IsAlreadyExists(err) {
				t.Fatalf("agent %v, err %v, applied %v, fields %v", agent, err, applied, fields)
			}
		})
	}
	t.Run("no Secret written", func(t *testing.T) {
		_, err := create(failing(refuseAgent), "", "")
		if _, applied := Applied(err); applied || !IsAlreadyExists(err) {
			t.Fatalf("err %v, applied %v", err, applied)
		}
	})
	t.Run("the namespace pin cannot be released", func(t *testing.T) {
		c := failing(interceptor.Funcs{Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			if _, ok := obj.(*corev1.Namespace); ok {
				return errors.New("synthetic namespace release failure")
			}
			return c.Patch(ctx, obj, patch, opts...)
		}})
		agent, err := create(c, "token", "")
		fields, applied := Applied(err)
		if agent == nil || agent.UID == "" || !applied || len(fields) != 0 {
			t.Fatalf("agent %v, err %v, applied %v, fields %v", agent, err, applied, fields)
		}
	})
}

// An Agent update writes the Secrets of the request before the Agent. When
// the Agent changed meanwhile, the error names the fields whose Secrets were
// written, and keeps the conflict.
func TestUpdateInstanceNamesTheSecretsWrittenBeforeAFailure(t *testing.T) {
	ctx := context.Background()
	agent := sampleInstance()
	agent.UID = "uid-alice"
	storage := newFakeClient(agent, credentialEditNamespace(agent)).(client.WithWatch)
	current := &api.Agent{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(agent), current); err != nil {
		t.Fatal(err)
	}
	// Another writer changes the Agent once the gateway token is written.
	changed := false
	c := NewClient(interceptor.NewClient(storage, interceptor.Funcs{
		Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
			if err := c.Create(ctx, obj, opts...); err != nil {
				return err
			}
			if secret, ok := obj.(*corev1.Secret); ok && secret.Name == "gateway-token" && !changed {
				changed = true
				other := &api.Agent{}
				if err := c.Get(ctx, client.ObjectKeyFromObject(agent), other); err != nil {
					return err
				}
				other.Annotations = map[string]string{"example.com/other": "writer"}
				return c.Update(ctx, other)
			}
			return nil
		},
	}))
	token := "new-token"
	tailscale := "dummy-tailscale"
	_, err := c.UpdateInstanceByName(ctx, agent.Name, UpdateInstanceOpts{GatewayToken: &token,
		TailscaleAuthKey: &tailscale,
		ExpectedUID:      current.UID, ExpectedResourceVersion: current.ResourceVersion})
	fields, applied := Applied(err)
	if !changed || !applied || !reflect.DeepEqual(fields, []string{FieldGatewayToken}) || !errors.Is(err, ErrInstanceChanged) {
		t.Fatalf("err %v, applied %v, fields %v", err, applied, fields)
	}
	if err := storage.Get(ctx, client.ObjectKey{Namespace: "cetirun-alice", Name: "tailscale-auth"}, &corev1.Secret{}); !apierrors.IsNotFound(err) {
		t.Fatalf("credential writes continued after the Agent changed: %v", err)
	}
	// Without a Secret in the request, nothing took effect.
	name := "Renamed"
	if _, err := c.UpdateInstanceByName(ctx, agent.Name, UpdateInstanceOpts{DisplayName: &name,
		ExpectedUID: current.UID, ExpectedResourceVersion: current.ResourceVersion}); !errors.Is(err, ErrInstanceChanged) {
		t.Fatalf("stale update: %v", err)
	} else if _, applied := Applied(err); applied {
		t.Fatalf("a stale update without a Secret took effect: %v", err)
	}
}
