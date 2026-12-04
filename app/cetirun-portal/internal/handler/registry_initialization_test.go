// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestRegistryCreateRetryReportsPendingInitialization(t *testing.T) {
	for _, harness := range []string{"hermes", "openclaw"} {
		for _, failure := range []string{"namespace", "gateway-token", "tailscale-auth", "unknown-secret", "completion", "none"} {
			t.Run(harness+"/"+failure, func(t *testing.T) {
				ctx := context.Background()
				failSave := false
				h, storage := registryHandler(t, &failSave)
				h.Config.TailscaleEnabled = true
				guarded := interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
					Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
						if _, secret := obj.(*corev1.Secret); secret && failure == "unknown-secret" {
							return apierrors.NewTimeoutError("synthetic uncertain credential write", 0)
						}
						if _, namespace := obj.(*corev1.Namespace); namespace && failure == "namespace" {
							return apierrors.NewForbidden(corev1.Resource("namespaces"), obj.GetName(), errors.New("synthetic namespace denial"))
						}
						if _, secret := obj.(*corev1.Secret); secret && obj.GetName() == failure {
							return apierrors.NewForbidden(corev1.Resource("secrets"), obj.GetName(), errors.New("synthetic credential denial"))
						}
						return c.Create(ctx, obj, opts...)
					},
					Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
						if _, agent := obj.(*api.Agent); agent && failure == "completion" {
							return errors.New("synthetic completion failure")
						}
						return c.Patch(ctx, obj, patch, opts...)
					},
				})
				h.Kube = kube.NewClient(guarded, guarded.Create)
				var request CreateInstanceRequest
				if err := json.Unmarshal([]byte(strings.Replace(registryCreateBody, "hermes", harness, 1)), &request); err != nil {
					t.Fatal(err)
				}
				request.GatewayToken = "dummy-gateway"
				request.TailscaleAuthKey = "dummy-tailscale"
				body, err := json.Marshal(request)
				if err != nil {
					t.Fatal(err)
				}
				w := httptest.NewRecorder()
				h.CreateInstance(w, registryRequest(http.MethodPost, string(body), nil))
				if failure == "none" {
					if w.Code != http.StatusCreated {
						t.Fatalf("create failed: %d %s", w.Code, w.Body.String())
					}
				} else if w.Code != http.StatusInternalServerError || errorCode(t, w) != "initialization_failed" {
					t.Fatalf("expected initialization failure: %d %s", w.Code, w.Body.String())
				}
				original, err := h.Kube.GetInstanceByName(ctx, "alice-research")
				if err != nil {
					t.Fatal(err)
				}
				_, pending := original.Annotations[api.AnnotationInitializationPending]
				if pending != (failure != "none") {
					t.Fatalf("unexpected initialization marker: pending=%v", pending)
				}
				uncertain := failure == "unknown-secret" || failure == "completion"
				if (original.Annotations[api.AnnotationInitializationWritesDrained] == "true") == uncertain {
					t.Fatalf("wrong initialization acknowledgement for %s", failure)
				}
				beforeSecrets := &corev1.SecretList{}
				if err := storage.List(ctx, beforeSecrets); err != nil {
					t.Fatal(err)
				}

				// Restore the backend and discard process-local state. A retry
				// must inspect the persisted initialization marker before saving.
				h.Kube = kube.NewClient(storage, storage.Create)
				for range 2 {
					w = httptest.NewRecorder()
					h.CreateInstance(w, registryRequest(http.MethodPost, string(body), nil))
					if pending {
						guidance := "delete the Agent before retrying"
						if uncertain {
							guidance = "cleanup is held"
						}
						if w.Code != http.StatusConflict || errorCode(t, w) != "initialization_pending" ||
							!strings.Contains(w.Body.String(), guidance) {
							t.Fatalf("pending initialization reported incorrectly: %d %s", w.Code, w.Body.String())
						}
					} else if w.Code != http.StatusOK {
						t.Fatalf("completed initialization did not resume normally: %d %s", w.Code, w.Body.String())
					}
					current, err := h.Kube.GetInstanceByName(ctx, original.Name)
					if err != nil || !reflect.DeepEqual(current, original) {
						t.Fatalf("retry changed the persisted Agent: %v", err)
					}
					afterSecrets := &corev1.SecretList{}
					if err := storage.List(ctx, afterSecrets); err != nil || !reflect.DeepEqual(afterSecrets.Items, beforeSecrets.Items) {
						t.Fatalf("retry changed credential resources: %v", err)
					}
				}
				if pending {
					for _, mutate := range []func(*http.Request){
						func(r *http.Request) { r.Header.Set("Idempotency-Key", "different-create-request-0001") },
						func(r *http.Request) { *r = *withClaims(r, "alice", "Other Alice", "alice@other.example.com") },
					} {
						r := registryRequest(http.MethodPost, string(body), nil)
						mutate(r)
						w = httptest.NewRecorder()
						h.CreateInstance(w, r)
						if w.Code != http.StatusConflict || errorCode(t, w) != "instance_exists" {
							t.Fatalf("initialization state bypassed retry identity checks: %d %s", w.Code, w.Body.String())
						}
					}
				}
			})
		}
	}
}
