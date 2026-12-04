// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"errors"
	"reflect"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/internal/instanceinitialization"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestRetainedNamespaceRejectsNewInstanceWithOrWithoutCredentials(t *testing.T) {
	for _, token := range []string{"", "dummy-requested"} {
		t.Run(map[bool]string{true: "without-credentials", false: "with-credentials"}[token == ""], func(t *testing.T) {
			ctx := context.Background()
			namespace := retainedInitializationNamespace()
			secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "gateway-token", Namespace: namespace.Name},
				Data: map[string][]byte{"OPENCLAW_GATEWAY_TOKEN": []byte("dummy-retained")}}
			storage := newFakeClient(namespace, secret)
			portal := NewClient(storage, storage.Create)
			_, err := portal.CreateInstance(ctx, "alice", "Alice", "", "", "", api.HarnessSpec{}, token, "", "")
			if !errors.Is(err, instanceinitialization.ErrNamespaceRetained) {
				t.Fatalf("new Agent accepted retained namespace: %v", err)
			}
			if _, err := portal.GetInstance(ctx, "alice"); !IsNotFound(err) {
				t.Fatalf("retained-name rejection reserved an Agent: %v", err)
			}
			current := &corev1.Secret{}
			if err := storage.Get(ctx, client.ObjectKeyFromObject(secret), current); err != nil ||
				!reflect.DeepEqual(current.Data, secret.Data) {
				t.Fatalf("retained credential changed: %v", err)
			}
		})
	}
}

func TestRetainedNamespaceRejectsCredentialEditsAndDiagnostics(t *testing.T) {
	ctx := context.Background()
	agent := sampleInstance()
	agent.UID = "replacement-agent"
	agent.Status.Namespace = "cetirun-alice"
	storage := newFakeClient(agent, retainedInitializationNamespace())
	portal := NewClient(storage)
	token := "dummy-new"
	if _, err := portal.UpdateInstanceByName(ctx, agent.Name, UpdateInstanceOpts{GatewayToken: &token}); !errors.Is(err, instanceinitialization.ErrNamespaceRetained) {
		t.Fatalf("credential edit accepted a retained namespace: %v", err)
	}
	if _, err := portal.GetInstanceDiagnosticNamespace(ctx, agent); !errors.Is(err, instanceinitialization.ErrNamespaceRetained) {
		t.Fatalf("diagnostics accepted a retained namespace: %v", err)
	}
	secrets := &corev1.SecretList{}
	if err := storage.List(ctx, secrets); err != nil || len(secrets.Items) != 0 {
		t.Fatalf("blocked edit created credentials: %v", err)
	}
}

func TestNamespaceCreationRaceRechecksRetention(t *testing.T) {
	ctx := context.Background()
	storage := newFakeClient()
	guarded := interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
		Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
			if _, namespace := obj.(*corev1.Namespace); namespace {
				if err := c.Create(ctx, retainedInitializationNamespace()); err != nil {
					return err
				}
			}
			return c.Create(ctx, obj, opts...)
		},
	})
	if err := NewClient(guarded).ensureNamespace(ctx, "cetirun-alice", "alice"); !errors.Is(err, instanceinitialization.ErrNamespaceRetained) {
		t.Fatalf("AlreadyExists race bypassed the retention guard: %v", err)
	}
}

func retainedInitializationNamespace() *corev1.Namespace {
	return &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
		Name: "cetirun-alice", UID: "retained-namespace",
		Annotations: map[string]string{instanceinitialization.RetainedOwnerAnnotation: "original-agent"},
	}}
}
