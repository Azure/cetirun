// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"errors"
	"net/http"
	"reflect"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/aigateway"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

func TestReconciledSandboxCatalogOutage(t *testing.T) {
	for _, kind := range []string{"openclaw", "hermes", "custom"} {
		for _, phase := range []string{"ready", "initializing"} {
			t.Run(kind+"/"+phase, func(t *testing.T) {
				ctx := context.Background()
				configure := configureRolloutStableIngress(t, kind)
				if kind == "custom" {
					configure = withCommonCustom(t, "chat")
				}
				f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, kind, true, false, configure, withReconciledCoordination(t))
				if phase == "ready" {
					settleReadyForTest(t, f)
				}
				f.reconcileOK(t)
				before, workload := f.current(t), f.workload(t)
				if phase == "initializing" && before.Status.Phase != api.PhaseProvisioning ||
					phase == "ready" && (before.Status.Phase != api.PhaseReady || before.Status.Policy.Phase != "Applied") ||
					ptr.Deref(workload.Spec.Replicas, 0) != 1 {
					t.Fatal("fixture did not reach the expected phase with one replica")
				}
				// The regular ten-minute verification can be the first failed call.
				before.Status.AIGateway.LastVerifiedTime = &metav1.Time{Time: time.Now().Add(-10 * time.Minute)}
				if err := f.kube.Status().Update(ctx, before); err != nil {
					t.Fatal(err)
				}
				team := &api.Team{}
				if err := f.kube.Get(ctx, client.ObjectKey{Name: before.Spec.Team}, team); err != nil {
					t.Fatal(err)
				}
				team.Status.Compatibility = &api.TeamCompatibilityStatus{}
				if err := f.kube.Status().Update(ctx, team); err != nil {
					t.Fatal(err)
				}
				token := aigateway.Token(f.gateway.generated[0].Key)
				key := f.gateway.keys[token]
				key.Spend = ptr.To(2.5)
				stages := f.installer.stages
				gateway := &policyLimitBlockRecorder{fakeAIGateway: f.gateway}
				f.r.aiGatewayClientFactory = func(context.Context) (aiGatewayKeyClient, error) { return gateway, nil }
				gateway.listErr = &aigateway.APIError{StatusCode: http.StatusServiceUnavailable}
				var version string
				for attempt := range 3 {
					if attempt == 1 {
						gateway.getErr = gateway.listErr
					}
					f.r = restartEntraReconciler(f.r)
					calls := gateway.listCalls
					result, err := f.reconcile()
					current := f.current(t)
					condition := meta.FindStatusCondition(current.Status.Conditions, api.ConditionAIGatewayReady)
					if err != nil || result.RequeueAfter != 15*time.Second || gateway.listCalls == calls ||
						current.Status.Phase != before.Status.Phase || current.Status.AccessURL != before.Status.AccessURL ||
						!reflect.DeepEqual(current.Status.Policy, before.Status.Policy) || !reflect.DeepEqual(current.Status.AIGateway, before.Status.AIGateway) ||
						f.workload(t).ResourceVersion != workload.ResourceVersion || gateway.blocks != 0 || key.Blocked {
						t.Fatalf("catalog outage disturbed the running workload: phase=%s policy=%s replicas=%d blocks=%d result=%v err=%v",
							current.Status.Phase, current.Status.Policy.Phase, *f.workload(t).Spec.Replicas, gateway.blocks, result, err)
					}
					if condition == nil || condition.Status != metav1.ConditionUnknown || condition.Reason != "VerificationUnavailable" ||
						(version != "" && current.ResourceVersion != version) {
						t.Fatalf("catalog wait was missing or rewritten: %+v", condition)
					}
					version = current.ResourceVersion
				}
				gateway.listErr, gateway.getErr = nil, nil
				f.reconcileOK(t)
				after := f.current(t)
				if !meta.IsStatusConditionTrue(after.Status.Conditions, api.ConditionAIGatewayReady) ||
					f.workload(t).UID != workload.UID || !reflect.DeepEqual(f.workload(t).Spec, workload.Spec) ||
					after.Status.Phase != before.Status.Phase || f.installer.stages != stages ||
					after.Status.AIGateway.KeyID != before.Status.AIGateway.KeyID || gateway.keys[token] != key ||
					key.Blocked || gateway.blocks != 0 || *key.Spend != 2.5 || len(gateway.generated) != 1 {
					t.Fatalf("recovery did not retain the original workload and key: phase=%s blocks=%d", after.Status.Phase, gateway.blocks)
				}
			})
		}
	}
}

func TestReconciledSandboxCatalogOutageAfterUnrelatedPoolEdit(t *testing.T) {
	for _, tc := range []struct {
		name         string
		refreshFirst bool
	}{
		{"before successful reconcile", false},
		{"after successful reconcile", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newSandboxRuntimeFixtureForAgent(t, true, nil, true, "openclaw", true, false,
				withFlexMultiPoolRuntime(t, "flex-site-a"), withReconciledCoordination(t))
			settleReadyForTest(t, f)
			f.reconcileOK(t)
			before, workload := f.current(t), f.workload(t)
			key := f.gateway.keys[aigateway.Token(f.gateway.generated[0].Key)]
			if before.Status.Phase != api.PhaseReady || ptr.Deref(workload.Spec.Replicas, 0) != 1 || key.Blocked {
				t.Fatal("pool A must start Ready with one replica and an active key")
			}

			updateContainerPlatformForTest(t, f.r, f.kube, func(document *SandboxPlatformConfiguration) {
				pool := document.Pools["flex-site-b"]
				pool.Platform.Topology.Revision += "-updated"
				document.Pools["flex-site-b"] = pool
			})
			if tc.refreshFirst {
				f.reconcileOK(t)
			}
			calls := f.gateway.listCalls
			f.gateway.listErr = &aigateway.APIError{StatusCode: http.StatusServiceUnavailable}
			result, err := f.reconcile()
			agent, current := f.current(t), f.workload(t)
			if err != nil || f.gateway.listCalls == calls {
				t.Fatalf("expected reconciliation to handle a catalog 503: calls=%d err=%v", f.gateway.listCalls-calls, err)
			}
			if current.UID != workload.UID || !reflect.DeepEqual(current.Spec.Template, workload.Spec.Template) {
				t.Fatal("editing pool B replaced the pool A StatefulSet or changed its Pod template")
			}
			if !tc.refreshFirst {
				if agent.Status.Phase != api.PhasePending || ptr.Deref(current.Spec.Replicas, -1) != 0 ||
					agent.Status.AccessURL != "" || !key.Blocked {
					t.Fatalf("stale platform ConfigMap did not trigger a hold: phase=%s replicas=%d blocked=%t",
						agent.Status.Phase, ptr.Deref(current.Spec.Replicas, -1), key.Blocked)
				}
				return
			}
			condition := meta.FindStatusCondition(agent.Status.Conditions, api.ConditionAIGatewayReady)
			if agent.Status.Phase != api.PhaseReady || ptr.Deref(current.Spec.Replicas, 0) != 1 ||
				key.Blocked || result.RequeueAfter != 15*time.Second || condition == nil ||
				condition.Status != metav1.ConditionUnknown || condition.Reason != "VerificationUnavailable" {
				t.Fatalf("expected the refreshed workload to stay Ready during the retry: %+v, %+v", result, condition)
			}
		})
	}
}

func TestReconciledSandboxCatalogOutageStillHolds(t *testing.T) {
	for _, change := range []string{
		"deadline", "stale verification", "missing Sandbox evidence", "Agent generation", "Team routers", "policy limits",
		"revocation", "Gateway settings", "model removed", "model removed during pricing failure", "forbidden",
		"router withdrawn during owner setup", "key owner changed during owner setup",
	} {
		t.Run(change, func(t *testing.T) {
			ctx := context.Background()
			f := readyPolicyRateLimitFixture(t, "openclaw", true)
			f.reconcileOK(t)
			f.gateway.listErr = &aigateway.APIError{StatusCode: http.StatusServiceUnavailable}
			f.reconcileOK(t)
			agent := f.current(t)
			if agent.Status.Phase != api.PhaseReady {
				t.Fatal("unchanged Agent should wait for the catalog")
			}
			switch change {
			case "deadline", "stale verification", "missing Sandbox evidence":
				switch change {
				case "deadline":
					condition := meta.FindStatusCondition(agent.Status.Conditions, api.ConditionAIGatewayReady)
					condition.LastTransitionTime = metav1.NewTime(time.Now().Add(-10 * time.Minute))
				case "stale verification":
					agent.Status.AIGateway.LastVerifiedTime = &metav1.Time{Time: time.Now().Add(-time.Hour)}
				case "missing Sandbox evidence":
					agent.Status.Sandbox = nil
				}
				if err := f.kube.Status().Update(ctx, agent); err != nil {
					t.Fatal(err)
				}
			case "Agent generation":
				agent.Spec.RestartRequestID = "unverified-restart"
				agent.Generation++
				if err := f.kube.Update(ctx, agent); err != nil {
					t.Fatal(err)
				}
			case "Team routers":
				team := &api.Team{}
				if err := f.kube.Get(ctx, client.ObjectKey{Name: agent.Spec.Team}, team); err != nil {
					t.Fatal(err)
				}
				team.Spec.ModelRouters = []api.TeamModelRouter{testRouter("new-router", testSharedModelOne, testSharedModelOne, testSharedModelOne)}
				team.Generation++
				if err := f.kube.Update(ctx, team); err != nil {
					t.Fatal(err)
				}
			case "policy limits", "revocation":
				policy := &api.AgentPolicy{}
				if err := f.kube.Get(ctx, client.ObjectKey{Name: agent.Status.Policy.EffectivePolicyRef.Name}, policy); err != nil {
					t.Fatal(err)
				}
				if change == "revocation" {
					policy.Spec.ModelAccess.SharedModels.Allowed = nil
				} else {
					policy.Spec.ModelAccess.RateLimits = exampleRateLimits()
				}
				policy.Generation++
				if err := f.kube.Update(ctx, policy); err != nil {
					t.Fatal(err)
				}
				policies := &AgentPolicyReconciler{Client: f.kube, APIReader: f.kube, NativeExecution: true,
					Source: f.r.SandboxPreparation.Configuration}
				if _, err := policies.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(policy)}); err != nil {
					t.Fatal(err)
				}
			case "Gateway settings":
				f.r.AIGateway.URL = "http://replacement.platform.svc:4000"
			case "model removed", "model removed during pricing failure":
				if change == "model removed during pricing failure" {
					f.gateway.blockErr = f.gateway.listErr
				}
				f.gateway.listErr, f.gateway.shared = nil, nil
			case "forbidden":
				f.gateway.listErr = &aigateway.APIError{StatusCode: http.StatusForbidden}
			case "router withdrawn during owner setup", "key owner changed during owner setup":
				f.gateway.listErr = nil
				f.gateway.teamErr = &aigateway.APIError{StatusCode: http.StatusInternalServerError}
				if change == "router withdrawn during owner setup" {
					f.gateway.shared = append(f.gateway.shared, wideSharedModel())
					setRouter(t, f.gateway, testSharedModelOne, aigateway.Router{Models: []aigateway.RouterModel{tierModel("SIMPLE", testWideModel)}})
				} else {
					f.gateway.keys[aigateway.Token(f.gateway.generated[0].Key)].UserID = "another-user"
				}
			}
			f.r = restartEntraReconciler(f.r)
			f.reconcileOK(t)
			held := f.current(t)
			key := f.gateway.keys[aigateway.Token(f.gateway.generated[0].Key)]
			if held.Status.Phase == api.PhaseReady || held.Status.AccessURL != "" || !key.Blocked ||
				ptr.Deref(f.workload(t).Spec.Replicas, 1) != 0 || len(f.gateway.generated) != 1 {
				t.Fatalf("catalog wait bypassed the hold: phase=%s key blocked=%t", held.Status.Phase, key.Blocked)
			}
			if change == "revocation" && held.Status.Policy.Phase != "Denied" {
				t.Fatalf("explicit revocation reported as %s", held.Status.Policy.Phase)
			}
		})
	}
}

func TestReconciledSandboxGatewayVerificationOutage(t *testing.T) {
	for _, failure := range []string{"pricing", "key", "team", "user", "membership"} {
		t.Run(failure, func(t *testing.T) {
			f := readyPolicyRateLimitFixture(t, "openclaw", true)
			f.reconcileOK(t)
			workload := f.workload(t)
			key := f.gateway.keys[aigateway.Token(f.gateway.generated[0].Key)]
			switch failure {
			case "pricing":
				f.gateway.blockErr = &aigateway.APIError{StatusCode: http.StatusServiceUnavailable}
			case "key":
				f.gateway.getErr = &aigateway.APIError{StatusCode: http.StatusServiceUnavailable}
			case "team":
				f.gateway.teamErr = &aigateway.APIError{StatusCode: http.StatusInternalServerError}
			case "user":
				f.gateway.userErr = &aigateway.APIError{StatusCode: http.StatusInternalServerError}
			case "membership":
				f.gateway.memberErr = &aigateway.APIError{StatusCode: http.StatusInternalServerError}
			}
			for range 2 {
				f.r = restartEntraReconciler(f.r)
				result, err := f.reconcile()
				agent := f.current(t)
				if err != nil || result.RequeueAfter != 15*time.Second || agent.Status.Phase != api.PhaseReady ||
					agent.Status.Policy.Phase != "Applied" || f.workload(t).ResourceVersion != workload.ResourceVersion || key.Blocked {
					t.Fatalf("%s outage disrupted the workload: result=%v err=%v", failure, result, err)
				}
			}
			f.gateway.blockErr, f.gateway.getErr = nil, nil
			f.gateway.teamErr, f.gateway.userErr, f.gateway.memberErr = nil, nil, nil
			f.reconcileOK(t)
			if !meta.IsStatusConditionTrue(f.current(t).Status.Conditions, api.ConditionAIGatewayReady) || key.Blocked ||
				f.workload(t).ResourceVersion != workload.ResourceVersion || len(f.gateway.generated) != 1 {
				t.Fatal("recovery changed the workload or key")
			}
		})
	}
}

func TestReconciledSandboxCatalogOutageRespectsBlockedKey(t *testing.T) {
	f := readyPolicyRateLimitFixture(t, "openclaw", true)
	f.reconcileOK(t)
	key := f.gateway.keys[aigateway.Token(f.gateway.generated[0].Key)]
	key.Blocked = true
	f.gateway.listErr = &aigateway.APIError{StatusCode: http.StatusServiceUnavailable}
	_, err := f.reconcile()
	if err == nil || !key.Blocked || aiGatewayOperatorOwnedBlock(f.current(t).Status.AIGateway.Reason) ||
		ptr.Deref(f.workload(t).Spec.Replicas, 1) != 0 {
		t.Fatal("catalog outage ignored or adopted an administrator block")
	}
}

func TestReconciledSandboxCatalogOutageCannotStartAgent(t *testing.T) {
	f, _ := newUnreconciledSandboxRuntimeFixture(t, true, nil, true, "openclaw", true, false)
	f.gateway.listErr = &aigateway.APIError{StatusCode: http.StatusServiceUnavailable}
	f.reconcileOK(t)
	agent := f.current(t)
	if f.gateway.listCalls == 0 || len(f.gateway.generated) != 0 || f.installer.stages != 0 ||
		agent.Status.Policy.Phase != "Pending" || meta.IsStatusConditionTrue(agent.Status.Conditions, api.ConditionReady) {
		t.Fatal("first start bypassed the live catalog check")
	}
}

func TestReconciledSandboxGatewayWaitRequiresDurableStatus(t *testing.T) {
	f := readyPolicyRateLimitFixture(t, "openclaw", true)
	f.reconcileOK(t)
	f.gateway.listErr = &aigateway.APIError{StatusCode: http.StatusServiceUnavailable}
	failure := errors.New("synthetic status write failure")
	f.r.Client = &aiGatewayNthStatusErrorClient{Client: f.kube, failAt: 1, err: failure}
	_, err := f.reconcile()
	if !errors.Is(err, failure) || ptr.Deref(f.workload(t).Spec.Replicas, 1) != 0 ||
		!f.gateway.keys[aigateway.Token(f.gateway.generated[0].Key)].Blocked {
		t.Fatalf("an unrecorded wait skipped the hold: %v", err)
	}
}

type gatewayReadbackOutage struct{ *fakeAIGateway }

func (g *gatewayReadbackOutage) GetKey(ctx context.Context, token string) (*aigateway.Key, error) {
	key, err := g.fakeAIGateway.GetKey(ctx, token)
	if err == nil {
		g.getErr = &aigateway.APIError{StatusCode: http.StatusServiceUnavailable}
		g.listErr = g.getErr
	}
	return key, err
}

func TestReconciledSandboxGatewayReadbackOutage(t *testing.T) {
	for _, scenario := range []string{"unchanged", "key update"} {
		t.Run(scenario, func(t *testing.T) {
			f := readyPolicyRateLimitFixture(t, "openclaw", true)
			f.reconcileOK(t)
			gateway := &gatewayReadbackOutage{f.gateway}
			f.r.aiGatewayClientFactory = func(context.Context) (aiGatewayKeyClient, error) { return gateway, nil }
			if scenario == "key update" {
				gateway.keys[aigateway.Token(gateway.generated[0].Key)].Models = []string{"old-group"}
			}
			updates := len(gateway.updates)
			_, err := f.reconcile()
			replicas := ptr.Deref(f.workload(t).Spec.Replicas, 1)
			if scenario == "key update" {
				if len(gateway.updates) == updates || !errors.Is(err, gateway.getErr) || replicas != 0 {
					t.Fatalf("unconfirmed key update kept the workload: replicas=%d err=%v", replicas, err)
				}
			} else if err != nil || len(gateway.updates) != updates || replicas != 1 || f.current(t).Status.Phase != api.PhaseReady {
				t.Fatalf("read-only verification interrupted the workload: replicas=%d err=%v", replicas, err)
			}
		})
	}
}
