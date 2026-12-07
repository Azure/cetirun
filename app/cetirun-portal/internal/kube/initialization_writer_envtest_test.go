// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

//go:build envtest

package kube

import (
	"context"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/rest"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
)

func TestInitializationCreatorBarrierAPIServer(t *testing.T) {
	assets := os.Getenv("KUBEBUILDER_ASSETS")
	if assets == "" || os.Getenv("USE_EXISTING_CLUSTER") == "true" {
		t.Fatal("initialization tests require pinned local envtest binaries, never an existing cluster")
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
	backend, err := client.New(config, client.Options{Scheme: newScheme()})
	if err != nil {
		t.Fatal(err)
	}
	for _, scenario := range []string{"success", "namespace-conflict", "lost-agent", "lost-namespace", "lost-secret"} {
		t.Run(scenario, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
			defer cancel()
			name := "writer-" + scenario
			namespaceName := "cetirun-" + name
			var attempts atomic.Int32
			writerConfig := rest.CopyConfig(config)
			writerConfig.Wrap(func(next http.RoundTripper) http.RoundTripper {
				return initializationAPIRoundTripper(func(request *http.Request) (*http.Response, error) {
					create := request.Method == http.MethodPost
					if create {
						attempts.Add(1)
						if request.URL.Query().Get("fieldValidation") != metav1.FieldValidationStrict {
							t.Error("initialization CREATE omitted strict validation")
						}
					}
					response, err := next.RoundTrip(request)
					drop := scenario == "lost-agent" && strings.HasSuffix(request.URL.Path, "/agents") ||
						scenario == "lost-namespace" && request.URL.Path == "/api/v1/namespaces" ||
						scenario == "lost-secret" && strings.HasSuffix(request.URL.Path, "/secrets")
					if create && drop && err == nil && response.StatusCode == http.StatusCreated {
						_, _ = io.Copy(io.Discard, response.Body)
						_ = response.Body.Close()
						return nil, errors.New("synthetic lost CREATE response after actual commit")
					}
					return response, err
				})
			})
			create, err := NewInitializationCreator(writerConfig, backend)
			if err != nil {
				t.Fatal(err)
			}
			var foreign *corev1.Namespace
			if scenario == "namespace-conflict" {
				foreign = &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespaceName}}
				if err := backend.Create(ctx, foreign); err != nil {
					t.Fatal(err)
				}
			}
			portal := NewClient(backend, create)
			result, err := portal.CreateInstance(ctx, "example", "Synthetic User", "", "example@example.com", name,
				api.HarnessSpec{Type: api.AgentTypeHermes}, "synthetic-gateway", "synthetic-tailscale", "",
				CreateInstanceOptions{ChartVersion: "1.0.0"})
			current := &api.Agent{}
			if getErr := backend.Get(ctx, client.ObjectKey{Name: name}, current); getErr != nil {
				t.Fatal("Agent CREATE did not actually commit:", getErr)
			}
			unknown := strings.HasPrefix(scenario, "lost-")
			if unknown {
				if !errors.Is(err, ErrInitializationWritesUnconfirmed) || current.Annotations[api.AnnotationInitializationWritesDrained] != "" ||
					!slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) || !IsInstanceInitializationPending(current) {
					t.Fatalf("lost response released writer protection: %v %#v", err, current.ObjectMeta)
				}
				if scenario == "lost-agent" && result != nil {
					t.Fatal("unknown Agent CREATE claimed an applied result")
				}
				if _, retryErr := NewClient(backend, create).CreateInstance(ctx, "example", "Synthetic User", "", "", name,
					api.HarnessSpec{Type: api.AgentTypeHermes}, "different-value", "", "", CreateInstanceOptions{ChartVersion: "1.0.0"}); !apierrors.IsAlreadyExists(retryErr) {
					t.Fatalf("restarted Portal resumed an old writer: %v", retryErr)
				}
			} else if scenario == "success" {
				if err != nil || IsInstanceInitializationPending(current) || current.Annotations[api.AnnotationInitializationWritesDrained] != "true" {
					t.Fatalf("successful single-attempt initialization failed: %v", err)
				}
			} else if !apierrors.IsAlreadyExists(err) || current.Annotations[api.AnnotationInitializationWritesDrained] != "true" ||
				!IsInstanceInitializationPending(current) {
				t.Fatalf("known namespace rejection did not drain safely: %v", err)
			}
			namespace := &corev1.Namespace{}
			getErr := backend.Get(ctx, client.ObjectKey{Name: namespaceName}, namespace)
			if scenario == "lost-agent" {
				if !apierrors.IsNotFound(getErr) {
					t.Fatalf("unknown Agent CREATE continued initialization: %v", getErr)
				}
			} else {
				if getErr != nil {
					t.Fatal(getErr)
				}
				if foreign != nil {
					if namespace.UID != foreign.UID || len(namespace.OwnerReferences) != 0 || len(namespace.Finalizers) != 0 {
						t.Fatal("existing namespace was adopted or changed")
					}
				} else if len(namespace.OwnerReferences) != 1 || namespace.OwnerReferences[0].UID != current.UID ||
					slices.Contains(namespace.Finalizers, api.FinalizerInitializationWriter) != unknown {
					t.Fatal("namespace ownership or persistent writer pin is incorrect")
				}
			}
			wantAttempts := map[string]int32{"success": 4, "namespace-conflict": 2, "lost-agent": 2, "lost-namespace": 3, "lost-secret": 4}
			if attempts.Load() != wantAttempts[scenario] {
				t.Fatalf("mutation replay: got %d attempts, want %d", attempts.Load(), wantAttempts[scenario])
			}
		})
	}
}

type initializationAPIRoundTripper func(*http.Request) (*http.Response, error)

func (f initializationAPIRoundTripper) RoundTrip(request *http.Request) (*http.Response, error) {
	return f(request)
}
