// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"errors"
	"fmt"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/util/retry"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

var ErrInstanceInitializationFailed = errors.New("Agent was created but initialization failed; delete the Agent before retrying")
var ErrInstanceInitializationPending = errors.New("Agent initialization is pending; wait for creation to finish or delete the Agent to recover")

func IsInstanceInitializationPending(instance *api.Agent) bool {
	_, pending := instance.Annotations[api.AnnotationInitializationPending]
	return pending
}

func (c *Client) initializeInstance(ctx context.Context, instance *api.Agent, gatewayToken, tailscaleAuthKey string) error {
	if instance.UID == "" {
		return fmt.Errorf("Agent must have a persisted UID")
	}
	namespace := newInstanceNamespace("cetirun-"+instance.Name, instance.Spec.User.Alias)
	namespace.OwnerReferences = []metav1.OwnerReference{registryauth.Owner(instance)}
	// Never adopt an existing namespace, even if the Agent name is available.
	if err := c.client.Create(ctx, namespace); err != nil {
		return fmt.Errorf("create instance namespace: %w", err)
	}
	for _, credential := range []struct{ name, key, value string }{
		{"gateway-token", "OPENCLAW_GATEWAY_TOKEN", gatewayToken},
		{"tailscale-auth", "TAILSCALE_AUTH_KEY", tailscaleAuthKey},
	} {
		if credential.value == "" {
			continue
		}
		if _, err := c.initializingInstance(ctx, instance); err != nil {
			return err
		}
		if err := c.bindCreatedNamespace(ctx, namespace, instance); err != nil {
			return err
		}
		if err := c.createSecret(ctx, namespace.Name, credential.name, map[string][]byte{
			credential.key: []byte(credential.value),
		}); err != nil {
			return fmt.Errorf("create %s secret: %w", credential.name, err)
		}
	}
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		current, err := c.initializingInstance(ctx, instance)
		if err != nil {
			return err
		}
		if err := c.bindCreatedNamespace(ctx, namespace, instance); err != nil {
			return err
		}
		before := current.DeepCopy()
		delete(current.Annotations, api.AnnotationInitializationPending)
		if err := c.client.Patch(ctx, current, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			return err
		}
		*instance = *current
		return nil
	})
}

func (c *Client) initializingInstance(ctx context.Context, instance *api.Agent) (*api.Agent, error) {
	current, err := c.GetInstance(ctx, instance.Name)
	if err != nil {
		return nil, err
	}
	if err := validateInstanceUpdate(current, UpdateInstanceOpts{ExpectedUID: instance.UID, allowInitialization: true}); err != nil {
		return nil, err
	}
	if _, pending := current.Annotations[api.AnnotationInitializationPending]; !pending {
		return nil, ErrInstanceChanged
	}
	return current, nil
}
