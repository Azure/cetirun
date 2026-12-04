// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"errors"
	"reflect"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestCredentialEditUsesCurrentNamespaceAfterRecreation(t *testing.T) {
	ctx := context.Background()
	agent := sampleInstance()
	agent.Annotations = map[string]string{
		api.AnnotationInitializationNamespaceUID:  "bootstrap-namespace",
		api.AnnotationInitializationWritesDrained: "true",
	}
	namespace := credentialEditNamespace(agent)
	namespace.UID = "recreated-namespace"
	namespace.Labels = map[string]string{"app.kubernetes.io/managed-by": "cetirun-operator"}
	gateway := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{
		Name: "gateway-token", Namespace: namespace.Name, UID: "current-gateway",
	}, Data: map[string][]byte{"OPENCLAW_GATEWAY_TOKEN": []byte("dummy-generated"), "CETIRUN_AUTH_KEY": []byte("dummy-session")}}
	storage := newFakeClient(agent, namespace, gateway)
	beforeNamespace := &corev1.Namespace{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(namespace), beforeNamespace); err != nil {
		t.Fatal(err)
	}
	updated, err := NewClient(storage).UpdateInstanceByName(ctx, agent.Name, UpdateInstanceOpts{
		GatewayToken: ptr.To("dummy-rotated"), TailscaleAuthKey: ptr.To("dummy-restored"),
		ExpectedUID: agent.UID,
	})
	if err != nil {
		t.Fatalf("fresh edit could not use the same Agent's recreated namespace: %v", err)
	}
	if updated.UID != agent.UID ||
		updated.Annotations[api.AnnotationInitializationNamespaceUID] != "bootstrap-namespace" ||
		updated.Annotations[api.AnnotationInitializationWritesDrained] != "true" {
		t.Fatal("fresh edit rewrote the immutable bootstrap cleanup receipt")
	}
	currentGateway := &corev1.Secret{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(gateway), currentGateway); err != nil ||
		currentGateway.UID != gateway.UID ||
		string(currentGateway.Data["OPENCLAW_GATEWAY_TOKEN"]) != "dummy-rotated" ||
		string(currentGateway.Data["CETIRUN_AUTH_KEY"]) != "dummy-session" {
		t.Fatalf("gateway rotation did not preserve the current Secret: %v", err)
	}
	tailscale := &corev1.Secret{}
	if err := storage.Get(ctx, client.ObjectKey{Namespace: namespace.Name, Name: "tailscale-auth"}, tailscale); err != nil ||
		string(tailscale.Data["TAILSCALE_AUTH_KEY"]) != "dummy-restored" ||
		updated.Spec.Tailscale == nil || updated.Spec.Tailscale.AuthKeySecretRef != tailscale.Name {
		t.Fatalf("fresh edit did not restore the missing Tailscale key: %v", err)
	}
	afterNamespace := &corev1.Namespace{}
	if err := storage.Get(ctx, client.ObjectKeyFromObject(namespace), afterNamespace); err != nil ||
		!reflect.DeepEqual(beforeNamespace, afterNamespace) {
		t.Fatalf("credential edit changed namespace metadata: %v", err)
	}
}

func TestCredentialEditPinsRecreatedNamespaceForItsRequest(t *testing.T) {
	ctx := context.Background()
	agent := sampleInstance()
	agent.Annotations = map[string]string{api.AnnotationInitializationNamespaceUID: "bootstrap-namespace"}
	namespace := credentialEditNamespace(agent)
	namespace.UID = "first-recreation"
	storage := newFakeClient(agent, namespace).(client.WithWatch)
	writes, replaced := 0, false
	hooks := credentialEditWriteCounter(&writes)
	hooks.Get = func(ctx context.Context, c client.WithWatch, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
		err := c.Get(ctx, key, object, options...)
		if _, secret := object.(*corev1.Secret); secret && !replaced {
			replaced = true
			if err := c.Delete(ctx, namespace); err != nil {
				t.Fatal(err)
			}
			replacement := credentialEditNamespace(agent)
			replacement.UID = "second-recreation"
			if err := c.Create(ctx, replacement); err != nil {
				t.Fatal(err)
			}
		}
		return err
	}
	_, err := NewClient(interceptor.NewClient(storage, hooks)).UpdateInstanceByName(ctx, agent.Name,
		UpdateInstanceOpts{TailscaleAuthKey: ptr.To("dummy-stale")})
	if !errors.Is(err, ErrInstanceChanged) || !replaced || writes != 0 {
		t.Fatalf("in-flight request did not retain its namespace identity: replaced=%v writes=%d error=%v", replaced, writes, err)
	}
	// A new request may bind the newly recreated, still same-Agent-owned namespace.
	if _, err := NewClient(storage).UpdateInstanceByName(ctx, agent.Name,
		UpdateInstanceOpts{TailscaleAuthKey: ptr.To("dummy-fresh")}); err != nil {
		t.Fatalf("fresh request remained pinned to an earlier namespace: %v", err)
	}
}
