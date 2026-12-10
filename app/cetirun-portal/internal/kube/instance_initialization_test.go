// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestCreateInstanceConflictPreservesResources(t *testing.T) {
	for _, withNamespace := range []bool{false, true} {
		t.Run(fmt.Sprintf("namespace=%v", withNamespace), func(t *testing.T) {
			ctx := context.Background()
			instance := sampleInstance()
			namespace := newInstanceNamespace("cetirun-alice", "alice")
			gateway := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: namespace.Name, Name: "gateway-token"},
				Data: map[string][]byte{"OPENCLAW_GATEWAY_TOKEN": []byte("dummy-original"), "CETIRUN_AUTH_KEY": []byte("dummy-session")}}
			tailscale := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: namespace.Name, Name: "tailscale-auth"},
				Data: map[string][]byte{"TAILSCALE_AUTH_KEY": []byte("dummy-original")}}
			objects := []client.Object{instance}
			if withNamespace {
				objects = append(objects, namespace, gateway, tailscale)
			}
			storage := newFakeClient(objects...)
			writes := 0
			guarded := interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
				Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
					if _, agent := obj.(*api.Agent); !agent {
						writes++
					}
					return c.Create(ctx, obj, opts...)
				},
				Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
					writes++
					return c.Update(ctx, obj, opts...)
				},
				Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
					writes++
					return c.Patch(ctx, obj, patch, opts...)
				},
			})
			_, err := NewClient(guarded, guarded.Create).CreateInstance(ctx, "alice", "Alice", "", "alice@example.com", "", api.HarnessSpec{}, "dummy-new", "dummy-new", "")
			if !IsAlreadyExists(err) || writes != 0 {
				t.Fatalf("duplicate creation must not write dependent resources: writes=%d err=%v", writes, err)
			}
			if withNamespace {
				for _, expected := range []*corev1.Secret{gateway, tailscale} {
					actual := &corev1.Secret{}
					if err := storage.Get(ctx, client.ObjectKeyFromObject(expected), actual); err != nil || !reflect.DeepEqual(actual.Data, expected.Data) {
						t.Fatalf("existing Secret changed: %v", err)
					}
				}
			}
		})
	}
}

func TestCreateInstanceConcurrentRequestsKeepWinningCredentials(t *testing.T) {
	ctx := context.Background()
	storage := newFakeClient()
	type result struct {
		value string
		err   error
	}
	const count = 12
	results := make(chan result, count)
	start := make(chan struct{})
	for i := range count {
		go func() {
			<-start
			value := fmt.Sprintf("dummy-%d", i)
			_, err := NewClient(storage, storage.Create).CreateInstance(ctx, "alice", "Alice", "", "alice@example.com", "alice-example", api.HarnessSpec{}, value, value, "")
			results <- result{value, err}
		}()
	}
	close(start)
	winner := ""
	for range count {
		got := <-results
		if got.err == nil {
			if winner != "" {
				t.Fatal("multiple requests created the same Agent")
			}
			winner = got.value
		} else if !IsAlreadyExists(got.err) {
			t.Fatalf("unexpected create error: %v", got.err)
		}
	}
	if winner == "" {
		t.Fatal("no request created the Agent")
	}
	portal := NewClient(storage)
	gateway, err := portal.GetGatewayToken(ctx, "cetirun-alice-example", "gateway-token")
	if err != nil || gateway != winner {
		t.Fatalf("gateway credentials do not belong to the winning request: %v", err)
	}
	tailscale, err := portal.GetTailscaleAuthKey(ctx, "cetirun-alice-example", "tailscale-auth")
	if err != nil || tailscale != winner {
		t.Fatalf("tailscale credentials do not belong to the winning request: %v", err)
	}
}

func TestCreateInstanceInitializationOrdering(t *testing.T) {
	ctx := context.Background()
	storage := newFakeClient()
	var operations []string
	guarded := interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
		Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
			switch typed := obj.(type) {
			case *api.Agent:
				if _, pending := typed.Annotations[api.AnnotationInitializationPending]; !pending {
					t.Fatal("Agent must hold provisioning before credential initialization")
				}
				operations = append(operations, "agent")
			case *corev1.Namespace:
				agent := &api.Agent{}
				if err := c.Get(ctx, client.ObjectKey{Name: "alice"}, agent); err != nil ||
					len(typed.OwnerReferences) != 1 || typed.OwnerReferences[0].UID != agent.UID || agent.UID == "" {
					t.Fatalf("namespace must be created with the persisted Agent owner: %v", err)
				}
				operations = append(operations, "namespace")
			case *corev1.Secret:
				operations = append(operations, typed.Name)
			}
			return c.Create(ctx, obj, opts...)
		},
		Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			if _, agent := obj.(*api.Agent); agent {
				operations = append(operations, "ready")
			}
			return c.Patch(ctx, obj, patch, opts...)
		},
	})
	instance, err := NewClient(guarded, guarded.Create).CreateInstance(ctx, "alice", "Alice", "", "alice@example.com", "", api.HarnessSpec{}, "dummy-gateway", "dummy-tailscale", "",
		CreateInstanceOptions{Annotations: map[string]string{"example.com/note": "preserved"}})
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(operations, []string{"agent", "namespace", "gateway-token", "tailscale-auth", "ready"}) {
		t.Fatalf("unexpected initialization order: %v", operations)
	}
	if _, pending := instance.Annotations[api.AnnotationInitializationPending]; pending ||
		instance.Annotations["example.com/note"] != "preserved" {
		t.Fatal("initialization did not clear its marker while preserving other annotations")
	}
}

func TestCreateInstanceInitializationFailuresStayPending(t *testing.T) {
	for _, failure := range []string{"namespace", "gateway-token", "tailscale-auth", "ready"} {
		t.Run(failure, func(t *testing.T) {
			ctx := context.Background()
			storage := newFakeClient()
			guarded := interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
				Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
					_, namespace := obj.(*corev1.Namespace)
					if namespace && failure == "namespace" || obj.GetName() == failure {
						return apierrors.NewForbidden(corev1.Resource("secrets"), obj.GetName(), errors.New("synthetic initialization denial"))
					}
					return c.Create(ctx, obj, opts...)
				},
				Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
					if failure == "ready" {
						return fmt.Errorf("synthetic readiness failure")
					}
					return c.Patch(ctx, obj, patch, opts...)
				},
			})
			_, err := NewClient(guarded, guarded.Create).CreateInstance(ctx, "alice", "Alice", "", "", "", api.HarnessSpec{}, "dummy-gateway", "dummy-tailscale", "")
			if !errors.Is(err, ErrInstanceInitializationFailed) {
				t.Fatalf("initialization failure was not surfaced: %v", err)
			}
			instance, err := NewClient(storage).GetInstance(ctx, "alice")
			if err != nil || instance.Annotations[api.AnnotationInitializationPending] != "true" {
				t.Fatalf("failed initialization must keep provisioning blocked: %v", err)
			}
		})
	}
}

func TestCreateInstanceNeverUpdatesConcurrentSecret(t *testing.T) {
	for _, name := range []string{"gateway-token", "tailscale-auth"} {
		t.Run(name, func(t *testing.T) {
			ctx := context.Background()
			storage := newFakeClient()
			guarded := interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
				Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
					if secret, ok := obj.(*corev1.Secret); ok && secret.Name == name {
						existing := secret.DeepCopy()
						existing.Data = map[string][]byte{"example": []byte("dummy-original")}
						if err := c.Create(ctx, existing); err != nil {
							return err
						}
					}
					return c.Create(ctx, obj, opts...)
				},
			})
			_, err := NewClient(guarded, guarded.Create).CreateInstance(ctx, "alice", "Alice", "", "", "", api.HarnessSpec{}, "dummy-new", "dummy-new", "")
			if !errors.Is(err, ErrInstanceInitializationFailed) || !apierrors.IsAlreadyExists(err) {
				t.Fatalf("expected initialization conflict: %v", err)
			}
			got := &corev1.Secret{}
			if err := storage.Get(ctx, client.ObjectKey{Namespace: "cetirun-alice", Name: name}, got); err != nil ||
				!reflect.DeepEqual(got.Data, map[string][]byte{"example": []byte("dummy-original")}) {
				t.Fatalf("concurrent Secret was changed: %v", err)
			}
		})
	}
}
