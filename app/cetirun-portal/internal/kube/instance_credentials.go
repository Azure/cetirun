// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"fmt"
	"maps"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/internal/instanceinitialization"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// Ordinary edits only observe namespaces. Only initialization may create one.
func (c *Client) instanceEditNamespace(ctx context.Context, instance *api.Agent, opts UpdateInstanceOpts, expectedUID types.UID) (*corev1.Namespace, error) {
	namespace := &corev1.Namespace{}
	if err := c.client.Get(ctx, client.ObjectKey{Name: "cetirun-" + instance.Name}, namespace); err != nil {
		if apierrors.IsNotFound(err) {
			return nil, fmt.Errorf("%w: instance namespace is missing", ErrInstanceChanged)
		}
		return nil, err
	}
	// A namespace lookup may outlive the Agent that authorized the edit.
	current, err := c.GetInstanceByName(ctx, instance.Name)
	if err != nil {
		if apierrors.IsNotFound(err) {
			return nil, ErrInstanceChanged
		}
		return nil, err
	}
	if err := validateInstanceUpdate(current, opts); err != nil {
		return nil, err
	}
	if err := instanceinitialization.ValidateNamespace(namespace); err != nil {
		return nil, err
	}
	if current.UID == "" || current.UID != instance.UID || namespace.UID == "" || !namespace.DeletionTimestamp.IsZero() ||
		expectedUID != "" && namespace.UID != expectedUID ||
		current.Status.Namespace != "" && current.Status.Namespace != namespace.Name ||
		len(namespace.OwnerReferences) != 1 {
		return nil, fmt.Errorf("%w: instance namespace identity or ownership is unverified", ErrInstanceChanged)
	}
	// The bootstrap receipt identifies initialization cleanup, not every future
	// namespace incarnation. Each new edit pins the currently verified owner;
	// expectedUID prevents that request from crossing a later recreation.
	// Reuse the diagnostic ownership/Agent annotation rules, but never its
	// ownerless legacy fallback for a credential write.
	if err := verifyDiagnosticNamespace(namespace, current); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrInstanceChanged, err)
	}
	return namespace, nil
}

func (c *Client) updateInstanceSecret(ctx context.Context, instance *api.Agent, namespace *corev1.Namespace, opts UpdateInstanceOpts, name string, data map[string][]byte) error {
	if _, err := c.instanceEditNamespace(ctx, instance, opts, namespace.UID); err != nil {
		return err
	}
	secret := &corev1.Secret{}
	err := c.client.Get(ctx, client.ObjectKey{Namespace: namespace.Name, Name: name}, secret)
	create := apierrors.IsNotFound(err)
	if create {
		secret, err = newCredentialSecret(namespace.Name, name, data)
	} else if err == nil {
		if secret.UID == "" || secret.ResourceVersion == "" {
			return fmt.Errorf("%w: credential Secret has no persisted identity", ErrInstanceChanged)
		}
		// Keep the session key and other chart-managed fields, as well as the
		// UID/resourceVersion preconditions of the Secret that was read.
		if secret.Data == nil {
			secret.Data = map[string][]byte{}
		}
		maps.Copy(secret.Data, data)
		err = ensureCetiRunAuthKey(secret, name)
	}
	if err != nil {
		return err
	}
	if _, err := c.instanceEditNamespace(ctx, instance, opts, namespace.UID); err != nil {
		return err
	}
	if create {
		// Kubernetes Secret CREATE has no namespace-UID precondition. These
		// rechecks reject observed changes, not a delayed CREATE after the last
		// check. In particular, they are not a namespace lifetime fence.
		return c.client.Create(ctx, secret)
	}
	// Never retry a stale update against a replacement Secret.
	return c.client.Update(ctx, secret)
}
