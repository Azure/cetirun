// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

//go:build envtest

package controller

import (
	"context"
	"errors"
	"reflect"
	"slices"
	"strings"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxcoordination"
	"github.com/Azure/CetiRun/app/internal/instanceinitialization"
	"github.com/go-logr/logr"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/discovery"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestRetainedReplacementDeniedSuspensionAPIServer(t *testing.T) {
	ctrl.SetLogger(logr.Discard())
	for _, kind := range []string{"hermes", "openclaw"} {
		t.Run(kind, func(t *testing.T) {
			h := newNativeStartAPIHarnessConfigured(t, true, true, corev1.ReadWriteOncePod, kind, nil)
			namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
				Name:        instanceNamespace(h.agent.Name),
				Annotations: map[string]string{instanceinitialization.RetainedOwnerAnnotation: retainedOriginalUID},
			}}
			h.create(t, namespace)
			h.create(t, &corev1.Secret{ObjectMeta: metav1.ObjectMeta{
				Name: "original-secret", Namespace: namespace.Name,
			}, Data: map[string][]byte{"token": []byte("synthetic-original")}})
			snapshot := retainedPolicyNamespaceSnapshot(t, h, namespace.Name)
			assertRetained := func() {
				t.Helper()
				current := &corev1.Namespace{}
				if err := h.admin.Get(h.ctx, client.ObjectKeyFromObject(namespace), current); err != nil ||
					!reflect.DeepEqual(namespace, current) {
					t.Fatalf("retained namespace identity or metadata changed: %v", err)
				}
				if !reflect.DeepEqual(snapshot, retainedPolicyNamespaceSnapshot(t, h, namespace.Name)) {
					t.Fatal("retained namespace contents changed")
				}
			}

			// A non-nil interface whose every method fails if called: neither a
			// live policy hold nor replacement deletion may enter Helm.
			noHelm := &struct {
				HelmInstaller
				SandboxHelmInstaller
			}{}
			h.r.HelmClient = noHelm
			h.r.SandboxPreparation.Installer = noHelm
			before := h.current(t)
			suspended := before.DeepCopy()
			suspended.Spec.Suspended = true
			if err := h.member.Patch(h.ctx, suspended,
				client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
				t.Fatal("request suspension through served admission:", err)
			}

			// Tighten a valid policy through its normal coordination protocol
			// before the replacement's first reconcile, not by forging status.
			team := &api.Team{}
			if err := h.admin.Get(h.ctx, client.ObjectKey{Name: suspended.Spec.Team}, team); err != nil {
				t.Fatal(err)
			}
			policy := &api.AgentPolicy{}
			if err := h.admin.Get(h.ctx, client.ObjectKey{Name: team.Spec.AgentPolicyRef}, policy); err != nil {
				t.Fatal(err)
			}
			denying := policy.DeepCopy()
			denying.Spec.ModelAccess.SharedModels.Allowed = nil
			denying.Spec.ModelAccess.GatewayBudget = nil
			store := h.r.SandboxNativeCoordination
			ticket, err := store.AcquireConfigurationChange(h.ctx, policy, denying)
			if err != nil {
				t.Fatal(err)
			}
			ticket, err = store.BeginChange(h.ctx, ticket)
			if err != nil {
				t.Fatal(err)
			}
			adapter, err := sandboxcoordination.NewKubernetesChangeAdapter(h.admin, h.admin, policy, denying)
			if err != nil {
				t.Fatal(err)
			}
			if err := h.admin.Update(h.ctx, denying); err != nil {
				t.Fatal("submit stricter policy through served admission:", err)
			}
			if _, err := store.ReconcileChange(h.ctx, ticket, adapter); err != nil {
				t.Fatal("tighten policy through served admission:", err)
			}
			policies := &AgentPolicyReconciler{Client: h.kube, APIReader: h.kube,
				Source: h.r.SandboxPreparation.Configuration, NativeExecution: true}
			if _, err := policies.Reconcile(h.ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(policy)}); err != nil {
				t.Fatal(err)
			}

			for range 4 {
				if _, err := h.reconcile(); err != nil {
					t.Fatal("reconcile pre-bootstrap policy denial:", err)
				}
				if h.current(t).Status.Phase == api.PhaseSuspended {
					break
				}
			}
			held := h.current(t)
			if !held.Spec.Suspended || held.Status.Phase != api.PhaseSuspended ||
				held.Generation <= before.Generation || held.Status.ObservedGeneration != held.Generation ||
				held.Status.Policy == nil || held.Status.Policy.Phase != "Denied" ||
				held.Status.Policy.ObservedGeneration != held.Generation {
				t.Fatalf("controller did not acknowledge denied suspension: generation=%d status=%+v", held.Generation, held.Status)
			}
			for _, name := range []string{api.ConditionReady, api.ConditionPodReady, api.ConditionSandboxReady, api.ConditionIngressReady} {
				condition := apimeta.FindStatusCondition(held.Status.Conditions, name)
				if condition == nil || condition.Status != metav1.ConditionFalse || condition.Reason != "Suspended" ||
					condition.ObservedGeneration != held.Generation {
					t.Fatalf("missing current-generation suspension acknowledgement: %s %+v", name, condition)
				}
				t.Logf("%s=%s reason=%s observedGeneration=%d", name, condition.Status, condition.Reason, condition.ObservedGeneration)
			}
			t.Logf("controller status: phase=%s generation=%d observedGeneration=%d policy=%s",
				held.Status.Phase, held.Generation, held.Status.ObservedGeneration, held.Status.Policy.Phase)
			if !slices.Contains(held.Finalizers, api.SandboxHoldFinalizer) ||
				slices.Contains(held.Finalizers, api.SandboxBootstrapFinalizer) ||
				slices.Contains(held.Finalizers, api.SandboxPreparationFinalizer) ||
				held.Status.Namespace != "" || held.Status.HelmReleaseName != "" || held.Status.Sandbox != nil {
				t.Fatalf("denied replacement acquired execution evidence: finalizers=%v status=%+v", held.Finalizers, held.Status)
			}
			for _, key := range []client.ObjectKey{h.r.sandboxBootstrapKey(held), h.r.sandboxPreparationKey(held)} {
				if err := h.admin.Get(h.ctx, key, &corev1.ConfigMap{}); !apierrors.IsNotFound(err) {
					t.Fatalf("pre-bootstrap policy denial created a receipt at %s: %v", key, err)
				}
			}
			if len(h.gateway.generated) != 0 {
				t.Fatal("pre-bootstrap policy denial issued a Gateway key")
			}
			assertRetained()

			if err := h.member.Delete(h.ctx, held, client.Preconditions{UID: &held.UID, ResourceVersion: &held.ResourceVersion}); err != nil {
				t.Fatal(err)
			}
			guard := interceptor.NewClient(h.kube, interceptor.Funcs{
				Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
					if key.Namespace == namespace.Name {
						t.Fatalf("deletion read retained contents: %T %s", object, key)
					}
					return c.Get(ctx, key, object, options...)
				},
				List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, options ...client.ListOption) error {
					opts := &client.ListOptions{}
					opts.ApplyOptions(options)
					if opts.Namespace == namespace.Name {
						t.Fatalf("deletion listed retained contents: %T", list)
					}
					return c.List(ctx, list, options...)
				},
				Patch: func(ctx context.Context, c client.WithWatch, object client.Object, patch client.Patch, options ...client.PatchOption) error {
					agent, ok := object.(*api.Agent)
					if !ok || agent.UID != held.UID {
						t.Fatalf("deletion patched another lifetime: %T", object)
					}
					return c.Patch(ctx, object, patch, options...)
				},
				Create: func(context.Context, client.WithWatch, client.Object, ...client.CreateOption) error {
					t.Fatal("deletion attempted CREATE")
					return nil
				},
				Update: func(context.Context, client.WithWatch, client.Object, ...client.UpdateOption) error {
					t.Fatal("deletion attempted UPDATE")
					return nil
				},
				Delete: func(context.Context, client.WithWatch, client.Object, ...client.DeleteOption) error {
					t.Fatal("deletion attempted DELETE")
					return nil
				},
				DeleteAllOf: func(context.Context, client.WithWatch, client.Object, ...client.DeleteAllOfOption) error {
					t.Fatal("deletion attempted DELETE collection")
					return nil
				},
				SubResourceCreate: func(context.Context, client.Client, string, client.Object, client.Object, ...client.SubResourceCreateOption) error {
					t.Fatal("deletion attempted subresource CREATE")
					return nil
				},
				SubResourceUpdate: func(context.Context, client.Client, string, client.Object, ...client.SubResourceUpdateOption) error {
					t.Fatal("deletion attempted subresource UPDATE")
					return nil
				},
				SubResourcePatch: func(ctx context.Context, c client.Client, subresource string, object client.Object, patch client.Patch, options ...client.SubResourcePatchOption) error {
					agent, ok := object.(*api.Agent)
					if !ok || agent.UID != held.UID || subresource != "status" {
						t.Fatalf("deletion patched another lifetime's subresource: %T %s", object, subresource)
					}
					return c.SubResource(subresource).Patch(ctx, object, patch, options...)
				},
			})
			restart := func() {
				h.r = &AgentReconciler{
					Client: guard, APIReader: guard, OperatorNamespace: h.r.OperatorNamespace, HelmClient: noHelm,
					SandboxNativeCoordination: h.r.SandboxNativeCoordination,
					AIGateway:                 h.r.AIGateway, aiGatewayClientFactory: h.r.aiGatewayClientFactory,
				}
			}
			restart()
			cleanupFailure := errors.New("synthetic Gateway cleanup unavailable")
			h.gateway.deleteErr = cleanupFailure
			if _, err := h.reconcile(); !errors.Is(err, cleanupFailure) {
				t.Fatalf("expected external cleanup failure, got %v", err)
			}
			for _, finalizer := range held.Finalizers {
				if !slices.Contains(h.current(t).Finalizers, finalizer) {
					t.Fatal("failed cleanup lost", finalizer)
				}
			}
			assertRetained()
			restart()
			h.gateway.deleteErr = nil
			if _, err := h.reconcile(); err != nil {
				t.Fatal("served admission rejected deletion of denied pre-bootstrap suspension:", err)
			}
			if err := h.admin.Get(h.ctx, client.ObjectKeyFromObject(held), &api.Agent{}); !apierrors.IsNotFound(err) {
				t.Fatal("replacement remains Terminating:", err)
			}
			agents := &api.AgentList{}
			if err := h.admin.List(h.ctx, agents); err != nil || len(agents.Items) != 0 {
				t.Fatalf("replacement still consumes name/quota: %v %+v", err, agents.Items)
			}
			if !slices.Equal(h.gateway.deletedAliases, []string{aiGatewayKeyAlias(held)}) || len(h.gateway.deletedTokens) != 0 {
				t.Fatal("external cleanup did not target only the replacement alias")
			}
			assertRetained()
		})
	}
}

// Include every served, listable namespaced resource, not just the seeded Secret.
func retainedPolicyNamespaceSnapshot(t *testing.T, h *nativeStartAPIHarness, namespace string) map[schema.GroupVersionKind][]unstructured.Unstructured {
	t.Helper()
	discoveryClient, err := discovery.NewDiscoveryClientForConfig(h.localHelm.config)
	if err != nil {
		t.Fatal(err)
	}
	resources, err := discoveryClient.ServerPreferredNamespacedResources()
	if err != nil {
		t.Fatal(err)
	}
	result := map[schema.GroupVersionKind][]unstructured.Unstructured{}
	for _, group := range resources {
		version, err := schema.ParseGroupVersion(group.GroupVersion)
		if err != nil {
			t.Fatal(err)
		}
		for _, resource := range group.APIResources {
			if !resource.Namespaced || strings.Contains(resource.Name, "/") || !slices.Contains(resource.Verbs, "list") {
				continue
			}
			list := &unstructured.UnstructuredList{}
			list.SetGroupVersionKind(version.WithKind(resource.Kind + "List"))
			if err := h.admin.List(h.ctx, list, client.InNamespace(namespace)); err != nil {
				t.Fatalf("snapshot retained %s: %v", resource.Name, err)
			}
			result[list.GroupVersionKind()] = list.Items
		}
	}
	return result
}
