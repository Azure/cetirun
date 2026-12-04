// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package instanceinitialization

import (
	"errors"
	"fmt"

	corev1 "k8s.io/api/core/v1"
)

const RetainedOwnerAnnotation = "cetirun.microsoft.com/retained-initialization-owner"

var ErrNamespaceRetained = errors.New("namespace was retained after orphan deletion; automatic reuse or deletion is not allowed")

type Credential struct {
	Name  string
	Key   string
	Value string
}

// Credentials is the shared inventory for initialization writes and late-write cleanup.
// Cleanup passes empty values and still checks every entry.
func Credentials(gatewayToken, tailscaleAuthKey string) []Credential {
	return []Credential{
		{Name: "gateway-token", Key: "OPENCLAW_GATEWAY_TOKEN", Value: gatewayToken},
		{Name: "tailscale-auth", Key: "TAILSCALE_AUTH_KEY", Value: tailscaleAuthKey},
	}
}

func ValidateNamespace(namespace *corev1.Namespace) error {
	if _, retained := namespace.Annotations[RetainedOwnerAnnotation]; retained {
		return fmt.Errorf("%w: %s", ErrNamespaceRetained, namespace.Name)
	}
	return nil
}
