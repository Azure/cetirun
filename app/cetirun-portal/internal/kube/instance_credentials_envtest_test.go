// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

//go:build envtest

package kube

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
)

func TestCredentialEditsAPIServer(t *testing.T) {
	assets := os.Getenv("KUBEBUILDER_ASSETS")
	if assets == "" || os.Getenv("USE_EXISTING_CLUSTER") == "true" {
		t.Fatal("credential tests require pinned local envtest binaries, never an existing cluster")
	}
	environment := &envtest.Environment{
		BinaryAssetsDirectory: assets, UseExistingCluster: ptr.To(false),
		CRDDirectoryPaths:     []string{filepath.Join("..", "..", "..", "cetirun-operator", "config", "crd", "bases")},
		ErrorIfCRDPathMissing: true, ControlPlaneStartTimeout: time.Minute, ControlPlaneStopTimeout: 30 * time.Second,
	}
	config, err := environment.Start()
	if err != nil {
		_ = environment.Stop()
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := environment.Stop(); err != nil {
			t.Error(err)
		}
	})
	backend, err := client.NewWithWatch(config, client.Options{Scheme: newScheme()})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	fixture := func(name string) (*api.Agent, *corev1.Namespace) {
		t.Helper()
		agent := sampleInstance()
		agent.Name = "credential-" + name
		if err := backend.Create(ctx, agent); err != nil {
			t.Fatal(err)
		}
		namespace := credentialEditNamespace(agent)
		namespace.UID = ""
		if err := backend.Create(ctx, namespace); err != nil {
			t.Fatal(err)
		}
		return agent, namespace
	}
	// envtest has no namespace controller. Simulate its completion only after
	// explicitly deleting the old fixture's children.
	deleteNamespace := func(namespace *corev1.Namespace) {
		t.Helper()
		if err := backend.DeleteAllOf(ctx, &corev1.Secret{}, client.InNamespace(namespace.Name)); err != nil {
			t.Fatal(err)
		}
		if err := backend.Delete(ctx, namespace); err != nil {
			t.Fatal(err)
		}
		current := &corev1.Namespace{}
		if err := backend.Get(ctx, client.ObjectKeyFromObject(namespace), current); err != nil {
			t.Fatal(err)
		}
		current.Spec.Finalizers = nil
		if err := backend.SubResource("finalize").Update(ctx, current); err != nil {
			t.Fatal(err)
		}
		if err := backend.Get(ctx, client.ObjectKeyFromObject(namespace), &corev1.Namespace{}); !apierrors.IsNotFound(err) {
			t.Fatalf("old namespace is still present: %v", err)
		}
	}

	t.Run("fresh edits after namespace recreation preserve bootstrap receipt", func(t *testing.T) {
		agent, original := fixture("recreated")
		originalUID := original.UID
		agentUID := agent.UID
		agent.Annotations = map[string]string{
			api.AnnotationInitializationNamespaceUID:  string(originalUID),
			api.AnnotationInitializationWritesDrained: "true",
		}
		if err := backend.Update(ctx, agent); err != nil {
			t.Fatal(err)
		}
		deleteNamespace(original)
		recreated := credentialEditNamespace(agent)
		recreated.UID = ""
		recreated.Labels = map[string]string{"app.kubernetes.io/managed-by": "cetirun-operator"}
		if err := backend.Create(ctx, recreated); err != nil {
			t.Fatal(err)
		}
		if recreated.UID == originalUID {
			t.Fatal("API server reused the original namespace UID")
		}
		gateway := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "gateway-token", Namespace: recreated.Name},
			Data: map[string][]byte{"OPENCLAW_GATEWAY_TOKEN": []byte("dummy-generated"), "CETIRUN_AUTH_KEY": []byte("dummy-session")}}
		if err := backend.Create(ctx, gateway); err != nil {
			t.Fatal(err)
		}
		updated, err := NewClient(backend).UpdateInstanceByName(ctx, agent.Name, UpdateInstanceOpts{
			GatewayToken: ptr.To("dummy-rotated"), TailscaleAuthKey: ptr.To("dummy-restored"),
			ExpectedUID: agentUID, ExpectedResourceVersion: agent.ResourceVersion,
		})
		if err != nil {
			t.Fatalf("fresh edit rejected Operator-recreated namespace: %v", err)
		}
		if updated.UID != agentUID || updated.Annotations[api.AnnotationInitializationNamespaceUID] != string(originalUID) {
			t.Fatal("fresh edit rewrote the bootstrap cleanup identity")
		}
		gotGateway, gotTailscale := &corev1.Secret{}, &corev1.Secret{}
		if err := backend.Get(ctx, client.ObjectKeyFromObject(gateway), gotGateway); err != nil ||
			gotGateway.UID != gateway.UID || string(gotGateway.Data["OPENCLAW_GATEWAY_TOKEN"]) != "dummy-rotated" {
			t.Fatalf("gateway rotation failed after namespace recovery: %v", err)
		}
		if err := backend.Get(ctx, client.ObjectKey{Namespace: recreated.Name, Name: "tailscale-auth"}, gotTailscale); err != nil ||
			string(gotTailscale.Data["TAILSCALE_AUTH_KEY"]) != "dummy-restored" {
			t.Fatalf("missing Tailscale key was not restored: %v", err)
		}
	})

	t.Run("gateway and Tailscale edits", func(t *testing.T) {
		agent, namespace := fixture("normal")
		original := namespace.DeepCopy()
		portal := NewClient(backend)
		for _, opts := range []UpdateInstanceOpts{
			{GatewayToken: ptr.To("dummy-first"), TailscaleAuthKey: ptr.To("dummy-enable")},
			{GatewayToken: ptr.To("dummy-second"), TailscaleAuthKey: ptr.To("dummy-rotate")},
			{TailscaleAuthKey: ptr.To("")},
		} {
			opts.ExpectedUID, opts.ExpectedResourceVersion = agent.UID, agent.ResourceVersion
			agent, err = portal.UpdateInstanceByName(ctx, agent.Name, opts)
			if err != nil {
				t.Fatal(err)
			}
		}
		if agent.Spec.Tailscale != nil || agent.Annotations[AnnotationSecretUpdatedAt] == "" {
			t.Fatal("normal credential edits lost Agent field semantics")
		}
		if err := backend.Get(ctx, client.ObjectKeyFromObject(namespace), namespace); err != nil || !reflect.DeepEqual(original, namespace) {
			t.Fatalf("ordinary edit mutated the namespace: %v", err)
		}
	})

	t.Run("delayed old edit cannot reserve replacement namespace", func(t *testing.T) {
		agent, namespace := fixture("delayed")
		writes, authorized, delayed := 0, false, false
		funcs := credentialEditWriteCounter(&writes)
		funcs.Get = func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*corev1.Namespace); ok && !delayed {
				delayed = true
				if !authorized {
					t.Fatal("delayed lookup did not follow authorization")
				}
				if err := c.Delete(ctx, agent); err != nil {
					return err
				}
				deleteNamespace(namespace)
			}
			return c.Get(ctx, key, obj, opts...)
		}
		portal := NewClient(interceptor.NewClient(backend, funcs))
		_, err := portal.UpdateInstanceByName(ctx, agent.Name, UpdateInstanceOpts{
			GatewayToken: ptr.To("dummy-stale"), Authorize: func(*api.Agent) error { authorized = true; return nil },
		})
		if !errors.Is(err, ErrInstanceChanged) || writes != 0 || !delayed {
			t.Fatalf("old edit was not rejected before writes: writes=%d error=%v", writes, err)
		}
		create, err := NewInitializationCreator(config, backend)
		if err != nil {
			t.Fatal(err)
		}
		replacement, err := NewClient(backend, create).CreateInstance(ctx, "alice", "Alice", "", "", agent.Name,
			api.HarnessSpec{Type: api.AgentTypeHermes}, "dummy-replacement", "", "", CreateInstanceOptions{ChartVersion: "1.0.0"})
		if err != nil || replacement.UID == agent.UID {
			t.Fatalf("old edit blocked replacement initialization: %v", err)
		}
		current := &corev1.Namespace{}
		if err := backend.Get(ctx, client.ObjectKeyFromObject(namespace), current); err != nil ||
			current.UID == namespace.UID || len(current.OwnerReferences) != 1 || current.OwnerReferences[0].UID != replacement.UID {
			t.Fatalf("replacement namespace is not newly owned: %v", err)
		}
	})

	for _, exists := range []bool{false, true} {
		t.Run(fmt.Sprintf("namespace replaced during Secret lookup existing=%v", exists), func(t *testing.T) {
			agent, namespace := fixture(fmt.Sprintf("ns-replaced-%v", exists))
			if exists {
				secret, err := newCredentialSecret(namespace.Name, "tailscale-auth", map[string][]byte{"TAILSCALE_AUTH_KEY": []byte("dummy-original")})
				if err != nil {
					t.Fatal(err)
				}
				if err := backend.Create(ctx, secret); err != nil {
					t.Fatal(err)
				}
			}
			writes, changed := 0, false
			funcs := credentialEditWriteCounter(&writes)
			funcs.Get = func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
				err := c.Get(ctx, key, obj, opts...)
				if _, ok := obj.(*corev1.Secret); ok && !changed {
					changed = true
					deleteNamespace(namespace)
					replacement := credentialEditNamespace(agent)
					replacement.UID = ""
					if err := c.Create(ctx, replacement); err != nil {
						t.Fatal(err)
					}
				}
				return err
			}
			_, err := NewClient(interceptor.NewClient(backend, funcs)).UpdateInstanceByName(ctx, agent.Name,
				UpdateInstanceOpts{TailscaleAuthKey: ptr.To("dummy-stale")})
			if !errors.Is(err, ErrInstanceChanged) || !changed || writes != 0 {
				t.Fatalf("namespace UID guard failed: writes=%d error=%v", writes, err)
			}
			if err := backend.Get(ctx, client.ObjectKey{Namespace: namespace.Name, Name: "tailscale-auth"}, &corev1.Secret{}); !apierrors.IsNotFound(err) {
				t.Fatalf("old edit created a replacement-namespace credential: %v", err)
			}
		})
	}

	for _, replace := range []bool{false, true} {
		t.Run(fmt.Sprintf("Secret update uses UID and resourceVersion replace=%v", replace), func(t *testing.T) {
			agent, namespace := fixture(fmt.Sprintf("secret-replaced-%v", replace))
			secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "gateway-token", Namespace: namespace.Name},
				Data: map[string][]byte{"OPENCLAW_GATEWAY_TOKEN": []byte("dummy-original")}}
			if err := backend.Create(ctx, secret); err != nil {
				t.Fatal(err)
			}
			updates := 0
			wrapped := interceptor.NewClient(backend, interceptor.Funcs{
				Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
					updates++
					if obj.GetUID() != secret.UID || obj.GetResourceVersion() != secret.ResourceVersion {
						t.Fatal("credential update discarded Secret preconditions")
					}
					other := secret.DeepCopy()
					other.Data["OPENCLAW_GATEWAY_TOKEN"] = []byte("dummy-concurrent")
					if replace {
						if err := c.Delete(ctx, secret); err != nil {
							return err
						}
						other.UID, other.ResourceVersion = "", ""
						if err := c.Create(ctx, other); err != nil {
							return err
						}
					} else if err := c.Update(ctx, other); err != nil {
						return err
					}
					return c.Update(ctx, obj, opts...)
				},
			})
			_, err := NewClient(wrapped).UpdateInstanceByName(ctx, agent.Name, UpdateInstanceOpts{GatewayToken: ptr.To("dummy-stale")})
			if !apierrors.IsConflict(err) || updates != 1 {
				t.Fatalf("stale Secret update was accepted/retried: updates=%d error=%v", updates, err)
			}
			current := &corev1.Secret{}
			if err := backend.Get(ctx, client.ObjectKeyFromObject(secret), current); err != nil ||
				string(current.Data["OPENCLAW_GATEWAY_TOKEN"]) != "dummy-concurrent" {
				t.Fatalf("concurrent credential was overwritten: %v", err)
			}
			if _, applied := Applied(err); applied {
				t.Fatal("rejected Secret update reported an applied write")
			}
		})
	}
}
