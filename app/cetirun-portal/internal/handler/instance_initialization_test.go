// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/agentconfig"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

func TestCreateInstanceConflictLeavesCredentialsUnchanged(t *testing.T) {
	for _, path := range []string{"/api/v1/instance", "/api/v1/instances"} {
		t.Run(path, func(t *testing.T) {
			instance := sampleInstance()
			instance.Name = "alice-research"
			namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-alice-research"}}
			gateway := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: namespace.Name, Name: "gateway-token"},
				Data: map[string][]byte{"OPENCLAW_GATEWAY_TOKEN": []byte("dummy-original"), "CETIRUN_AUTH_KEY": []byte("dummy-session")}}
			tailscale := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: namespace.Name, Name: "tailscale-auth"},
				Data: map[string][]byte{"TAILSCALE_AUTH_KEY": []byte("dummy-original")}}
			storage := newGatewayFakeClient(instance, namespace, gateway, tailscale)
			cfg := gatewayTestConfig()
			cfg.TailscaleEnabled = true
			h := &InstanceHandler{Kube: kube.NewClient(storage, storage.Create), Config: cfg}
			body, err := json.Marshal(CreateInstanceRequest{InstanceName: "research", Agent: &agentconfig.Input{}, Team: "aks",
				GatewayToken: "dummy-new", TailscaleAuthKey: "dummy-new"})
			if err != nil {
				t.Fatal(err)
			}
			req := withClaims(httptest.NewRequest(http.MethodPost, path, bytes.NewReader(body)), "alice", "Alice", "alice@example.com")
			w := httptest.NewRecorder()
			h.CreateInstance(w, req)
			if w.Code != http.StatusConflict || errorCode(t, w) != "instance_exists" {
				t.Fatalf("unexpected duplicate response: %d %s", w.Code, w.Body.String())
			}
			for _, expected := range []*corev1.Secret{gateway, tailscale} {
				got := &corev1.Secret{}
				if err := storage.Get(context.Background(), client.ObjectKeyFromObject(expected), got); err != nil ||
					!reflect.DeepEqual(got.Data, expected.Data) {
					t.Fatalf("duplicate request changed credentials: %v", err)
				}
			}
		})
	}
}

func TestCreateInstanceInitializationFailureExplainsRecovery(t *testing.T) {
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-alice-research", UID: "existing-namespace"}}
	storage := newGatewayFakeClient(namespace)
	h := &InstanceHandler{Kube: kube.NewClient(storage, storage.Create), Config: gatewayTestConfig()}
	body, err := json.Marshal(CreateInstanceRequest{InstanceName: "research", Agent: &agentconfig.Input{}, Team: "aks", GatewayToken: "dummy-token"})
	if err != nil {
		t.Fatal(err)
	}
	req := withClaims(httptest.NewRequest(http.MethodPost, "/api/v1/instances", bytes.NewReader(body)), "alice", "Alice", "alice@example.com")
	w := httptest.NewRecorder()
	h.CreateInstance(w, req)
	if w.Code != http.StatusInternalServerError || errorCode(t, w) != "initialization_failed" ||
		!bytes.Contains(w.Body.Bytes(), []byte(kube.ErrInstanceInitializationFailed.Error())) {
		t.Fatalf("initialization failure must explain recovery: %d %s", w.Code, w.Body.String())
	}
	instance := &api.Agent{}
	if err := storage.Get(context.Background(), client.ObjectKey{Name: "alice-research"}, instance); err != nil ||
		instance.Annotations[api.AnnotationInitializationPending] != "true" {
		t.Fatalf("failed initialization is not tracked: %v", err)
	}
}
