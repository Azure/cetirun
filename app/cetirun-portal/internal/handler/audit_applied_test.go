// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/configurationcoordination"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/config"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	authorizationv1 "k8s.io/api/authorization/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

// A step can fail after writes of the request took effect. The line keeps the
// status and the error code of the answer. When the whole change took effect,
// its outcome is succeeded. When only part of it did, the line keeps the
// outcome of the answer and names the fields whose writes took effect. An
// error that says nothing took effect adds nothing.
func TestAuditWritesRecordWhatTookEffectBeforeAFailure(t *testing.T) {
	for _, tc := range []struct {
		name    string
		err     error
		outcome string
		applied []string
	}{
		{"the whole change", &kube.AppliedError{Err: kube.ErrInstanceChanged}, auditSucceeded, []string{}},
		{"part of the change", &kube.AppliedError{Err: kube.ErrInstanceChanged, Fields: []string{kube.FieldTailscaleAuthKey, kube.FieldGatewayToken}},
			"rejected", []string{kube.FieldGatewayToken, kube.FieldTailscaleAuthKey}},
		{"nothing", kube.ErrInstanceChanged, "rejected", []string{}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := captureLogs(t)
			server := audited(ownerClaims(), func(routes *APIMux) {
				routes.HandleChange("PATCH /api/v1/instances/{name}", AgentChange("agent.update", NameFromPath), func(w http.ResponseWriter, r *http.Request) {
					auditWrites(r, tc.err)
					writeManagementError(w, tc.err)
				})
			})
			if w := serveAudited(server, http.MethodPatch, "/api/v1/instances/alice", `{}`); w.Code != http.StatusConflict {
				t.Fatalf("status %d", w.Code)
			}
			entry := oneAuditEntry(t, logs)
			if entry.Status != http.StatusConflict || entry.ErrorCode != "instance_changed" || entry.Outcome != tc.outcome ||
				!reflect.DeepEqual(entry.AppliedFields, tc.applied) {
				t.Fatalf("unexpected audit line: %s", entry.raw)
			}
		})
	}
}

// An owner update writes the gateway token to its Secret before it writes the
// Agent. When the Agent changed meanwhile, the answer is 409, and the line
// names the field whose Secret was written, but not its value.
func TestAuditOwnerUpdateNamesTheSecretWrittenBeforeAConflict(t *testing.T) {
	instance := sampleInstance()
	instance.Annotations = map[string]string{api.AnnotationOwnerTenantID: managementTenant, api.AnnotationOwnerObjectID: managementOwner}
	storage := newGatewayFakeClient(instance).(client.WithWatch)
	current := &api.Agent{}
	if err := storage.Get(context.Background(), client.ObjectKeyFromObject(instance), current); err != nil {
		t.Fatal(err)
	}
	changed := false
	h := customManagementHandler()
	h.Kube = kube.NewClient(interceptor.NewClient(storage, interceptor.Funcs{
		Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
			if err := c.Create(ctx, obj, opts...); err != nil {
				return err
			}
			// Another writer changes the Agent once the Secret is written.
			if secret, ok := obj.(*corev1.Secret); ok && secret.Name == "gateway-token" && !changed {
				changed = true
				agent := &api.Agent{}
				if err := c.Get(ctx, client.ObjectKeyFromObject(instance), agent); err != nil {
					return err
				}
				agent.Labels = map[string]string{"example.com/writer": "other"}
				return c.Update(ctx, agent)
			}
			return nil
		},
	}))
	logs := captureLogs(t)
	server := audited(ownerClaims(), func(routes *APIMux) {
		routes.HandleChange("PATCH /api/v1/instances/{name}", AgentChange("agent.update", NameFromPath), h.UpdateInstanceByName)
	})
	w := serveAudited(server, http.MethodPatch, "/api/v1/instances/alice",
		`{"uid":"agent-alice","resourceVersion":"`+current.ResourceVersion+`","gatewayToken":"synthetic-gateway-token"}`)
	if w.Code != http.StatusConflict || !changed {
		t.Fatalf("update: %d %s", w.Code, w.Body.String())
	}
	entry := oneAuditEntry(t, logs)
	if entry.Action != "agent.update" || entry.Outcome != "rejected" || entry.ErrorCode != "instance_changed" ||
		!reflect.DeepEqual(entry.Fields, []string{kube.FieldGatewayToken}) ||
		!reflect.DeepEqual(entry.AppliedFields, []string{kube.FieldGatewayToken}) {
		t.Fatalf("unexpected audit line: %s", entry.raw)
	}
	if strings.Contains(entry.raw, "synthetic-gateway-token") {
		t.Fatalf("the audit line holds the token: %s", entry.raw)
	}
}

// A create with a gateway token writes its Secret before the Agent. When the
// namespace cannot be bound to the Agent that was created, the line records
// the creation, with the error of the answer. When the Agent create fails,
// the line keeps the outcome of the answer and names the written Secret.
func TestAuditCreateRecordsWhatTookEffectBeforeAFailure(t *testing.T) {
	const body = `{"instanceName":"research","agent":{"type":"hermes"},"team":"aks","gatewayToken":"synthetic-gateway-token"}`
	for _, tc := range []struct {
		name    string
		funcs   interceptor.Funcs
		outcome string
		uid     string
		applied []string
	}{
		{"the namespace cannot be bound", interceptor.Funcs{
			Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
				if _, ok := obj.(*corev1.Namespace); ok {
					return errors.New("synthetic bind failure")
				}
				return c.Patch(ctx, obj, patch, opts...)
			},
		}, auditSucceeded, "uid-alice-research", []string{}},
		{"the Agent create fails", interceptor.Funcs{
			Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
				if _, ok := obj.(*api.Agent); ok {
					return errors.New("synthetic create failure")
				}
				return c.Create(ctx, obj, opts...)
			},
		}, "failed", "", []string{kube.FieldGatewayToken}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			storage := fake.NewClientBuilder().WithScheme(newScheme()).WithStatusSubresource(&api.Agent{}).
				WithObjects(gatewayTeam("aks"), catalogConfigMap("gpt-6", "gpt-6-astra")).
				WithInterceptorFuncs(interceptor.Funcs{Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
					if review, ok := obj.(*authorizationv1.SubjectAccessReview); ok {
						review.Status.Denied = true
						return nil
					}
					if obj.GetUID() == "" {
						obj.SetUID(types.UID("uid-" + obj.GetName()))
					}
					return c.Create(ctx, obj, opts...)
				}}).Build()
			h := &InstanceHandler{Kube: kube.NewClient(interceptor.NewClient(storage, tc.funcs)), Config: config.Config{MaxInstancesPerUser: 1,
				PortalOrigin: "https://portal.example.com", AIGatewayEnabled: true, AIGatewayCatalogNamespace: "cetirun-system"}}
			routes := NewAPIMux()
			routes.HandleChange("POST /api/v1/instances", AgentChange("agent.create", NameFromHandler), h.CreateInstance)
			logs := captureLogs(t)
			w := httptest.NewRecorder()
			AuditChanges(routes).ServeHTTP(w, registryRequest(http.MethodPost, body, nil))
			if w.Code != http.StatusInternalServerError {
				t.Fatalf("create: %d %s", w.Code, w.Body.String())
			}
			entry := oneAuditEntry(t, logs)
			if entry.Action != "agent.create" || entry.Outcome != tc.outcome || entry.Status != http.StatusInternalServerError ||
				entry.ErrorCode != "internal_error" || entry.Target.UID != tc.uid || !reflect.DeepEqual(entry.AppliedFields, tc.applied) {
				t.Fatalf("unexpected audit line: %s", entry.raw)
			}
			if strings.Contains(entry.raw, "synthetic-gateway-token") {
				t.Fatalf("the audit line holds the token: %s", entry.raw)
			}
		})
	}
}

// A PUT of registry credentials saves them, and then reads the Agent's
// registry intent once more. When another operation changed it meanwhile,
// the answer is 409. The line records saved credentials as a change that took
// effect. A save that reported an error is not recorded as saved: the line
// names only the operation that the request recorded on the Agent.
func TestAuditRegistryPutWhoseAgentChangedAfterTheSave(t *testing.T) {
	for _, tc := range []struct {
		name    string
		saved   bool
		outcome string
		applied []string
	}{
		{"the save took effect", true, auditSucceeded, []string{}},
		{"the save reported an error", false, "rejected", []string{auditPartRegistryOperation}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			failing := false
			h, c := registryHandler(t, &failing)
			agent := createdRegistryInstance(t, h)
			changed := false
			h.Kube = kube.NewClient(interceptor.NewClient(c.(client.WithWatch), interceptor.Funcs{
				Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
					secret, ok := obj.(*corev1.Secret)
					if !ok || secret.Type != corev1.SecretTypeDockerConfigJson || changed {
						return c.Update(ctx, obj, opts...)
					}
					if tc.saved {
						if err := c.Update(ctx, obj, opts...); err != nil {
							return err
						}
					}
					changed = true
					if err := changeRegistryOperation(ctx, c, agent); err != nil {
						return err
					}
					if !tc.saved {
						return errors.New("connection reset by peer")
					}
					return nil
				},
			}))
			routes := NewAPIMux()
			routes.HandleChange("PUT /api/v1/instances/{name}/registry-auth", AgentChange("agent.registry_auth.put", NameFromPath), h.PutRegistryAuth)
			logs := captureLogs(t)
			r := registryRequest(http.MethodPut, `{"username":"next-user","password":"next-synthetic-token"}`, agent)
			r.URL.Path = "/api/v1/instances/" + agent.Name + "/registry-auth"
			w := httptest.NewRecorder()
			AuditChanges(routes).ServeHTTP(w, r)
			if w.Code != http.StatusConflict || !changed {
				t.Fatalf("put: %d %s", w.Code, w.Body.String())
			}
			entry := oneAuditEntry(t, logs)
			if entry.Action != "agent.registry_auth.put" || entry.Outcome != tc.outcome || entry.Status != http.StatusConflict ||
				entry.ErrorCode != "instance_changed" || !reflect.DeepEqual(entry.AppliedFields, tc.applied) {
				t.Fatalf("unexpected audit line: %s", entry.raw)
			}
		})
	}
}

// A PUT of registry credentials first records its operation on the Agent,
// then saves them. When the save fails before its write, the earlier
// credentials no longer match the Agent, and the line names the operation as
// the part of the change that took effect, without the credentials as saved.
// A PUT refused before it records its operation names nothing.
func TestAuditRegistryPutRecordsItsOperationWhenTheSaveFails(t *testing.T) {
	failing := false
	h, c := registryHandler(t, &failing)
	agent := createdRegistryInstance(t, h)
	readFails := true
	h.Kube = kube.NewClient(interceptor.NewClient(c.(client.WithWatch), interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*corev1.Secret); ok && readFails && key.Name == agent.Spec.Agent.RegistrySecretRef.Name {
				return errors.New("connection reset by peer")
			}
			return c.Get(ctx, key, obj, opts...)
		},
	}))
	routes := NewAPIMux()
	routes.HandleChange("PUT /api/v1/instances/{name}/registry-auth", AgentChange("agent.registry_auth.put", NameFromPath), h.PutRegistryAuth)
	put := func(agent *api.Agent) (*httptest.ResponseRecorder, auditEntry) {
		logs := captureLogs(t)
		r := registryRequest(http.MethodPut, `{"username":"next-user","password":"next-synthetic-token"}`, agent)
		r.URL.Path = "/api/v1/instances/" + agent.Name + "/registry-auth"
		w := httptest.NewRecorder()
		AuditChanges(routes).ServeHTTP(w, r)
		return w, oneAuditEntry(t, logs)
	}
	w, entry := put(agent)
	if w.Code != http.StatusServiceUnavailable || entry.Outcome != "failed" || entry.ErrorCode != "registry_save_pending" ||
		!reflect.DeepEqual(entry.AppliedFields, []string{auditPartRegistryOperation}) {
		t.Fatalf("put: %d %s; line %s", w.Code, w.Body.String(), entry.raw)
	}
	readFails = false
	current, err := h.Kube.GetInstanceByName(context.Background(), agent.Name)
	if err != nil {
		t.Fatal(err)
	}
	if current.Annotations[registryauth.Operation] == agent.Annotations[registryauth.Operation] ||
		h.Kube.RegistryAuthConfigured(context.Background(), current) {
		t.Fatal("the PUT did not record its operation, or the earlier credentials still match it")
	}
	// A stale If-Match: refused before the operation is recorded.
	w, entry = put(agent)
	if w.Code != http.StatusConflict || entry.Outcome != "rejected" || len(entry.AppliedFields) != 0 {
		t.Fatalf("stale put: %d %s; line %s", w.Code, w.Body.String(), entry.raw)
	}
}

// changeRegistryOperation makes another registry operation the Agent's
// current one, as a newer request does.
func changeRegistryOperation(ctx context.Context, c client.Client, agent *api.Agent) error {
	current := &api.Agent{}
	if err := c.Get(ctx, client.ObjectKeyFromObject(agent), current); err != nil {
		return err
	}
	current.Annotations[registryauth.Operation] = "synthetic-other-operation"
	return c.Update(ctx, current)
}

// A create retry saves the credentials of the Agent that the first request
// created. When the Agent's registry intent changes after the save, the
// answer is 409, and the retry's line records the saved credentials as a
// change that took effect.
func TestAuditCreateRetryWhoseAgentChangedAfterTheSave(t *testing.T) {
	failing := true
	h, c := registryHandler(t, &failing)
	w := httptest.NewRecorder()
	h.CreateInstance(w, registryRequest(http.MethodPost, registryCreateBody, nil))
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("create: %d %s", w.Code, w.Body.String())
	}
	agent, err := h.Kube.GetInstanceByName(context.Background(), "alice-research")
	if err != nil {
		t.Fatal(err)
	}
	failing = false
	changed := false
	h.Kube = kube.NewClient(interceptor.NewClient(c.(client.WithWatch), interceptor.Funcs{
		Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
			if err := c.Create(ctx, obj, opts...); err != nil {
				return err
			}
			if secret, ok := obj.(*corev1.Secret); ok && secret.Type == corev1.SecretTypeDockerConfigJson && !changed {
				changed = true
				return changeRegistryOperation(ctx, c, agent)
			}
			return nil
		},
	}))
	routes := NewAPIMux()
	routes.HandleChange("POST /api/v1/instances", AgentChange("agent.create", NameFromHandler), h.CreateInstance)
	logs := captureLogs(t)
	w = httptest.NewRecorder()
	AuditChanges(routes).ServeHTTP(w, registryRequest(http.MethodPost, registryCreateBody, nil))
	if w.Code != http.StatusConflict || !changed {
		t.Fatalf("retry: %d %s", w.Code, w.Body.String())
	}
	entry := oneAuditEntry(t, logs)
	if entry.Action != auditCreateRetried || entry.Outcome != auditSucceeded || entry.Status != http.StatusConflict ||
		entry.ErrorCode != "instance_changed" || entry.Target.UID != string(agent.UID) {
		t.Fatalf("unexpected audit line: %s", entry.raw)
	}
}

// appliedCoordination writes an update and confirms it: as the submission of
// this request, or as the submission of another request with the same
// update. With recover, the recovery before the update finds the same update,
// written by another request, and confirms it. With unreleased, the
// confirmation is followed by a failed release of the reservation.
type appliedCoordination struct {
	storage    client.Client
	observe    bool
	recover    bool
	unreleased error
	confirmed  bool
	updates    int
}

func (c *appliedCoordination) RecoverUpdateWithResult(ctx context.Context, _, after client.Object) (configurationcoordination.Result, error) {
	if !c.recover {
		return configurationcoordination.Result{}, nil
	}
	if err := c.storage.Update(ctx, after.DeepCopyObject().(client.Object)); err != nil {
		return configurationcoordination.Result{}, err
	}
	c.confirmed = true
	return configurationcoordination.Result{Applied: true}, c.unreleased
}

func (c *appliedCoordination) UpdateWithResult(ctx context.Context, _, after client.Object) (configurationcoordination.Result, error) {
	c.updates++
	if err := c.storage.Update(ctx, after); err != nil {
		return configurationcoordination.Result{}, err
	}
	c.confirmed = true
	return configurationcoordination.Result{Applied: true, Submitted: !c.observe}, c.unreleased
}

func (c *appliedCoordination) DeleteWithResult(ctx context.Context, object client.Object) (configurationcoordination.Result, error) {
	if err := c.storage.Delete(ctx, object); err != nil {
		return configurationcoordination.Result{}, err
	}
	c.confirmed = true
	return configurationcoordination.Result{Applied: true, Submitted: !c.observe}, c.unreleased
}

// unavailableCoordination returns an error of the configuration coordination
// that requires recovery, as a reservation that could not be released
// reports: here, the authority could not be read.
func unavailableCoordination(t *testing.T) error {
	t.Helper()
	storage := fake.NewClientBuilder().WithScheme(newScheme()).Build()
	coordinator, err := configurationcoordination.New(storage, storage, configurationcoordination.Authority{
		Namespace: "cetirun-system", Name: "configuration-coordination", UID: "authority-uid"})
	if err != nil {
		t.Fatal(err)
	}
	policy := &api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "standard", UID: "policy-uid", ResourceVersion: "1"}}
	if _, err = coordinator.DeleteWithResult(context.Background(), policy); !configurationcoordination.IsUnavailable(err) {
		t.Fatalf("setup: %v", err)
	}
	return err
}

// A coordinated update of a Team, a Sandbox, or an Agent Policy that the
// coordinator confirmed took effect, also when the read of the updated object
// or the release of its reservation fails afterwards: the line has the
// outcome succeeded, with the status and the error code of the answer. When
// the coordinator confirmed the same update of another request, which had
// submitted it, the line has the outcome observed, with the status of the
// answer, also when the recovery before the update found it: the request then
// writes nothing.
func TestAuditCoordinatedConfigurationUpdates(t *testing.T) {
	scratch := adminSandboxFixture()
	scratch.Storage.Scratch.SizeLimit = resource.MustParse("2Gi")
	policy := validPolicyRequest()
	policy.Name = ""
	policy.Harnesses.Allowed = []api.AgentType{api.AgentTypeHermes}
	kinds := []struct {
		kind, route, path string
		target            client.Object
		change            func(storage client.Client, portal *kube.Client) (http.HandlerFunc, Change, any)
	}{
		{"Team", "PUT /api/v1/admin/teams/{name}", "/api/v1/admin/teams/aks", &api.Team{},
			func(storage client.Client, portal *kube.Client) (http.HandlerFunc, Change, any) {
				team := &api.Team{}
				if err := storage.Get(context.Background(), client.ObjectKey{Name: "aks"}, team); err != nil {
					t.Fatal(err)
				}
				return (&AdminTeamHandler{Kube: portal}).UpdateTeam, TeamChange("admin.team.update", NameFromPath),
					TeamUpsertRequest{Role: "new", UID: string(team.UID), ResourceVersion: team.ResourceVersion,
						AgentPolicyRef: "standard-policy", SandboxRefs: []string{"standard"}, DefaultSandboxRef: "standard"}
			}},
		{"Sandbox", "PUT /api/v1/admin/sandboxes/{name}", "/api/v1/admin/sandboxes/example", &api.Sandbox{},
			func(storage client.Client, portal *kube.Client) (http.HandlerFunc, Change, any) {
				box := &api.Sandbox{}
				if err := storage.Get(context.Background(), client.ObjectKey{Name: "example"}, box); err != nil {
					t.Fatal(err)
				}
				return (&AdminSandboxHandler{Kube: portal}).UpdateSandbox, SandboxChange("admin.sandbox.update", NameFromPath),
					SandboxUpsertRequest{Name: box.Name, UID: string(box.UID), ResourceVersion: box.ResourceVersion, SandboxSpec: scratch}
			}},
		{"AgentPolicy", "PUT /api/v1/admin/policies/{name}", "/api/v1/admin/policies/standard", &api.AgentPolicy{},
			func(storage client.Client, portal *kube.Client) (http.HandlerFunc, Change, any) {
				current := &api.AgentPolicy{}
				if err := storage.Get(context.Background(), client.ObjectKey{Name: "standard"}, current); err != nil {
					t.Fatal(err)
				}
				req := policy
				req.UID, req.ResourceVersion = string(current.UID), current.ResourceVersion
				return (&AdminPolicyHandler{Kube: portal}).UpdatePolicy, AgentPolicyChange("admin.policy.update", NameFromPath), req
			}},
	}
	for _, kind := range kinds {
		for _, tc := range []struct {
			name                              string
			observe, recover, readFails, held bool
			outcome                           string
		}{
			{"submitted", false, false, false, false, auditSucceeded},
			{"observed", true, false, false, false, auditObserved},
			{"submitted, the read fails", false, false, true, false, auditSucceeded},
			{"observed, the read fails", true, false, true, false, auditObserved},
			{"submitted, the release fails", false, false, false, true, auditSucceeded},
			{"observed, the release fails", true, false, false, true, auditObserved},
			{"the recovery observed it", true, true, false, false, auditObserved},
			{"the recovery observed it, the release fails", true, true, false, true, auditObserved},
		} {
			t.Run(kind.kind+", "+tc.name, func(t *testing.T) {
				storage := newFakeClient(
					&api.Team{ObjectMeta: metav1.ObjectMeta{Name: "aks", UID: "uid-aks"}, Spec: api.TeamSpec{MemberContext: api.TeamContextSpec{Role: "old"}}},
					&api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "standard-policy", UID: "uid-standard-policy"},
						Spec: api.AgentPolicySpec{Skills: api.AgentPolicySkills{Allowed: []string{"npm:@scope/skill"}}}},
					&api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "standard", UID: "uid-standard"}, Spec: toAgentPolicySpec(validPolicyRequest())},
					&api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: "standard", UID: "uid-standard-sandbox"}},
					&api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: "example", UID: "uid-example"}, Spec: adminSandboxFixture()},
				).(client.WithWatch)
				coordination := &appliedCoordination{storage: storage, observe: tc.observe, recover: tc.recover}
				if tc.held {
					coordination.unreleased = unavailableCoordination(t)
				}
				targetType := reflect.TypeOf(kind.target)
				portal := kube.NewClient(interceptor.NewClient(storage, interceptor.Funcs{
					Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
						if tc.readFails && coordination.confirmed && reflect.TypeOf(obj) == targetType {
							return errors.New("synthetic read failure")
						}
						return c.Get(ctx, key, obj, opts...)
					},
				}))
				portal.SetConfigurationCoordination(coordination)
				serve, change, req := kind.change(storage, portal)
				raw, err := json.Marshal(req)
				if err != nil {
					t.Fatal(err)
				}
				server := audited(auth.Claims{Alias: "administrator", IsAdmin: true}, func(routes *APIMux) {
					routes.HandleChange(kind.route, change, serve)
				})
				logs := captureLogs(t)
				r := httptest.NewRequest(http.MethodPut, kind.path, bytes.NewReader(raw))
				r.Header.Set("Content-Type", "application/json")
				w := httptest.NewRecorder()
				server.ServeHTTP(w, r)
				fails := tc.readFails || tc.held
				if !coordination.confirmed || (w.Code == http.StatusOK) == fails || (w.Code >= http.StatusInternalServerError) != fails ||
					tc.held && w.Code != http.StatusServiceUnavailable {
					t.Fatalf("update: confirmed %v, %d %s", coordination.confirmed, w.Code, w.Body.String())
				}
				if wantUpdates := map[bool]int{true: 0, false: 1}[tc.recover]; coordination.updates != wantUpdates {
					t.Fatalf("%d coordinated updates, want %d", coordination.updates, wantUpdates)
				}
				entry := oneAuditEntry(t, logs)
				if entry.Outcome != tc.outcome || entry.Status != w.Code || (entry.ErrorCode != "") != fails ||
					len(entry.Fields) == 0 || len(entry.AppliedFields) != 0 || entry.Target.Kind != kind.kind {
					t.Fatalf("unexpected audit line: %s", entry.raw)
				}
			})
		}
	}
}

// A coordinated deletion of a Team, a Sandbox, or an Agent Policy answers 204.
// Its line has the outcome succeeded, or observed when the coordinator
// confirmed the same deletion of another request, which had submitted it.
// When the release of the reservation fails after the coordinator confirmed
// the deletion, the answer is 503, and the line keeps that outcome, with the
// status and the error code of the answer.
func TestAuditCoordinatedConfigurationDeletions(t *testing.T) {
	kinds := []struct {
		kind, route, path string
		object            client.Object
		change            Change
		serve             func(portal *kube.Client) http.HandlerFunc
	}{
		{"Team", "DELETE /api/v1/admin/teams/{name}", "/api/v1/admin/teams/aks",
			&api.Team{ObjectMeta: metav1.ObjectMeta{Name: "aks", UID: "uid-aks"}},
			TeamChange("admin.team.delete", NameFromPath),
			func(portal *kube.Client) http.HandlerFunc { return (&AdminTeamHandler{Kube: portal}).DeleteTeam }},
		{"Sandbox", "DELETE /api/v1/admin/sandboxes/{name}", "/api/v1/admin/sandboxes/example",
			&api.Sandbox{ObjectMeta: metav1.ObjectMeta{Name: "example", UID: "uid-example"}, Spec: adminSandboxFixture()},
			SandboxChange("admin.sandbox.delete", NameFromPath),
			func(portal *kube.Client) http.HandlerFunc { return (&AdminSandboxHandler{Kube: portal}).DeleteSandbox }},
		{"AgentPolicy", "DELETE /api/v1/admin/policies/{name}", "/api/v1/admin/policies/standard",
			&api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "standard", UID: "uid-standard"}, Spec: toAgentPolicySpec(validPolicyRequest())},
			AgentPolicyChange("admin.policy.delete", NameFromPath),
			func(portal *kube.Client) http.HandlerFunc { return (&AdminPolicyHandler{Kube: portal}).DeletePolicy }},
	}
	for _, kind := range kinds {
		for _, tc := range []struct {
			name          string
			observe, held bool
			outcome       string
		}{
			{"submitted", false, false, auditSucceeded},
			{"observed", true, false, auditObserved},
			{"submitted, the release fails", false, true, auditSucceeded},
			{"observed, the release fails", true, true, auditObserved},
		} {
			t.Run(kind.kind+", "+tc.name, func(t *testing.T) {
				object := kind.object.DeepCopyObject().(client.Object)
				storage := newFakeClient(object)
				if err := storage.Get(context.Background(), client.ObjectKeyFromObject(object), object); err != nil {
					t.Fatal(err)
				}
				coordination := &appliedCoordination{storage: storage, observe: tc.observe}
				if tc.held {
					coordination.unreleased = unavailableCoordination(t)
				}
				portal := kube.NewClient(storage)
				portal.SetConfigurationCoordination(coordination)
				server := audited(auth.Claims{Alias: "administrator", IsAdmin: true}, func(routes *APIMux) {
					routes.HandleChange(kind.route, kind.change, kind.serve(portal))
				})
				logs := captureLogs(t)
				body := `{"uid":"` + string(object.GetUID()) + `","resourceVersion":"` + object.GetResourceVersion() + `"}`
				w := serveAudited(server, http.MethodDelete, kind.path, body)
				status := map[bool]int{true: http.StatusServiceUnavailable, false: http.StatusNoContent}[tc.held]
				if w.Code != status || !coordination.confirmed {
					t.Fatalf("delete: %d %s", w.Code, w.Body.String())
				}
				entry := oneAuditEntry(t, logs)
				if entry.Outcome != tc.outcome || entry.Status != status || (entry.ErrorCode != "") != tc.held ||
					entry.Target.Kind != kind.kind || entry.Target.UID != string(object.GetUID()) {
					t.Fatalf("unexpected audit line: %s", entry.raw)
				}
			})
		}
	}
}

// observingCoordination is the configuration coordination of the Portal, with
// a hook before each update and each deletion, and one before each recovery.
type observingCoordination struct {
	*configurationcoordination.Client
	before, beforeRecovery func(context.Context)
}

func (c observingCoordination) UpdateWithResult(ctx context.Context, before, after client.Object) (configurationcoordination.Result, error) {
	if c.before != nil {
		c.before(ctx)
	}
	return c.Client.UpdateWithResult(ctx, before, after)
}

func (c observingCoordination) RecoverUpdateWithResult(ctx context.Context, before, after client.Object) (configurationcoordination.Result, error) {
	if c.beforeRecovery != nil {
		c.beforeRecovery(ctx)
	}
	return c.Client.RecoverUpdateWithResult(ctx, before, after)
}

func (c observingCoordination) DeleteWithResult(ctx context.Context, object client.Object) (configurationcoordination.Result, error) {
	if c.before != nil {
		c.before(ctx)
	}
	return c.Client.DeleteWithResult(ctx, object)
}

type administratorKey struct{}

// Two administrators send the same edit of an Agent Policy, against the same
// version. The first one's coordinated write takes effect. Before it releases
// its reservation, the second request finds the same update recorded,
// confirms the write and releases the reservation. The second request
// answers 200, and its line has the outcome observed: it did not write the
// change. The first request confirms its write, but cannot release its
// reservation, which the second one released: it answers 503, and its line
// has the outcome succeeded, with that status.
func TestAuditSameAgentPolicyEditOfTwoAdministrators(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	authority := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "cetirun-system", Name: "configuration-coordination", UID: "authority-uid",
			Finalizers: []string{"sandbox.cetirun.microsoft.com/coordination"}},
		Data: map[string]string{"coordination.json": `{"version":1,"executions":[],"changes":[]}`},
	}
	stored := &api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "standard", UID: "policy-uid"}, Spec: toAgentPolicySpec(validPolicyRequest())}
	storage := fake.NewClientBuilder().WithScheme(newScheme()).WithGlobalResourceVersionCounter().WithObjects(authority, stored).Build()
	current := &api.AgentPolicy{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(stored), current); err != nil {
		t.Fatal(err)
	}
	secondWaits, firstWrote, secondDone := make(chan struct{}), make(chan struct{}), make(chan struct{})
	writer := interceptor.NewClient(storage, interceptor.Funcs{
		Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
			if err := c.Update(ctx, obj, opts...); err != nil {
				return err
			}
			// The first request's write took effect; it stalls before it
			// observes and releases it.
			if _, ok := obj.(*api.AgentPolicy); ok && ctx.Value(administratorKey{}) == "first" {
				close(firstWrote)
				select {
				case <-secondDone:
				case <-ctx.Done():
					return ctx.Err()
				}
			}
			return nil
		},
	})
	coordinator, err := configurationcoordination.New(writer, writer, configurationcoordination.Authority{
		Namespace: authority.Namespace, Name: authority.Name, UID: authority.UID})
	if err != nil {
		t.Fatal(err)
	}
	portal := kube.NewClient(writer)
	portal.SetConfigurationCoordination(observingCoordination{Client: coordinator, before: func(ctx context.Context) {
		// The second request read the policy and checked its version before
		// the first one wrote; it records its update once that write took
		// effect.
		if ctx.Value(administratorKey{}) == "second" {
			close(secondWaits)
			select {
			case <-firstWrote:
			case <-ctx.Done():
			}
		}
	}})
	h := &AdminPolicyHandler{Kube: portal}
	req := validPolicyRequest()
	req.Name, req.UID, req.ResourceVersion = "", string(current.UID), current.ResourceVersion
	req.Harnesses.Allowed = []api.AgentType{api.AgentTypeHermes}
	raw, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	logs := captureLogs(t)
	send := func(administrator string) *httptest.ResponseRecorder {
		server := audited(auth.Claims{Alias: administrator + "-admin", IsAdmin: true}, func(routes *APIMux) {
			routes.HandleChange("PUT /api/v1/admin/policies/{name}", AgentPolicyChange("admin.policy.update", NameFromPath), h.UpdatePolicy)
		})
		r := httptest.NewRequest(http.MethodPut, "/api/v1/admin/policies/standard", bytes.NewReader(raw))
		r.Header.Set("Content-Type", "application/json")
		r = r.WithContext(context.WithValue(ctx, administratorKey{}, administrator))
		w := httptest.NewRecorder()
		server.ServeHTTP(w, r)
		return w
	}
	second := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		w := send("second")
		close(secondDone)
		second <- w
	}()
	select {
	case <-secondWaits:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	first := send("first")
	observer := <-second
	if observer.Code != http.StatusOK || first.Code != http.StatusServiceUnavailable || !strings.Contains(first.Body.String(), "policy_change_unavailable") {
		t.Fatalf("second request: %d %s; first request: %d %s", observer.Code, observer.Body.String(), first.Code, first.Body.String())
	}
	outcomes := map[string]string{}
	for _, entry := range auditEntries(t, logs) {
		if !reflect.DeepEqual(entry.Fields, []string{"harnesses"}) || entry.Action != "admin.policy.update" {
			t.Fatalf("unexpected audit line: %s", entry.raw)
		}
		outcomes[entry.Actor.Alias] = entry.Outcome
	}
	if want := map[string]string{"second-admin": auditObserved, "first-admin": auditSucceeded}; !reflect.DeepEqual(outcomes, want) {
		t.Fatalf("outcomes %v, want %v: %s", outcomes, want, logs.String())
	}
	updated := &api.AgentPolicy{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(stored), updated); err != nil || len(updated.Spec.Harnesses.Allowed) != 1 ||
		updated.Spec.Harnesses.Allowed[0] != api.AgentTypeHermes {
		t.Fatalf("the policy: %+v %v", updated.Spec.Harnesses, err)
	}
}

// Two administrators delete the same Agent Policy, at the same version. The
// first one's coordinated deletion takes effect. Before it releases its
// reservation, the second request finds the deletion recorded, confirms it
// and releases the reservation. The second request answers 204, and its line
// has the outcome observed. The first request confirms its deletion, but
// cannot release its reservation: it answers 503, and its line has the
// outcome succeeded, with that status.
func TestAuditSameAgentPolicyDeleteOfTwoAdministrators(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	authority := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "cetirun-system", Name: "configuration-coordination", UID: "authority-uid",
			Finalizers: []string{"sandbox.cetirun.microsoft.com/coordination"}},
		Data: map[string]string{"coordination.json": `{"version":1,"executions":[],"changes":[]}`},
	}
	stored := &api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "standard", UID: "policy-uid"}, Spec: toAgentPolicySpec(validPolicyRequest())}
	storage := fake.NewClientBuilder().WithScheme(newScheme()).WithGlobalResourceVersionCounter().WithObjects(authority, stored).Build()
	current := &api.AgentPolicy{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(stored), current); err != nil {
		t.Fatal(err)
	}
	secondWaits, firstDeleted, secondDone := make(chan struct{}), make(chan struct{}), make(chan struct{})
	writer := interceptor.NewClient(storage, interceptor.Funcs{
		Delete: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
			if err := c.Delete(ctx, obj, opts...); err != nil {
				return err
			}
			// The first request's deletion took effect; it stalls before it
			// observes and releases it.
			if _, ok := obj.(*api.AgentPolicy); ok && ctx.Value(administratorKey{}) == "first" {
				close(firstDeleted)
				select {
				case <-secondDone:
				case <-ctx.Done():
					return ctx.Err()
				}
			}
			return nil
		},
	})
	coordinator, err := configurationcoordination.New(writer, writer, configurationcoordination.Authority{
		Namespace: authority.Namespace, Name: authority.Name, UID: authority.UID})
	if err != nil {
		t.Fatal(err)
	}
	portal := kube.NewClient(writer)
	portal.SetConfigurationCoordination(observingCoordination{Client: coordinator, before: func(ctx context.Context) {
		// The second request read the policy and checked its version before
		// the first one deleted it; it deletes once that deletion took effect.
		if ctx.Value(administratorKey{}) == "second" {
			close(secondWaits)
			select {
			case <-firstDeleted:
			case <-ctx.Done():
			}
		}
	}})
	h := &AdminPolicyHandler{Kube: portal}
	body := `{"uid":"` + string(current.UID) + `","resourceVersion":"` + current.ResourceVersion + `"}`
	logs := captureLogs(t)
	send := func(administrator string) *httptest.ResponseRecorder {
		server := audited(auth.Claims{Alias: administrator + "-admin", IsAdmin: true}, func(routes *APIMux) {
			routes.HandleChange("DELETE /api/v1/admin/policies/{name}", AgentPolicyChange("admin.policy.delete", NameFromPath), h.DeletePolicy)
		})
		r := httptest.NewRequest(http.MethodDelete, "/api/v1/admin/policies/standard", strings.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		r = r.WithContext(context.WithValue(ctx, administratorKey{}, administrator))
		w := httptest.NewRecorder()
		server.ServeHTTP(w, r)
		return w
	}
	second := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		w := send("second")
		close(secondDone)
		second <- w
	}()
	select {
	case <-secondWaits:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	first := send("first")
	observer := <-second
	if observer.Code != http.StatusNoContent || first.Code != http.StatusServiceUnavailable || !strings.Contains(first.Body.String(), "policy_change_unavailable") {
		t.Fatalf("second request: %d %s; first request: %d %s", observer.Code, observer.Body.String(), first.Code, first.Body.String())
	}
	outcomes := map[string]string{}
	for _, entry := range auditEntries(t, logs) {
		if entry.Action != "admin.policy.delete" || entry.Target.UID != string(current.UID) {
			t.Fatalf("unexpected audit line: %s", entry.raw)
		}
		outcomes[entry.Actor.Alias] = entry.Outcome
	}
	if want := map[string]string{"second-admin": auditObserved, "first-admin": auditSucceeded}; !reflect.DeepEqual(outcomes, want) {
		t.Fatalf("outcomes %v, want %v: %s", outcomes, want, logs.String())
	}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(stored), &api.AgentPolicy{}); !apierrors.IsNotFound(err) {
		t.Fatalf("the policy is not deleted: %v", err)
	}
}

// Two administrators delete the same Agent Policy, at the same version. The
// second request finds no deletion to recover, and the first request records
// and begins its deletion. Before the first request's Delete, a status update
// of the policy supersedes that deletion. The second request then finds the
// deletion when it reserves its own, observes the newer resourceVersion, and
// releases the reservation: no deletion took effect. The second request
// answers 409, and its line has the outcome rejected, not observed. The first
// request's Delete is refused by its precondition: its outcome is uncertain to
// it, and its line has the outcome unknown. The policy is still there.
func TestAuditAgentPolicyDeleteSupersededByAStatusUpdate(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	authority := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "cetirun-system", Name: "configuration-coordination", UID: "authority-uid",
			Finalizers: []string{"sandbox.cetirun.microsoft.com/coordination"}},
		Data: map[string]string{"coordination.json": `{"version":1,"executions":[],"changes":[]}`},
	}
	stored := &api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "standard", UID: "policy-uid"}, Spec: toAgentPolicySpec(validPolicyRequest())}
	storage := fake.NewClientBuilder().WithScheme(newScheme()).WithGlobalResourceVersionCounter().WithObjects(authority, stored).Build()
	current := &api.AgentPolicy{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(stored), current); err != nil {
		t.Fatal(err)
	}
	recovered, superseded, secondDone := make(chan struct{}), make(chan struct{}), make(chan struct{})
	var secondReads atomic.Int32
	coordinated := interceptor.NewClient(storage, interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*corev1.ConfigMap); !ok || key.Name != authority.Name || ctx.Value(administratorKey{}) != "second" {
				return c.Get(ctx, key, obj, opts...)
			}
			switch secondReads.Add(1) {
			case 1:
				// The read that finds no deletion to recover.
				defer close(recovered)
			case 2:
				// The read that reserves the deletion waits until the
				// first request's deletion is superseded.
				select {
				case <-superseded:
				case <-ctx.Done():
					return ctx.Err()
				}
			}
			return c.Get(ctx, key, obj, opts...)
		},
		Delete: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
			if _, ok := obj.(*api.AgentPolicy); !ok || ctx.Value(administratorKey{}) != "first" {
				return c.Delete(ctx, obj, opts...)
			}
			// A status update lands before the first request's Delete.
			live := &api.AgentPolicy{}
			if err := c.Get(ctx, client.ObjectKeyFromObject(obj), live); err != nil {
				return err
			}
			live.Status.ObservedGeneration = live.Generation + 1
			if err := c.Update(ctx, live); err != nil {
				return err
			}
			close(superseded)
			select {
			case <-secondDone:
			case <-ctx.Done():
				return ctx.Err()
			}
			// The API server refuses the Delete: its resourceVersion
			// precondition no longer holds.
			return apierrors.NewConflict(schema.GroupResource{Group: "cetirun.microsoft.com", Resource: "agentpolicies"},
				obj.GetName(), errors.New("the resourceVersion precondition failed"))
		},
	})
	coordinator, err := configurationcoordination.New(coordinated, coordinated, configurationcoordination.Authority{
		Namespace: authority.Namespace, Name: authority.Name, UID: authority.UID})
	if err != nil {
		t.Fatal(err)
	}
	portal := kube.NewClient(coordinated)
	portal.SetConfigurationCoordination(coordinator)
	h := &AdminPolicyHandler{Kube: portal}
	body := `{"uid":"` + string(current.UID) + `","resourceVersion":"` + current.ResourceVersion + `"}`
	logs := captureLogs(t)
	send := func(administrator string) *httptest.ResponseRecorder {
		server := audited(auth.Claims{Alias: administrator + "-admin", IsAdmin: true}, func(routes *APIMux) {
			routes.HandleChange("DELETE /api/v1/admin/policies/{name}", AgentPolicyChange("admin.policy.delete", NameFromPath), h.DeletePolicy)
		})
		r := httptest.NewRequest(http.MethodDelete, "/api/v1/admin/policies/standard", strings.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		r = r.WithContext(context.WithValue(ctx, administratorKey{}, administrator))
		w := httptest.NewRecorder()
		server.ServeHTTP(w, r)
		return w
	}
	second := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		w := send("second")
		close(secondDone)
		second <- w
	}()
	select {
	case <-recovered:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	first := send("first")
	finder := <-second
	if finder.Code != http.StatusConflict || !strings.Contains(finder.Body.String(), "policy_change_conflict") ||
		first.Code != http.StatusServiceUnavailable || !strings.Contains(first.Body.String(), "policy_change_unavailable") {
		t.Fatalf("second request: %d %s; first request: %d %s", finder.Code, finder.Body.String(), first.Code, first.Body.String())
	}
	if secondReads.Load() < 2 {
		t.Fatalf("setup: %d reads of the second request, want the read that reserves", secondReads.Load())
	}
	outcomes := map[string]string{}
	for _, entry := range auditEntries(t, logs) {
		if entry.Action != "admin.policy.delete" || entry.Target.UID != string(current.UID) {
			t.Fatalf("unexpected audit line: %s", entry.raw)
		}
		outcomes[entry.Actor.Alias] = entry.Outcome
	}
	if want := map[string]string{"second-admin": "rejected", "first-admin": auditUnknown}; !reflect.DeepEqual(outcomes, want) {
		t.Fatalf("outcomes %v, want %v: %s", outcomes, want, logs.String())
	}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(stored), &api.AgentPolicy{}); err != nil {
		t.Fatalf("the policy after the superseded deletion: %v", err)
	}
}

// Two administrators send the same edit of an Agent Policy, against the same
// version. The second request reads the policy before the first one writes,
// and recovers the recorded updates of the policy after that write took
// effect, before the first request releases its reservation. The recovery
// finds the same update, confirms the write and releases the reservation. The
// second request writes nothing: it answers 200, and its line has the outcome
// observed. The first request confirms its write, but cannot release its
// reservation: it answers 503, and its line has the outcome succeeded, with
// that status. The policy is written once.
func TestAuditSameAgentPolicyEditFoundByRecovery(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	authority := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "cetirun-system", Name: "configuration-coordination", UID: "authority-uid",
			Finalizers: []string{"sandbox.cetirun.microsoft.com/coordination"}},
		Data: map[string]string{"coordination.json": `{"version":1,"executions":[],"changes":[]}`},
	}
	stored := &api.AgentPolicy{ObjectMeta: metav1.ObjectMeta{Name: "standard", UID: "policy-uid"}, Spec: toAgentPolicySpec(validPolicyRequest())}
	storage := fake.NewClientBuilder().WithScheme(newScheme()).WithGlobalResourceVersionCounter().WithObjects(authority, stored).Build()
	current := &api.AgentPolicy{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(stored), current); err != nil {
		t.Fatal(err)
	}
	secondWaits, firstWrote, secondDone := make(chan struct{}), make(chan struct{}), make(chan struct{})
	var writes atomic.Int32
	writer := interceptor.NewClient(storage, interceptor.Funcs{
		Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
			if err := c.Update(ctx, obj, opts...); err != nil {
				return err
			}
			// The first request's write took effect; it stalls before it
			// observes and releases it.
			if _, ok := obj.(*api.AgentPolicy); ok {
				writes.Add(1)
				if ctx.Value(administratorKey{}) == "first" {
					close(firstWrote)
					select {
					case <-secondDone:
					case <-ctx.Done():
						return ctx.Err()
					}
				}
			}
			return nil
		},
	})
	coordinator, err := configurationcoordination.New(writer, writer, configurationcoordination.Authority{
		Namespace: authority.Namespace, Name: authority.Name, UID: authority.UID})
	if err != nil {
		t.Fatal(err)
	}
	portal := kube.NewClient(writer)
	portal.SetConfigurationCoordination(observingCoordination{Client: coordinator, beforeRecovery: func(ctx context.Context) {
		// The second request read the policy before the first one wrote;
		// it recovers once that write took effect.
		if ctx.Value(administratorKey{}) == "second" {
			close(secondWaits)
			select {
			case <-firstWrote:
			case <-ctx.Done():
			}
		}
	}})
	h := &AdminPolicyHandler{Kube: portal}
	req := validPolicyRequest()
	req.Name, req.UID, req.ResourceVersion = "", string(current.UID), current.ResourceVersion
	req.Harnesses.Allowed = []api.AgentType{api.AgentTypeHermes}
	raw, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	logs := captureLogs(t)
	send := func(administrator string) *httptest.ResponseRecorder {
		server := audited(auth.Claims{Alias: administrator + "-admin", IsAdmin: true}, func(routes *APIMux) {
			routes.HandleChange("PUT /api/v1/admin/policies/{name}", AgentPolicyChange("admin.policy.update", NameFromPath), h.UpdatePolicy)
		})
		r := httptest.NewRequest(http.MethodPut, "/api/v1/admin/policies/standard", bytes.NewReader(raw))
		r.Header.Set("Content-Type", "application/json")
		r = r.WithContext(context.WithValue(ctx, administratorKey{}, administrator))
		w := httptest.NewRecorder()
		server.ServeHTTP(w, r)
		return w
	}
	second := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		w := send("second")
		close(secondDone)
		second <- w
	}()
	select {
	case <-secondWaits:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	first := send("first")
	observer := <-second
	if observer.Code != http.StatusOK || first.Code != http.StatusServiceUnavailable || !strings.Contains(first.Body.String(), "policy_change_unavailable") {
		t.Fatalf("second request: %d %s; first request: %d %s", observer.Code, observer.Body.String(), first.Code, first.Body.String())
	}
	outcomes := map[string]string{}
	for _, entry := range auditEntries(t, logs) {
		if !reflect.DeepEqual(entry.Fields, []string{"harnesses"}) || entry.Action != "admin.policy.update" {
			t.Fatalf("unexpected audit line: %s", entry.raw)
		}
		outcomes[entry.Actor.Alias] = entry.Outcome
	}
	if want := map[string]string{"second-admin": auditObserved, "first-admin": auditSucceeded}; !reflect.DeepEqual(outcomes, want) {
		t.Fatalf("outcomes %v, want %v: %s", outcomes, want, logs.String())
	}
	updated := &api.AgentPolicy{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(stored), updated); err != nil || len(updated.Spec.Harnesses.Allowed) != 1 ||
		updated.Spec.Harnesses.Allowed[0] != api.AgentTypeHermes || writes.Load() != 1 {
		t.Fatalf("the policy: %+v %v, %d writes", updated.Spec.Harnesses, err, writes.Load())
	}
}
