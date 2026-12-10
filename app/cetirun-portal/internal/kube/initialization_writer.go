// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/serializer"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/apiutil"
)

// InitializationCreateFunc creates an object without replaying the mutation.
type InitializationCreateFunc func(context.Context, client.Object, ...client.CreateOption) error

// NewInitializationCreator preserves the configured transport while disabling
// client-go retries and HTTP redirects. A later rejection must not hide an
// earlier, possibly committed attempt from the initialization barrier.
func NewInitializationCreator(config *rest.Config, backend client.Client) (InitializationCreateFunc, error) {
	if config == nil || backend == nil {
		return nil, fmt.Errorf("initialization creator requires a config and backend")
	}
	scheme, mapper := backend.Scheme(), backend.RESTMapper()
	if scheme == nil || mapper == nil {
		return nil, fmt.Errorf("initialization creator requires a scheme and REST mapper")
	}
	config = rest.CopyConfig(config)
	configuredHTTPClient, err := rest.HTTPClientFor(config)
	if err != nil {
		return nil, fmt.Errorf("configure initialization transport: %w", err)
	}
	// HTTPClientFor may return http.DefaultClient; never change shared policy.
	httpClient := *configuredHTTPClient
	httpClient.CheckRedirect = func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}
	codecs := serializer.NewCodecFactory(scheme)
	params := runtime.NewParameterCodec(scheme)
	return func(ctx context.Context, obj client.Object, opts ...client.CreateOption) error {
		gvk, err := backend.GroupVersionKindFor(obj)
		if err != nil {
			return fmt.Errorf("resolve initialization object kind: %w", err)
		}
		mapping, err := mapper.RESTMapping(gvk.GroupKind(), gvk.Version)
		if err != nil {
			return fmt.Errorf("map initialization object: %w", err)
		}
		_, unstructured := obj.(runtime.Unstructured)
		restClient, err := apiutil.RESTClientForGVK(gvk, true, unstructured, config, codecs, &httpClient)
		if err != nil {
			return fmt.Errorf("configure initialization REST client: %w", err)
		}
		options := (&client.CreateOptions{}).ApplyOptions(opts)
		raw := &metav1.CreateOptions{}
		if options.Raw != nil {
			raw = options.Raw.DeepCopy()
		}
		// AsCreateOptions overwrites Raw fields even when their corresponding
		// convenience options are absent. Keep raw values and caller ownership.
		if options.DryRun != nil {
			raw.DryRun = options.DryRun
		}
		if options.FieldManager != "" {
			raw.FieldManager = options.FieldManager
		}
		if options.FieldValidation != "" {
			raw.FieldValidation = options.FieldValidation
		}
		err = restClient.Post().
			NamespaceIfScoped(obj.GetNamespace(), mapping.Scope.Name() == meta.RESTScopeNameNamespace).
			Resource(mapping.Resource.Resource).
			VersionedParams(raw, params).
			Body(obj).
			MaxRetries(0).
			Do(ctx).
			Into(obj)
		if err != nil {
			return fmt.Errorf("create initialization object: %w", err)
		}
		obj.GetObjectKind().SetGroupVersionKind(gvk)
		return nil
	}, nil
}

// initializationWriteSettled is only valid for a single, non-replayed attempt.
// Only success or an explicit API rejection proves that no write is still in
// flight. Transport errors and synthetic statuses from proxies prove nothing.
func initializationWriteSettled(err error) bool {
	if err == nil {
		return true
	}
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return false
	}
	var networkError net.Error
	if errors.As(err, &networkError) {
		return false
	}
	// A joined uncertain outcome must not be hidden by another API rejection.
	if joined, ok := err.(interface{ Unwrap() []error }); ok {
		if len(joined.Unwrap()) == 0 {
			return false
		}
		for _, cause := range joined.Unwrap() {
			if !initializationWriteSettled(cause) {
				return false
			}
		}
		return true
	}
	if wrapped, ok := err.(interface{ Unwrap() error }); ok {
		return wrapped.Unwrap() != nil && initializationWriteSettled(wrapped.Unwrap())
	}
	var status apierrors.APIStatus
	if !errors.As(err, &status) || apierrors.IsUnexpectedServerError(err) {
		return false
	}
	s := status.Status()
	if s.Status != metav1.StatusFailure {
		return false
	}
	// Require matching reason and code, not just an HTTP status. In particular,
	// Timeout and ServerTimeout never establish that the write did not commit.
	switch s.Code {
	case http.StatusBadRequest:
		return s.Reason == metav1.StatusReasonBadRequest
	case http.StatusUnauthorized:
		return s.Reason == metav1.StatusReasonUnauthorized
	case http.StatusForbidden:
		return s.Reason == metav1.StatusReasonForbidden
	case http.StatusNotFound:
		return s.Reason == metav1.StatusReasonNotFound
	case http.StatusMethodNotAllowed:
		return s.Reason == metav1.StatusReasonMethodNotAllowed
	case http.StatusConflict:
		return s.Reason == metav1.StatusReasonAlreadyExists || s.Reason == metav1.StatusReasonConflict
	case http.StatusRequestEntityTooLarge:
		return s.Reason == metav1.StatusReasonRequestEntityTooLarge
	case http.StatusUnsupportedMediaType:
		return s.Reason == metav1.StatusReasonUnsupportedMediaType
	case http.StatusUnprocessableEntity:
		return s.Reason == metav1.StatusReasonInvalid
	case http.StatusTooManyRequests:
		return s.Reason == metav1.StatusReasonTooManyRequests
	default:
		return false
	}
}
