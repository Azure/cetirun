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
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/helm"
	"github.com/Azure/CetiRun/app/internal/instanceinitialization"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestRetainedReplacementBootstrapHoldAPIServer(t *testing.T) {
	for _, kind := range []string{"hermes", "openclaw"} {
		t.Run(kind, func(t *testing.T) {
			// Real Agent defaulting/validation, controller SA/RBAC and finalizer
			// updates; only platform declarations and Gateway are synthetic.
			h := newNativeStartAPIHarnessConfigured(t, true, true, corev1.ReadWriteOncePod, kind, nil)
			namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
				Name:        instanceNamespace(h.agent.Name),
				Annotations: map[string]string{instanceinitialization.RetainedOwnerAnnotation: retainedOriginalUID},
			}}
			h.create(t, namespace)
			secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "original-secret", Namespace: namespace.Name},
				Data: map[string][]byte{"token": []byte("synthetic-original")}}
			h.create(t, secret)
			// Chart-contract preparation is local; no install is permitted.
			h.installer = &nativeSandboxInstaller{kube: h.kube, chart: h.localHelm.chart}
			h.r.HelmClient = &sharedSandboxInstaller{nativeSandboxInstaller: h.installer,
				beforeApply: func(*helm.PreparedRelease) error {
					t.Fatal("retained replacement reached Helm apply")
					return nil
				}}
			var bootstrapErr error
			for range 4 {
				_, bootstrapErr = h.reconcile()
				if slices.Contains(h.current(t).Finalizers, api.SandboxHoldFinalizer) {
					break
				}
			}
			held := h.current(t)
			if !slices.Contains(held.Finalizers, api.SandboxHoldFinalizer) ||
				slices.Contains(held.Finalizers, api.SandboxBootstrapFinalizer) ||
				slices.Contains(held.Finalizers, api.SandboxPreparationFinalizer) ||
				held.Status.Namespace != "" || held.Status.HelmReleaseName != "" || held.Status.Sandbox != nil {
				t.Fatalf("failed bootstrap did not persist a pre-execution hold: %+v %+v", held.Finalizers, held.Status)
			}
			if bootstrapErr == nil || !strings.Contains(bootstrapErr.Error(), "existing namespaces are not adopted") ||
				h.installer.stages != 0 {
				t.Fatalf("expected actual retained-namespace bootstrap failure, got %v", bootstrapErr)
			}
			for _, key := range []client.ObjectKey{h.r.sandboxBootstrapKey(held), h.r.sandboxPreparationKey(held)} {
				if err := h.admin.Get(h.ctx, key, &corev1.ConfigMap{}); !apierrors.IsNotFound(err) {
					t.Fatalf("failed pre-execution bootstrap created a receipt: %v", err)
				}
			}
			// Neither an owner nor the controller may turn this live hold into
			// execution by dropping it. Deletion's metadata-only release is distinct.
			for _, c := range []client.Client{h.member, h.kube} {
				changed := held.DeepCopy()
				changed.Finalizers = slices.DeleteFunc(changed.Finalizers, func(f string) bool { return f == api.SandboxHoldFinalizer })
				if err := c.Patch(h.ctx, changed, client.MergeFromWithOptions(held, client.MergeFromWithOptimisticLock{})); !apierrors.IsForbidden(err) {
					t.Fatalf("live hold release without execution evidence was not denied: %v", err)
				}
			}
			if err := h.member.Delete(h.ctx, held, client.Preconditions{UID: &held.UID, ResourceVersion: &held.ResourceVersion}); err != nil {
				t.Fatal(err)
			}
			guard := interceptor.NewClient(h.kube, interceptor.Funcs{
				Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
					if key.Namespace == namespace.Name {
						t.Fatalf("cleanup read retained namespace contents: %T %s", object, key)
					}
					return c.Get(ctx, key, object, options...)
				},
				List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, options ...client.ListOption) error {
					opts := &client.ListOptions{}
					opts.ApplyOptions(options)
					if opts.Namespace == namespace.Name {
						t.Fatalf("cleanup listed retained namespace contents: %T", list)
					}
					return c.List(ctx, list, options...)
				},
				Patch: func(ctx context.Context, c client.WithWatch, object client.Object, patch client.Patch, options ...client.PatchOption) error {
					agent, ok := object.(*api.Agent)
					if !ok || agent.UID != held.UID {
						t.Fatalf("cleanup patched another lifetime: %T", object)
					}
					return c.Patch(ctx, object, patch, options...)
				},
				Create: func(context.Context, client.WithWatch, client.Object, ...client.CreateOption) error {
					t.Fatal("cleanup attempted CREATE")
					return nil
				},
				Update: func(context.Context, client.WithWatch, client.Object, ...client.UpdateOption) error {
					t.Fatal("cleanup attempted UPDATE")
					return nil
				},
				Delete: func(context.Context, client.WithWatch, client.Object, ...client.DeleteOption) error {
					t.Fatal("cleanup attempted DELETE")
					return nil
				},
			})
			h.r.Client, h.r.APIReader = guard, guard
			h.r.HelmClient = nil
			h.gateway.deleteErr = errors.New("synthetic Gateway cleanup unavailable")
			if _, err := h.reconcile(); err == nil {
				t.Fatal("failed external cleanup released the hold")
			}
			for _, finalizer := range []string{api.Finalizer, api.SandboxHoldFinalizer} {
				if !slices.Contains(h.current(t).Finalizers, finalizer) {
					t.Fatal("failed cleanup lost", finalizer)
				}
			}
			// A fresh reconciler must recover entirely from persisted evidence.
			h.r = &AgentReconciler{
				Client: guard, APIReader: guard, OperatorNamespace: h.r.OperatorNamespace,
				SandboxNativeCoordination: h.r.SandboxNativeCoordination,
				AIGateway:                 h.r.AIGateway, aiGatewayClientFactory: h.r.aiGatewayClientFactory,
			}
			h.gateway.deleteErr = nil
			if _, err := h.reconcile(); err != nil {
				t.Fatal("served admission rejected safe deleting hold cleanup:", err)
			}
			if err := h.admin.Get(h.ctx, client.ObjectKeyFromObject(held), &api.Agent{}); !apierrors.IsNotFound(err) {
				t.Fatal("replacement remains Terminating:", err)
			}
			agents := &api.AgentList{}
			if err := h.admin.List(h.ctx, agents); err != nil || len(agents.Items) != 0 {
				t.Fatalf("replacement still consumes name/quota: %v %+v", err, agents.Items)
			}
			for _, before := range []client.Object{namespace, secret} {
				after := before.DeepCopyObject().(client.Object)
				if err := h.admin.Get(h.ctx, client.ObjectKeyFromObject(before), after); err != nil || !reflect.DeepEqual(before, after) {
					t.Fatalf("retained lifetime changed: %T %v", before, err)
				}
			}
			secrets := &corev1.SecretList{}
			if err := h.admin.List(h.ctx, secrets, client.InNamespace(namespace.Name)); err != nil ||
				len(secrets.Items) != 1 || secrets.Items[0].UID != secret.UID {
				t.Fatalf("retained contents gained credentials or Helm releases: %v", err)
			}
		})
	}
}
