// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package instanceinitialization

import (
	"errors"
	"reflect"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func TestCredentialInventoryIncludesEmptyValuesForCleanup(t *testing.T) {
	expected := []Credential{
		{Name: "gateway-token", Key: "OPENCLAW_GATEWAY_TOKEN", Value: "dummy-gateway"},
		{Name: "tailscale-auth", Key: "TAILSCALE_AUTH_KEY", Value: "dummy-tailscale"},
	}
	if actual := Credentials("dummy-gateway", "dummy-tailscale"); !reflect.DeepEqual(actual, expected) {
		t.Fatalf("unexpected initialization credential inventory: %+v", actual)
	}
	for i := range expected {
		expected[i].Value = ""
	}
	if actual := Credentials("", ""); !reflect.DeepEqual(actual, expected) {
		t.Fatalf("cleanup lost a credential whose input was empty: %+v", actual)
	}
	changed := Credentials("", "")
	changed[0].Name = "modified"
	if Credentials("", "")[0].Name != expected[0].Name {
		t.Fatal("a caller mutated the shared credential inventory")
	}
}

func TestRetainedNamespacesRequireExplicitRecovery(t *testing.T) {
	for _, owner := range []string{"original-agent-uid", ""} {
		namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "retained", Annotations: map[string]string{RetainedOwnerAnnotation: owner}}}
		if !errors.Is(ValidateNamespace(namespace), ErrNamespaceRetained) {
			t.Fatal("retained namespace was accepted for automatic reuse")
		}
	}
	if err := ValidateNamespace(&corev1.Namespace{}); err != nil {
		t.Fatal(err)
	}
}
