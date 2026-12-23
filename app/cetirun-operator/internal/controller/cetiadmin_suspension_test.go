// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"errors"
	"reflect"
	"strings"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/aigateway"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/cetiadmin"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/helm"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

type cetiAdminUpgradeHelm struct {
	*cetiAdminTestHelm
	upgrade func() error
}

func (h *cetiAdminUpgradeHelm) InstallOrUpgrade(_, _ string, _ *helm.PreparedRelease) error {
	return h.upgrade()
}

func newCetiAdminKeyUpgrade(t *testing.T) (*cetiAdminFixture, *fakeAIGateway, string) {
	t.Helper()
	f := newCetiAdminFixture(t)
	f.config.Model.Default = testSharedModelOne
	f.updateConfig()
	f.converge()
	r := f.r.Runtime
	r.CetiAdmin, r.EventRecorder = f.r, record.NewFakeRecorder(100)
	r.ConnectionsMCPBrokerServiceAccount = "broker"
	gateway := newFakeAIGateway()
	r.aiGatewayClientFactory = func(context.Context) (aiGatewayKeyClient, error) { return gateway, nil }
	request := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(f.agent())}
	for range 3 {
		if _, err := r.Reconcile(f.ctx, request); err != nil {
			t.Fatal(err)
		}
		if f.helm.installCalled {
			break
		}
	}
	if !f.helm.installCalled || len(gateway.generated) != 1 {
		t.Fatalf("expected an installation with one key, got %+v", f.agent().Status.Conditions)
	}
	token := aigateway.Token(gateway.generated[0].Key)
	key := gateway.keys[token]
	key.MaxBudget, key.Spend, key.BudgetDuration = ptr.To(71.0), ptr.To(4.75), "7d"
	key.BudgetResetAt = ptr.To(time.Date(2030, 2, 1, 0, 0, 0, 0, time.UTC))
	f.r.OperatorImage, f.r.ChartVersion = "registry.example.com/operator:0.1.1-test.2", "0.1.1-test.2"
	r.ChartVersion = f.r.ChartVersion
	f.converge()
	if agent := f.agent(); agent.Spec.Suspended || !key.Blocked || agent.Status.AIGateway.Reason != aiGatewayReasonSuspended {
		t.Fatalf("upgrade did not stop the managed Agent: %+v", agent.Status.AIGateway)
	}
	f.helm.installCalled = false
	return f, gateway, token
}

func TestCetiAdminUpgradeGatewayKey(t *testing.T) {
	for _, tc := range []struct {
		name                                 string
		timeout, stop, emergency, lostReason bool
	}{
		{name: "normal"},
		{name: "timeout", timeout: true},
		{name: "stop during timeout", timeout: true, stop: true},
		{name: "emergency block during timeout", timeout: true, stop: true, emergency: true},
		{name: "unknown block", lostReason: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f, gateway, token := newCetiAdminKeyUpgrade(t)
			r, key := f.r.Runtime, gateway.keys[token]
			reset := *key.BudgetResetAt
			request := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(f.agent())}
			if tc.lostReason {
				agent := f.agent()
				agent.Status.AIGateway.Reason = ""
				if err := f.kube.Status().Update(f.ctx, agent); err != nil {
					t.Fatal(err)
				}
			}
			if tc.timeout {
				r.HelmClient = &cetiAdminUpgradeHelm{f.helm, func() error {
					if key.Blocked {
						t.Fatal("upgrade started with the key still blocked")
					}
					if !tc.stop {
						return context.DeadlineExceeded
					}
					if tc.emergency {
						key.Blocked = true
					}
					// The installation controller stops CetiAdmin when admission
					// fails while Helm is waiting for the pre-upgrade Job.
					ready := f.r.AdmissionReady
					unavailable := errors.New("admission unavailable")
					f.r.AdmissionReady = func(context.Context) error { return unavailable }
					if err := f.run(); !errors.Is(err, unavailable) {
						t.Fatalf("expected a stop on admission failure, got %v", err)
					}
					f.r.AdmissionReady = ready
					if !key.Blocked {
						t.Fatal("installation stop left the key active")
					}
					return context.DeadlineExceeded
				}}
				if _, err := r.Reconcile(f.ctx, request); !errors.Is(err, context.DeadlineExceeded) {
					t.Fatalf("expected a pre-upgrade timeout, got %v", err)
				}
				if status := f.agent().Status.AIGateway; status.Blocked != tc.stop ||
					aiGatewayOperatorOwnedBlock(status.Reason) != (tc.stop && !tc.emergency) {
					t.Fatalf("incorrect block ownership after timeout: %+v", status)
				}
				r.HelmClient = f.helm
				f.converge()
			}
			if _, err := r.Reconcile(f.ctx, request); err != nil {
				t.Fatal(err)
			}
			status := f.agent().Status.AIGateway
			if tc.emergency || tc.lostReason {
				if !key.Blocked || !status.Blocked || status.Routed || status.Reason != aiGatewayReasonKeyBlocked || f.helm.installCalled {
					t.Fatalf("upgrade did not respect an external block: %+v", status)
				}
			} else if !f.helm.installCalled || key.Blocked || status.Blocked || !status.Routed || status.Reason != "" ||
				status.BudgetUSD != "71" || status.SpendUSD != "4.75" || status.BudgetDuration != "7d" ||
				status.BudgetResetAt == nil || !status.BudgetResetAt.Time.Equal(reset) {
				t.Fatalf("upgrade did not recover the original key: %+v", status)
			}
			if len(gateway.generated) != 1 || len(gateway.deletedTokens)+len(gateway.deletedAliases) != 0 ||
				gateway.keys[token] != key || status.KeyID != token[:aiGatewayKeyIDLength] || status.KeyAlias != gateway.generated[0].Alias ||
				ptr.Deref(key.MaxBudget, 0) != 71 || ptr.Deref(key.Spend, 0) != 4.75 || key.BudgetDuration != "7d" ||
				key.BudgetResetAt == nil || !key.BudgetResetAt.Equal(reset) {
				t.Fatal("upgrade changed the original key or its accounting")
			}
		})
	}
}

func TestCetiAdminStopBeforeResumeStatus(t *testing.T) {
	f, gateway, token := newCetiAdminKeyUpgrade(t)
	r, resuming := f.r.Runtime, f.agent()
	if err := r.reconcileAIGateway(f.ctx, resuming, true); err != nil || gateway.keys[token].Blocked {
		t.Fatalf("resume did not unblock the key: %v", err)
	}
	if _, err := f.r.stop(f.ctx, f.state()); err != nil || !gateway.keys[token].Blocked {
		t.Fatalf("stop did not block the key: %v", err)
	}
	if err := r.updateStatus(f.ctx, resuming); !apierrors.IsConflict(err) {
		t.Fatalf("the old resume could overwrite the new stop: %v", err)
	}
	if status := f.agent().Status.AIGateway; !status.Blocked || status.Routed || status.Reason != aiGatewayReasonSuspended {
		t.Fatalf("lost the new suspension receipt: %+v", status)
	}
}

func TestCetiAdminAgentDisabledReconcile(t *testing.T) {
	for _, reason := range []string{"Disabled", "UserSuspended"} {
		t.Run(reason, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			f.converge()
			f.r.Runtime.CetiAdmin = f.r
			agent, state := f.agent(), f.state()
			value := "sk-" + strings.Repeat("x", 43)
			token := aigateway.Token(value)
			gateway := newFakeAIGateway()
			gateway.keys[token] = &aigateway.Key{Alias: aiGatewayKeyAlias(agent), MaxBudget: ptr.To(10.25), BudgetDuration: "1mo"}
			f.r.Runtime.aiGatewayClientFactory = func(context.Context) (aiGatewayKeyClient, error) { return gateway, nil }
			f.seed(&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: aiGatewayKeySecretName, Namespace: state.Namespace.Name,
				Labels: map[string]string{aiGatewayAgentUIDLabel: string(agent.UID)}}, Data: map[string][]byte{aiGatewayKeySecretField: []byte(value)}})
			agent.Status.AIGateway = &api.AIGatewayStatus{KeyID: token, BudgetUSD: "10.25", SpendUSD: "2.50", Routed: true}
			if err := f.kube.Status().Update(f.ctx, agent); err != nil {
				t.Fatal(err)
			}
			workload := &appsv1.StatefulSet{ObjectMeta: metav1.ObjectMeta{
				Name: instanceServiceName(agent.Name), Namespace: state.Namespace.Name,
				OwnerReferences: []metav1.OwnerReference{*metav1.NewControllerRef(agent, api.GroupVersion.WithKind("Agent"))},
			}, Spec: appsv1.StatefulSetSpec{Replicas: ptr.To(int32(1))}}
			f.seed(workload)
			home := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: "home", Namespace: state.Namespace.Name}}
			f.seed(home)
			homeUID := home.UID
			if reason == "Disabled" {
				f.config.Enabled = false
				f.updateConfig()
			} else {
				agent.Spec.Suspended = true
				if err := f.kube.Update(f.ctx, agent); err != nil {
					t.Fatal(err)
				}
			}
			if err := f.run(); err != nil {
				t.Fatal(err)
			}
			if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(workload), workload); err != nil {
				t.Fatal(err)
			}
			if ptr.Deref(workload.Spec.Replicas, -1) != 0 {
				t.Fatal("CetiAdmin workload was not stopped")
			}
			if f.result.RequeueAfter == 0 {
				t.Fatal("unobserved workload stop was not requeued")
			}
			workload.Status.ObservedGeneration = workload.Generation
			if err := f.kube.Status().Update(f.ctx, workload); err != nil {
				t.Fatal(err)
			}
			if err := f.run(); err != nil || f.result != (ctrl.Result{}) {
				t.Fatalf("stopped installation keeps retrying: result=%+v err=%v", f.result, err)
			}
			if state := f.state(); state.Phase != cetiadmin.PhaseDisabled || state.Reason != reason {
				t.Fatalf("installation did not settle: phase=%s reason=%s", state.Phase, state.Reason)
			}
			f.noBindings()

			request := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
			if result, err := f.r.Runtime.Reconcile(f.ctx, request); err != nil || result != (ctrl.Result{}) {
				t.Fatalf("disabled Agent keeps retrying: result=%+v err=%v", result, err)
			}
			stopped := f.agent()
			ready := meta.FindStatusCondition(stopped.Status.Conditions, api.ConditionReady)
			if stopped.Status.Phase != api.PhaseSuspended || ready == nil || ready.Status != metav1.ConditionFalse || ready.Reason != "CetiAdminDisabled" {
				t.Fatalf("disabled Agent status does not explain the stop: %+v", stopped.Status)
			}
			if stopped.UID != agent.UID || !reflect.DeepEqual(stopped.Spec, agent.Spec) || stopped.Status.AccessURL != "" {
				t.Fatal("disable changed the retained Agent or kept its route")
			}
			if !gateway.keys[token].Blocked || !stopped.Status.AIGateway.Blocked || stopped.Status.AIGateway.Routed ||
				stopped.Status.AIGateway.KeyID != token || stopped.Status.AIGateway.SpendUSD != "2.50" ||
				len(gateway.generated) != 0 || len(gateway.deletedTokens) != 0 || ptr.Deref(gateway.keys[token].MaxBudget, 0) != 10.25 {
				t.Fatal("disable did not block and retain the existing Gateway key")
			}
			for range 3 {
				if err := f.run(); err != nil || f.result != (ctrl.Result{}) {
					t.Fatalf("settled installation keeps retrying: result=%+v err=%v", f.result, err)
				}
				if result, err := f.r.Runtime.Reconcile(f.ctx, request); err != nil || result != (ctrl.Result{}) {
					t.Fatalf("settled Agent keeps retrying: result=%+v err=%v", result, err)
				}
				if current := f.agent(); current.ResourceVersion != stopped.ResourceVersion {
					t.Fatal("installation and Agent controllers keep rewriting the stopped status")
				}
			}
			if err := f.kube.Get(f.ctx, client.ObjectKeyFromObject(home), home); err != nil || home.UID != homeUID {
				t.Fatal("disable did not retain HOME", err)
			}
			if current := f.state(); current.RecordUID != state.RecordUID || current.Agent != state.Agent {
				t.Fatal("disable replaced the installation record")
			}
			imitation := stopped.DeepCopy()
			imitation.UID = "another-agent-uid"
			if _, handled, err := f.r.BindingForAgent(f.ctx, imitation); handled || err != nil {
				t.Fatalf("a same-name Agent was treated as the retained installation: handled=%v err=%v", handled, err)
			}
			pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "late-writer", Namespace: state.Namespace.Name},
				Status: corev1.PodStatus{Phase: corev1.PodRunning}}
			f.seed(pod)
			if err := f.run(); err != nil || f.result.RequeueAfter == 0 {
				t.Fatalf("retained installation ignored a live writer: result=%+v err=%v", f.result, err)
			}
			pod.Status.Phase = corev1.PodSucceeded
			if err := f.kube.Status().Update(f.ctx, pod); err != nil {
				t.Fatal(err)
			}
			if err := f.run(); err != nil || f.result != (ctrl.Result{}) {
				t.Fatalf("confirmed stop keeps retrying: result=%+v err=%v", f.result, err)
			}

			f.config.Enabled = true
			f.updateConfig()
			stopped.Spec.Suspended = false
			if err := f.kube.Update(f.ctx, stopped); err != nil {
				t.Fatal(err)
			}
			queued := f.r.EnqueueRuntimeAccess(f.ctx, f.source)
			if len(queued) != 1 || queued[0] != request {
				t.Fatalf("source change did not wake the retained Agent: %+v", queued)
			}
			f.converge()
			if binding, handled, err := f.r.BindingForAgent(f.ctx, f.agent()); err != nil || !handled || binding.ServiceAccountUsername() == "" {
				t.Fatalf("resume did not restore the retained binding: handled=%v err=%v", handled, err)
			}
		})
	}
}

func TestCetiAdminPauseAlreadyStoppedAgent(t *testing.T) {
	f := newCetiAdminFixture(t)
	f.converge()
	agent := f.agent()
	agent.Spec.Suspended = true
	if err := f.kube.Update(f.ctx, agent); err != nil {
		t.Fatal(err)
	}
	if err := f.run(); err != nil || f.result != (ctrl.Result{}) {
		t.Fatalf("already stopped installation keeps retrying: result=%+v err=%v", f.result, err)
	}
	if state := f.state(); state.Phase != cetiadmin.PhaseDisabled || state.Reason != "UserSuspended" {
		t.Fatalf("installation did not settle: phase=%s reason=%s", state.Phase, state.Reason)
	}
}

func TestCetiAdminAgentBindingFailuresDoNotReturnRequeue(t *testing.T) {
	for _, failure := range []string{"installing", "stopping", "blocked", "failed", "configuration-changing", "operator-upgrade", "runtime-upgrade", "admission", "conflict"} {
		t.Run(failure, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			f.converge()
			f.r.Runtime.CetiAdmin = f.r
			object, state, err := f.r.readState(f.ctx)
			if err != nil {
				t.Fatal(err)
			}
			switch failure {
			case "installing":
				state.Phase, state.Hold = cetiadmin.PhaseInstalling, true
			case "stopping":
				state.Phase, state.Hold, state.Reason = cetiadmin.PhaseStopping, true, "Disabled"
			case "blocked":
				state.Phase, state.Hold = cetiadmin.PhaseBlocked, true
			case "failed":
				state.Phase, state.Hold, state.Reason = cetiadmin.PhaseDisabled, true, "ReconcileFailed"
			case "configuration-changing":
				state.Phase, state.Hold, state.Reason = cetiadmin.PhaseDisabled, true, "ConfigurationChanging"
			case "operator-upgrade":
				f.r.OperatorImage = "registry.example.com/operator:next"
			case "runtime-upgrade":
				f.r.ChartVersion = "0.1.1-test.2"
			case "admission":
				f.r.AdmissionReady = func(context.Context) error { return errors.New("admission unavailable") }
			case "conflict":
				f.config.Model.Default = "changed-model"
				f.updateConfig()
			}
			if err := f.r.saveState(f.ctx, object, state); err != nil {
				t.Fatal(err)
			}
			if result, err := f.r.Runtime.Reconcile(f.ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(f.agent())}); err == nil || result != (ctrl.Result{}) {
				t.Fatalf("binding failure must return only an error: result=%+v err=%v", result, err)
			}
		})
	}
}

func TestCetiAdminAgentDisabledKeepsStopFailures(t *testing.T) {
	for _, failure := range []string{"workload", "gateway"} {
		t.Run(failure, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			f.converge()
			f.r.Runtime.CetiAdmin = f.r
			f.config.Enabled = false
			f.updateConfig()
			if err := f.run(); err != nil {
				t.Fatal(err)
			}
			f.getError = func(key client.ObjectKey, object client.Object) error {
				if _, ok := object.(*appsv1.StatefulSet); ok && failure == "workload" {
					return errors.New("workload read unavailable")
				}
				if key.Name == aiGatewayKeySecretName && failure == "gateway" {
					return errors.New("Gateway key unavailable")
				}
				return nil
			}
			if result, err := f.r.Runtime.Reconcile(f.ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(f.agent())}); err == nil || result != (ctrl.Result{}) {
				t.Fatalf("disabled state hid a stop failure: result=%+v err=%v", result, err)
			}
		})
	}
}

func TestCetiAdminStopWaitsForOtherHandoffsOnlyWhenDisabled(t *testing.T) {
	for _, change := range []string{"operator upgrade", "disable"} {
		t.Run(change, func(t *testing.T) {
			f := newCetiAdminFixture(t)
			f.converge()
			other, _ := f.target("other-agent", "ordinary-team", api.AgentTypeHermes, true)
			other.Spec.Suspended = true
			other.Spec.Helm.Maintenance = &api.HelmMaintenanceRequest{RequestID: "maintenance-other-agent", ExpectedRevision: 1}
			other.Generation++
			if err := f.kube.Update(f.ctx, other); err != nil {
				t.Fatal(err)
			}
			if change == "disable" {
				f.config.Enabled = false
				f.updateConfig()
			} else {
				f.r.OperatorImage, f.r.ChartVersion = "registry.example.com/operator:0.1.1-test.2", "0.1.1-test.2"
			}
			var last error
			for range 16 {
				last = f.run()
			}
			state := f.state()
			if change == "disable" {
				if (state.Phase == cetiadmin.PhaseDisabled && state.Reason == "Disabled") || last == nil || !strings.Contains(last.Error(), "unresolved Helm maintenance") {
					t.Fatalf("CetiAdmin was disabled while another Agent had an unresolved Helm maintenance handoff: phase %s, reason %s, error %v", state.Phase, state.Reason, last)
				}
				return
			}
			if !state.Bootstrapped || !state.CanRun() || state.OperatorImage != f.r.OperatorImage {
				t.Fatalf("an operator upgrade waited for the handoff of another Agent: phase %s, reason %s", state.Phase, state.Reason)
			}
		})
	}
}
