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
	"github.com/Azure/CetiRun/app/internal/registryauth"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestCredentialEditRequiresExistingBoundNamespace(t *testing.T) {
	for _, scenario := range []string{
		"missing", "no-namespace-uid", "no-agent-uid", "ownerless", "foreign-uid", "foreign-name",
		"foreign-kind", "foreign-api", "multiple-owners", "foreign-annotation", "deleting",
		"initialization-namespace-replaced", "status-namespace-mismatch",
	} {
		t.Run(scenario, func(t *testing.T) {
			agent := sampleInstance()
			namespace := credentialEditNamespace(agent)
			switch scenario {
			case "no-namespace-uid":
				namespace.UID = ""
			case "no-agent-uid":
				agent.UID = ""
			case "ownerless":
				namespace.OwnerReferences = nil
				namespace.Labels = map[string]string{"app.kubernetes.io/instance": agent.Name}
				namespace.Annotations = map[string]string{diagnosticAgentUIDAnnotation: string(agent.UID)}
			case "foreign-uid":
				namespace.OwnerReferences[0].UID = "other-uid"
			case "foreign-name":
				namespace.OwnerReferences[0].Name = "other"
			case "foreign-kind":
				namespace.OwnerReferences[0].Kind = "Team"
			case "foreign-api":
				namespace.OwnerReferences[0].APIVersion = "example.com/v1"
			case "multiple-owners":
				namespace.OwnerReferences = append(namespace.OwnerReferences, registryauth.Owner(agent))
			case "foreign-annotation":
				namespace.Annotations = map[string]string{diagnosticAgentUIDAnnotation: "other-uid"}
			case "deleting":
				namespace.DeletionTimestamp = ptr.To(metav1.Now())
				namespace.Finalizers = []string{"example.com/deletion"}
			case "initialization-namespace-replaced":
				agent.Annotations = map[string]string{api.AnnotationInitializationNamespaceUID: "previous-namespace"}
			case "status-namespace-mismatch":
				agent.Status.Namespace = "cetirun-other"
			}
			objects := []client.Object{agent}
			if scenario != "missing" {
				objects = append(objects, namespace)
			}
			storage := newFakeClient(objects...).(client.WithWatch)
			writes := 0
			portal := NewClient(interceptor.NewClient(storage, credentialEditWriteCounter(&writes)))
			_, err := portal.UpdateInstanceByName(context.Background(), agent.Name, UpdateInstanceOpts{GatewayToken: ptr.To("dummy-new")})
			if !errors.Is(err, ErrInstanceChanged) || writes != 0 {
				t.Fatalf("unsafe edit: writes=%d error=%v", writes, err)
			}
			if _, applied := Applied(err); applied {
				t.Fatal("rejected edit reported applied fields")
			}
		})
	}
}

func TestDelayedCredentialEditCannotRecreateNamespace(t *testing.T) {
	for _, replacementBeforeReturn := range []bool{false, true} {
		t.Run(fmt.Sprintf("replacement-before-lookup-returns=%v", replacementBeforeReturn), func(t *testing.T) {
			ctx := context.Background()
			agent := sampleInstance()
			namespace := credentialEditNamespace(agent)
			storage := newFakeClient(agent, namespace).(client.WithWatch)
			writes, authorized, delayed := 0, false, false
			createReplacement := func() *api.Agent {
				t.Helper()
				result, err := NewClient(storage, storage.Create).CreateInstance(ctx, "alice", "Alice", "", "", "", api.HarnessSpec{}, "dummy-replacement", "", "")
				if err != nil {
					t.Fatalf("old edit prevented replacement initialization: %v", err)
				}
				return result
			}
			funcs := credentialEditWriteCounter(&writes)
			var replacement *api.Agent
			funcs.Get = func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
				if _, ok := obj.(*corev1.Namespace); ok && !delayed {
					delayed = true
					if !authorized {
						t.Fatal("namespace lookup did not follow old Agent authorization")
					}
					// Return an old snapshot after both old resources are gone.
					if err := c.Get(ctx, key, obj, opts...); err != nil {
						return err
					}
					if err := c.Delete(ctx, agent); err != nil {
						return err
					}
					if err := c.Delete(ctx, namespace); err != nil {
						return err
					}
					if replacementBeforeReturn {
						replacement = createReplacement()
					}
					return nil
				}
				return c.Get(ctx, key, obj, opts...)
			}
			portal := NewClient(interceptor.NewClient(storage, funcs))
			_, err := portal.UpdateInstanceByName(ctx, agent.Name, UpdateInstanceOpts{
				GatewayToken: ptr.To("dummy-stale"), TailscaleAuthKey: ptr.To("dummy-stale-tailscale"),
				Authorize: func(current *api.Agent) error {
					authorized = true
					if current.UID != agent.UID {
						t.Fatal("replacement Agent reached old authorization callback")
					}
					return nil
				},
			})
			if !errors.Is(err, ErrInstanceChanged) || !delayed || writes != 0 {
				t.Fatalf("delayed edit wrote resources: writes=%d delayed=%v error=%v", writes, delayed, err)
			}
			if !replacementBeforeReturn {
				if err := storage.Get(ctx, client.ObjectKeyFromObject(namespace), &corev1.Namespace{}); !apierrors.IsNotFound(err) {
					t.Fatalf("old edit left an ownerless namespace: %v", err)
				}
				replacement = createReplacement()
			}
			current := &corev1.Namespace{}
			if err := storage.Get(ctx, client.ObjectKeyFromObject(namespace), current); err != nil ||
				len(current.OwnerReferences) != 1 || current.OwnerReferences[0].UID != replacement.UID {
				t.Fatalf("replacement namespace is not bound: %v", err)
			}
			secrets := &corev1.SecretList{}
			if err := storage.List(ctx, secrets); err != nil || len(secrets.Items) != 1 ||
				string(secrets.Items[0].Data["OPENCLAW_GATEWAY_TOKEN"]) != "dummy-replacement" {
				t.Fatalf("old edit left credentials: %v", err)
			}
		})
	}
}

func TestCredentialEditRechecksIdentityAfterSecretLookup(t *testing.T) {
	for _, exists := range []bool{false, true} {
		for _, scenario := range []string{"namespace-replaced", "owner-removed", "foreign-owner", "agent-replaced", "agent-changed", "agent-deleting", "pending", "authorization-revoked"} {
			t.Run(fmt.Sprintf("existing-secret=%v/%s", exists, scenario), func(t *testing.T) {
				ctx := context.Background()
				agent := sampleInstance()
				namespace := credentialEditNamespace(agent)
				secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "tailscale-auth", Namespace: namespace.Name, UID: "original-secret"},
					Data: map[string][]byte{"TAILSCALE_AUTH_KEY": []byte("dummy-original")}}
				objects := []client.Object{agent, namespace}
				if exists {
					objects = append(objects, secret)
				}
				storage := newFakeClient(objects...).(client.WithWatch)
				writes, changed := 0, false
				forbidden := errors.New("synthetic authorization revoked")
				funcs := credentialEditWriteCounter(&writes)
				funcs.Get = func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
					err := c.Get(ctx, key, obj, opts...)
					if _, ok := obj.(*corev1.Secret); !ok || changed {
						return err
					}
					changed = true
					ns := &corev1.Namespace{}
					current := &api.Agent{}
					if err := c.Get(ctx, client.ObjectKeyFromObject(namespace), ns); err != nil {
						t.Fatal(err)
					}
					if err := c.Get(ctx, client.ObjectKeyFromObject(agent), current); err != nil {
						t.Fatal(err)
					}
					switch scenario {
					case "namespace-replaced":
						if err := c.Delete(ctx, ns); err != nil {
							t.Fatal(err)
						}
						ns.UID, ns.ResourceVersion = "replacement-namespace", ""
						if err := c.Create(ctx, ns); err != nil {
							t.Fatal(err)
						}
					case "owner-removed", "foreign-owner":
						if scenario == "owner-removed" {
							ns.OwnerReferences = nil
						} else {
							ns.OwnerReferences[0].UID = "foreign-agent"
						}
						if err := c.Update(ctx, ns); err != nil {
							t.Fatal(err)
						}
					case "agent-replaced":
						if err := c.Delete(ctx, current); err != nil {
							t.Fatal(err)
						}
						current.UID, current.ResourceVersion = "replacement-agent", ""
						if err := c.Create(ctx, current); err != nil {
							t.Fatal(err)
						}
					case "agent-changed", "pending", "agent-deleting":
						current.Annotations = map[string]string{"example.com/change": "true"}
						if scenario == "pending" {
							current.Annotations[api.AnnotationInitializationPending] = "true"
						}
						if scenario == "agent-deleting" {
							current.Finalizers = []string{api.Finalizer}
						}
						if err := c.Update(ctx, current); err != nil {
							t.Fatal(err)
						}
						if scenario == "agent-deleting" {
							if err := c.Delete(ctx, current); err != nil {
								t.Fatal(err)
							}
						}
					}
					return err
				}
				portal := NewClient(interceptor.NewClient(storage, funcs))
				_, err := portal.UpdateInstanceByName(ctx, agent.Name, UpdateInstanceOpts{
					TailscaleAuthKey: ptr.To("dummy-requested"), Authorize: func(*api.Agent) error {
						if changed && scenario == "authorization-revoked" {
							return forbidden
						}
						return nil
					},
				})
				if err == nil || !changed || writes != 0 {
					t.Fatalf("stale credential operation: writes=%d changed=%v error=%v", writes, changed, err)
				}
				want := ErrInstanceChanged
				if scenario == "authorization-revoked" {
					want = forbidden
				} else if scenario == "agent-deleting" {
					want = ErrInstanceDeleting
				}
				if !errors.Is(err, want) {
					t.Fatalf("error=%v want=%v", err, want)
				}
				if _, applied := Applied(err); applied {
					t.Fatal("unwritten credential reported as applied")
				}
				stored := &corev1.Secret{}
				err = storage.Get(ctx, client.ObjectKeyFromObject(secret), stored)
				if exists && (err != nil || !reflect.DeepEqual(stored.Data, secret.Data)) || !exists && !apierrors.IsNotFound(err) {
					t.Fatalf("unsafe credential write persisted: %v", err)
				}
			})
		}
	}
}

func TestCredentialEditsPreserveFieldsAndNeverMutateNamespace(t *testing.T) {
	ctx := context.Background()
	agent := sampleInstance()
	namespace := credentialEditNamespace(agent)
	secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "gateway-token", Namespace: namespace.Name, UID: "gateway-uid"},
		Data: map[string][]byte{"OPENCLAW_GATEWAY_TOKEN": []byte("dummy-old"), "CETIRUN_AUTH_KEY": []byte("dummy-session"), "OTHER": []byte("preserved")}}
	storage := newFakeClient(agent, namespace, secret).(client.WithWatch)
	original := &corev1.Namespace{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(namespace), original); err != nil {
		t.Fatal(err)
	}
	portal := NewClient(storage)
	for _, opts := range []UpdateInstanceOpts{
		{GatewayToken: ptr.To("dummy-new"), TailscaleAuthKey: ptr.To("dummy-enable")},
		{TailscaleAuthKey: ptr.To("dummy-rotate")},
		{TailscaleAuthKey: ptr.To("")},
	} {
		if _, err := portal.UpdateInstanceByName(ctx, agent.Name, opts); err != nil {
			t.Fatal(err)
		}
	}
	current := &corev1.Secret{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(secret), current); err != nil || current.UID != secret.UID ||
		string(current.Data["OPENCLAW_GATEWAY_TOKEN"]) != "dummy-new" || string(current.Data["CETIRUN_AUTH_KEY"]) != "dummy-session" ||
		string(current.Data["OTHER"]) != "preserved" {
		t.Fatalf("gateway update lost data or identity: %v", err)
	}
	if err := storage.Get(ctx, client.ObjectKey{Namespace: namespace.Name, Name: "tailscale-auth"}, current); err != nil ||
		string(current.Data["TAILSCALE_AUTH_KEY"]) != "dummy-rotate" {
		t.Fatalf("Tailscale disable deleted or rewrote the credential: %v", err)
	}
	result, err := portal.GetInstance(ctx, agent.Name)
	if err != nil || result.Spec.Tailscale != nil || result.Annotations[AnnotationSecretUpdatedAt] == "" {
		t.Fatalf("Tailscale field semantics changed: %v", err)
	}
	stored := &corev1.Namespace{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(namespace), stored); err != nil || !reflect.DeepEqual(original, stored) {
		t.Fatalf("ordinary edit mutated its namespace: %v", err)
	}
}

func TestMetadataAndTailscaleDisableDoNotRequireNamespace(t *testing.T) {
	agent := sampleInstance()
	agent.Spec.Tailscale = &api.TailscaleSpec{AuthKeySecretRef: "tailscale-auth"}
	storage := newFakeClient(agent).(client.WithWatch)
	portal := NewClient(interceptor.NewClient(storage, interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*api.Agent); !ok {
				t.Fatalf("metadata-only edit looked up %T", obj)
			}
			return c.Get(ctx, key, obj, opts...)
		},
	}))
	result, err := portal.UpdateInstanceByName(context.Background(), agent.Name, UpdateInstanceOpts{
		DisplayName: ptr.To("Renamed"), GatewayToken: ptr.To(""), TailscaleAuthKey: ptr.To(""),
	})
	if err != nil || result.Annotations[AnnotationAgentDisplayName] != "Renamed" || result.Spec.Tailscale != nil {
		t.Fatalf("metadata-only edit failed without a namespace: %v", err)
	}
}

func credentialEditWriteCounter(writes *int) interceptor.Funcs {
	return interceptor.Funcs{
		Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
			*writes++
			return c.Create(ctx, obj, opts...)
		},
		Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
			*writes++
			return c.Update(ctx, obj, opts...)
		},
		Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			*writes++
			return c.Patch(ctx, obj, patch, opts...)
		},
	}
}
