// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestInitializingInstanceRejectsNamespaceAccess(t *testing.T) {
	for _, action := range []string{"gateway edit", "tailscale edit", "admin edit", "status", "legacy status", "admin status", "registry edit", "registry delete", "copilot status", "detail", "list", "delete"} {
		t.Run(action, func(t *testing.T) {
			ctx := context.Background()
			agent := sampleInstance()
			agent.Spec.User.Email = "alice@example.com"
			agent.Spec.GatewayTokenSecretRef = "gateway-token"
			agent.Annotations = map[string]string{api.AnnotationInitializationPending: "true"}
			agent.Finalizers = []string{api.Finalizer}
			namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-alice", UID: "unrelated-namespace"}}
			secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: namespace.Name, Name: "gateway-token"},
				Data: map[string][]byte{"OPENCLAW_GATEWAY_TOKEN": []byte("dummy-original")}}
			storage := newGatewayFakeClient(agent, namespace, secret)
			if err := storage.Get(ctx, client.ObjectKeyFromObject(agent), agent); err != nil {
				t.Fatal(err)
			}
			namespaceReads := 0
			guarded := interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
				Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
					if key.Namespace == namespace.Name {
						namespaceReads++
					}
					if _, ns := obj.(*corev1.Namespace); ns {
						namespaceReads++
					}
					return c.Get(ctx, key, obj, opts...)
				},
				List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
					switch list.(type) {
					case *corev1.PodList, *corev1.EventList:
						namespaceReads++
					}
					return c.List(ctx, list, opts...)
				},
			})
			h := &InstanceHandler{Kube: kube.NewClient(guarded), Config: gatewayTestConfig()}
			h.Config.TailscaleEnabled = true
			admin := adminManagementHandler(guarded)
			version := fmt.Sprintf(`"uid":%q,"resourceVersion":%q`, agent.UID, agent.ResourceVersion)
			request := func(method, body string) *http.Request {
				r := withClaims(httptest.NewRequest(method, "/api/v1/instances/alice", strings.NewReader(body)), "alice", "Alice", "alice@example.com")
				r.SetPathValue("name", "alice")
				r.Header.Set("If-Match", kube.RegistryETag(agent))
				return r
			}
			w := httptest.NewRecorder()
			expectedStatus := http.StatusConflict
			switch action {
			case "gateway edit":
				h.UpdateInstanceByName(w, request(http.MethodPatch, `{`+version+`,"gatewayToken":"dummy-new"}`))
			case "tailscale edit":
				h.UpdateInstanceByName(w, request(http.MethodPatch, `{`+version+`,"tailscaleAuthKey":"dummy-new"}`))
			case "admin edit":
				admin.UpdateInstance(w, adminManagementRequest(http.MethodPatch, `{`+version+`,"displayName":"Changed"}`))
			case "status":
				h.GetInstanceStatusByName(w, request(http.MethodGet, ""))
			case "legacy status":
				h.GetInstanceStatus(w, request(http.MethodGet, ""))
			case "admin status":
				admin.GetInstanceStatus(w, adminManagementRequest(http.MethodGet, ""))
			case "registry edit":
				h.PutRegistryAuth(w, request(http.MethodPut, `{"username":"example","password":"dummy-token"}`))
			case "registry delete":
				h.DeleteRegistryAuth(w, request(http.MethodDelete, ""))
			case "copilot status":
				h.PollCopilotLogin(w, request(http.MethodGet, ""))
			case "detail":
				expectedStatus = http.StatusOK
				h.GetInstanceByName(w, request(http.MethodGet, ""))
			case "list":
				expectedStatus = http.StatusOK
				h.ListInstances(w, request(http.MethodGet, ""))
			case "delete":
				expectedStatus = http.StatusAccepted
				h.DeleteInstanceByName(w, request(http.MethodDelete, `{`+version+`}`))
			}
			if w.Code != expectedStatus {
				t.Fatalf("status=%d want=%d: %s", w.Code, expectedStatus, w.Body.String())
			}
			if expectedStatus == http.StatusConflict && errorCode(t, w) != "initialization_pending" {
				t.Fatalf("missing initialization reason: %s", w.Body.String())
			}
			if namespaceReads != 0 || strings.Contains(w.Body.String(), "dummy-original") {
				t.Fatalf("pending initialization accessed namespace diagnostics or credentials: reads=%d", namespaceReads)
			}
			currentSecret := &corev1.Secret{}
			if err := storage.Get(ctx, client.ObjectKeyFromObject(secret), currentSecret); err != nil ||
				!reflect.DeepEqual(currentSecret.Data, secret.Data) {
				t.Fatalf("pending initialization changed existing credentials: %v", err)
			}
		})
	}
}

func TestInitializingCredentialEditsDoNotCreateNamespace(t *testing.T) {
	for _, field := range []string{"gatewayToken", "tailscaleAuthKey"} {
		t.Run(field, func(t *testing.T) {
			ctx := context.Background()
			agent := sampleInstance()
			agent.Status = api.AgentStatus{}
			agent.Annotations = map[string]string{api.AnnotationInitializationPending: "true"}
			storage := newGatewayFakeClient(agent)
			if err := storage.Get(ctx, client.ObjectKeyFromObject(agent), agent); err != nil {
				t.Fatal(err)
			}
			h := &InstanceHandler{Kube: kube.NewClient(storage), Config: gatewayTestConfig()}
			h.Config.TailscaleEnabled = true
			body := fmt.Sprintf(`{"uid":%q,"resourceVersion":%q,%q:"dummy-new"}`, agent.UID, agent.ResourceVersion, field)
			request := withClaims(httptest.NewRequest(http.MethodPatch, "/api/v1/instance", strings.NewReader(body)), "alice", "Alice", "alice@example.com")
			w := httptest.NewRecorder()
			h.UpdateInstance(w, request)
			if w.Code != http.StatusConflict || errorCode(t, w) != "initialization_pending" {
				t.Fatalf("pending credential edit was accepted: %d %s", w.Code, w.Body.String())
			}
			namespaces, secrets := &corev1.NamespaceList{}, &corev1.SecretList{}
			if err := storage.List(ctx, namespaces); err != nil {
				t.Fatal(err)
			}
			if err := storage.List(ctx, secrets); err != nil {
				t.Fatal(err)
			}
			if len(namespaces.Items) != 0 || len(secrets.Items) != 0 {
				t.Fatal("pending credential edit created unowned resources")
			}
		})
	}
}
