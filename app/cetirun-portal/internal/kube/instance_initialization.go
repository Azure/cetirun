// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/util/retry"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

var ErrInstanceInitializationFailed = errors.New("Agent was created but initialization failed")
var ErrInstanceInitializationPending = errors.New("Agent initialization is pending; deletion can finish only after initialization writes are confirmed drained")
var ErrInitializationWritesUnconfirmed = errors.New("initialization writes are unconfirmed; cleanup is held until administrator recovery independently proves the original Portal writer and requests are quiescent")

func IsInstanceInitializationPending(instance *api.Agent) bool {
	_, pending := instance.Annotations[api.AnnotationInitializationPending]
	return pending || slices.Contains(instance.Finalizers, api.FinalizerInitializationWriter)
}

func (c *Client) initializeInstance(ctx context.Context, instance *api.Agent, gatewayToken, tailscaleAuthKey string) error {
	settled := true
	var namespaceUID types.UID
	err := c.writeInstanceCredentials(ctx, instance, gatewayToken, tailscaleAuthKey, &settled, &namespaceUID)
	// Deliberately not deferred: a panic or process loss must retain the barrier.
	if !settled {
		return fmt.Errorf("%w: %w", ErrInitializationWritesUnconfirmed, err)
	}
	ackCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
	defer cancel()
	if ackErr := c.acknowledgeInitialization(ackCtx, instance, err == nil, namespaceUID); ackErr != nil {
		return errors.Join(err, fmt.Errorf("%w: persist initialization acknowledgement: %w", ErrInitializationWritesUnconfirmed, ackErr))
	}
	if err == nil && !instance.DeletionTimestamp.IsZero() {
		err = fmt.Errorf("Agent is deleting")
	}
	if err != nil {
		return fmt.Errorf("initialization writes drained; delete the Agent before retrying: %w", err)
	}
	return nil
}

func (c *Client) writeInstanceCredentials(ctx context.Context, instance *api.Agent, gatewayToken, tailscaleAuthKey string, settled *bool, namespaceUID *types.UID) error {
	if instance.UID == "" {
		return fmt.Errorf("Agent must have a persisted UID")
	}
	if _, err := c.initializingInstance(ctx, instance); err != nil {
		return err
	}
	namespace := newInstanceNamespace("cetirun-"+instance.Name, instance.Spec.User.Alias)
	namespace.OwnerReferences = []metav1.OwnerReference{registryauth.Owner(instance)}
	namespace.Finalizers = []string{api.FinalizerInitializationWriter}
	create := func(object client.Object) error {
		*settled = false
		err := c.initializationCreate(ctx, object, client.FieldValidation(metav1.FieldValidationStrict))
		*settled = initializationWriteSettled(err)
		return err
	}
	// Never adopt an existing namespace, even if the Agent name is available.
	if err := create(namespace); err != nil {
		return fmt.Errorf("create instance namespace: %w", err)
	}
	if namespace.UID == "" {
		*settled = false
		return fmt.Errorf("namespace CREATE returned no persisted UID")
	}
	// Keep the CREATE identity even if orphan GC removes its owner reference
	// before this writer finishes. Persist it atomically with the drain receipt.
	*namespaceUID = namespace.UID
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
		if _, err := c.initializingNamespace(ctx, namespace, instance); err != nil {
			return err
		}
		secret, err := newCredentialSecret(namespace.Name, credential.name, map[string][]byte{
			credential.key: []byte(credential.value),
		})
		if err != nil {
			return err
		}
		if err := create(secret); err != nil {
			return fmt.Errorf("create %s secret: %w", credential.name, err)
		}
	}
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		if _, err := c.initializingInstance(ctx, instance); err != nil {
			return err
		}
		current, err := c.initializingNamespace(ctx, namespace, instance)
		if err != nil {
			return err
		}
		before := current.DeepCopy()
		before.UID = ""
		current.Finalizers = slices.DeleteFunc(current.Finalizers, func(f string) bool { return f == api.FinalizerInitializationWriter })
		return c.client.Patch(ctx, current, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{}))
	})
}

func (c *Client) initializingNamespace(ctx context.Context, created *corev1.Namespace, instance *api.Agent) (*corev1.Namespace, error) {
	current := &corev1.Namespace{}
	if err := c.client.Get(ctx, client.ObjectKeyFromObject(created), current); err != nil {
		return nil, err
	}
	if created.UID == "" || current.UID != created.UID || !current.DeletionTimestamp.IsZero() ||
		len(current.OwnerReferences) != 1 || current.OwnerReferences[0] != registryauth.Owner(instance) ||
		!slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) {
		return nil, fmt.Errorf("initializing namespace lost its UID, owner, writer pin or active lifetime")
	}
	return current, nil
}

func (c *Client) acknowledgeInitialization(ctx context.Context, instance *api.Agent, complete bool, namespaceUID types.UID) error {
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		current, err := c.GetInstance(ctx, instance.Name)
		if err != nil {
			return err
		}
		if instance.UID == "" || current.UID != instance.UID || current.ResourceVersion == "" ||
			current.Annotations[api.AnnotationInitializationPending] != "true" ||
			!slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) ||
			current.Annotations[api.AnnotationInitializationWritesDrained] != "" {
			return ErrInstanceChanged
		}
		if _, bound := current.Annotations[api.AnnotationInitializationNamespaceUID]; bound {
			return ErrInstanceChanged
		}
		before := current.DeepCopy()
		before.UID = ""
		current.Finalizers = slices.DeleteFunc(current.Finalizers, func(f string) bool { return f == api.FinalizerInitializationWriter })
		current.Annotations[api.AnnotationInitializationWritesDrained] = "true"
		if namespaceUID != "" {
			current.Annotations[api.AnnotationInitializationNamespaceUID] = string(namespaceUID)
		}
		deleting := !current.DeletionTimestamp.IsZero()
		if complete && !deleting {
			delete(current.Annotations, api.AnnotationInitializationPending)
		}
		if err := c.client.Patch(ctx, current, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{})); err != nil {
			return err
		}
		*instance = *current
		return nil
	})
}

// InitializationRecoveryGuidance distinguishes a durable drain receipt from an
// unresolved writer; requesting deletion alone cannot settle an unknown CREATE.
func InitializationRecoveryGuidance(instance *api.Agent) string {
	if instance != nil && instance.Annotations[api.AnnotationInitializationWritesDrained] == "true" &&
		!slices.Contains(instance.Finalizers, api.FinalizerInitializationWriter) {
		return "Initialization writes are drained; delete the Agent before retrying."
	}
	return ErrInitializationWritesUnconfirmed.Error()
}

func (c *Client) initializingInstance(ctx context.Context, instance *api.Agent) (*api.Agent, error) {
	current, err := c.GetInstance(ctx, instance.Name)
	if err != nil {
		return nil, err
	}
	if err := validateInstanceUpdate(current, UpdateInstanceOpts{ExpectedUID: instance.UID, allowInitialization: true}); err != nil {
		return nil, err
	}
	if current.Annotations[api.AnnotationInitializationPending] != "true" ||
		!slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) {
		return nil, ErrInstanceChanged
	}
	return current, nil
}
