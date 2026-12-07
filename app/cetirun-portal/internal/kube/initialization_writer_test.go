// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"sync/atomic"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

func initializationWriterBackend(t *testing.T) client.Client {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := api.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	mapper := meta.NewDefaultRESTMapper([]schema.GroupVersion{corev1.SchemeGroupVersion, api.GroupVersion})
	mapper.Add(corev1.SchemeGroupVersion.WithKind("Namespace"), meta.RESTScopeRoot)
	mapper.Add(corev1.SchemeGroupVersion.WithKind("Secret"), meta.RESTScopeNamespace)
	mapper.Add(api.GroupVersion.WithKind("Agent"), meta.RESTScopeRoot)
	return fake.NewClientBuilder().WithScheme(scheme).WithRESTMapper(mapper).Build()
}

func TestNewInitializationCreatorObjects(t *testing.T) {
	tests := []struct {
		name       string
		obj        client.Object
		path       string
		apiVersion string
		kind       string
	}{
		{"namespace", &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "example"}}, "/api/v1/namespaces", "v1", "Namespace"},
		{"secret", &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "example", Namespace: "example"}, Data: map[string][]byte{"key": []byte("synthetic-value")}},
			"/api/v1/namespaces/example/secrets", "v1", "Secret"},
		{"agent", &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: "example"}},
			"/apis/cetirun.microsoft.com/v1alpha1/agents", "cetirun.microsoft.com/v1alpha1", "Agent"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			var requests atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				if r.Method != http.MethodPost || r.URL.Path != tt.path {
					t.Errorf("request = %s %s, want POST %s", r.Method, r.URL.Path, tt.path)
				}
				query := r.URL.Query()
				if query.Get("fieldValidation") != "Strict" || query.Get("fieldManager") != "initialization-test" ||
					!reflect.DeepEqual(query["dryRun"], []string{"All"}) {
					t.Errorf("create options = %v", query)
				}
				if r.Header.Get("User-Agent") != "initialization-test" {
					t.Errorf("user agent = %q", r.Header.Get("User-Agent"))
				}
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				if body["apiVersion"] != tt.apiVersion || body["kind"] != tt.kind {
					t.Errorf("body GVK = %v/%v", body["apiVersion"], body["kind"])
				}
				metadata := body["metadata"].(map[string]any)
				if metadata["name"] != tt.obj.GetName() {
					t.Errorf("body name = %v", metadata["name"])
				}
				if tt.obj.GetNamespace() != "" && metadata["namespace"] != tt.obj.GetNamespace() {
					t.Errorf("body namespace = %v", metadata["namespace"])
				}
				if tt.kind == "Secret" && body["data"].(map[string]any)["key"] != "c3ludGhldGljLXZhbHVl" {
					t.Errorf("Secret data was not encoded: %v", body["data"])
				}
				metadata["uid"] = "persisted-uid"
				metadata["resourceVersion"] = "42"
				metadata["labels"] = map[string]string{"server": "defaulted"}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusCreated)
				if err := json.NewEncoder(w).Encode(body); err != nil {
					t.Error(err)
				}
			}))
			defer server.Close()
			config := &rest.Config{Host: server.URL, UserAgent: "initialization-test"}
			original := rest.CopyConfig(config)
			create, err := NewInitializationCreator(config, initializationWriterBackend(t))
			if err != nil {
				t.Fatal(err)
			}
			err = create(context.Background(), tt.obj, client.DryRunAll, client.FieldOwner("initialization-test"), client.FieldValidation("Strict"))
			if err != nil {
				t.Fatal(err)
			}
			if requests.Load() != 1 {
				t.Fatalf("requests = %d, want 1", requests.Load())
			}
			if tt.obj.GetUID() != "persisted-uid" || tt.obj.GetResourceVersion() != "42" || tt.obj.GetLabels()["server"] != "defaulted" {
				t.Errorf("server metadata was not decoded: %v", tt.obj)
			}
			if tt.obj.GetObjectKind().GroupVersionKind() != schema.FromAPIVersionAndKind(tt.apiVersion, tt.kind) {
				t.Errorf("returned GVK = %v", tt.obj.GetObjectKind().GroupVersionKind())
			}
			if !reflect.DeepEqual(config, original) {
				t.Error("shared config was modified")
			}
		})
	}
}

func TestNewInitializationCreatorRawOptions(t *testing.T) {
	raw := &metav1.CreateOptions{DryRun: []string{"All"}, FieldManager: "raw-manager", FieldValidation: "Strict"}
	original := raw.DeepCopy()
	expected := raw.DeepCopy()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query := r.URL.Query()
		if query.Get("fieldValidation") != expected.FieldValidation || query.Get("fieldManager") != expected.FieldManager ||
			!reflect.DeepEqual(query["dryRun"], expected.DryRun) {
			t.Errorf("raw options were lost: %v", query)
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusCreated)
		_, _ = io.Copy(w, r.Body)
	}))
	defer server.Close()
	create, err := NewInitializationCreator(&rest.Config{Host: server.URL}, initializationWriterBackend(t))
	if err != nil {
		t.Fatal(err)
	}
	if err := create(context.Background(), &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "example"}},
		&client.CreateOptions{Raw: raw}); err != nil {
		t.Fatal(err)
	}
	expected.FieldManager = "override-manager"
	expected.FieldValidation = "Warn"
	if err := create(context.Background(), &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "example"}},
		&client.CreateOptions{Raw: raw}, client.FieldOwner(expected.FieldManager), client.FieldValidation(expected.FieldValidation)); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(raw, original) {
		t.Error("caller-owned raw options were modified")
	}
}

func TestNewInitializationCreatorNoRetries(t *testing.T) {
	for _, code := range []int{429, 500, 502, 503, 504} {
		t.Run(fmt.Sprint(code), func(t *testing.T) {
			var requests atomic.Int32
			status := apierrors.NewGenericServerResponse(code, "POST", schema.GroupResource{Resource: "namespaces"}, "", "synthetic rejection", 1, false).Status()
			status.TypeMeta = metav1.TypeMeta{APIVersion: "v1", Kind: "Status"}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				w.Header().Set("Retry-After", "1")
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(code)
				_ = json.NewEncoder(w).Encode(status)
			}))
			defer server.Close()
			create, err := NewInitializationCreator(&rest.Config{Host: server.URL}, initializationWriterBackend(t))
			if err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			err = create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "example"}})
			if requests.Load() != 1 {
				t.Fatalf("requests = %d, want 1", requests.Load())
			}
			var apiStatus apierrors.APIStatus
			if !errors.As(err, &apiStatus) || apiStatus.Status().Code != int32(code) {
				t.Fatalf("API error identity lost: %v", err)
			}
			if got := initializationWriteSettled(err); got != (code == 429) {
				t.Errorf("settled = %v for status %d", got, code)
			}
		})
	}
}

func TestNewInitializationCreatorProxyTimeouts(t *testing.T) {
	tests := []struct {
		name        string
		code        int
		contentType string
		body        string
	}{
		{"plain-forbidden", 403, "text/plain", "upstream request timed out"},
		{"plain-throttled", 429, "text/plain", "upstream request timed out"},
		{"unstructured-json", 400, "application/json", `{"error":"upstream request timed out"}`},
		{"structured-timeout", 429, "application/json", `{"apiVersion":"v1","kind":"Status","status":"Failure","reason":"Timeout","code":429}`},
		{"structured-server-timeout", 409, "application/json", `{"apiVersion":"v1","kind":"Status","status":"Failure","reason":"ServerTimeout","code":409}`},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			var requests atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				w.Header().Set("Content-Type", tt.contentType)
				w.Header().Set("Retry-After", "1")
				w.WriteHeader(tt.code)
				_, _ = io.WriteString(w, tt.body)
			}))
			defer server.Close()
			create, err := NewInitializationCreator(&rest.Config{Host: server.URL}, initializationWriterBackend(t))
			if err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			err = create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "example"}})
			if err == nil || initializationWriteSettled(err) {
				t.Fatalf("proxy timeout must remain uncertain: %v", err)
			}
			if requests.Load() != 1 {
				t.Errorf("requests = %d, want 1", requests.Load())
			}
		})
	}
}

func TestNewInitializationCreatorNoRedirects(t *testing.T) {
	for _, code := range []int{307, 308} {
		t.Run(fmt.Sprint(code), func(t *testing.T) {
			var requests, replays atomic.Int32
			destination := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				replays.Add(1)
				w.WriteHeader(http.StatusCreated)
			}))
			defer destination.Close()
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				http.Redirect(w, r, destination.URL+"/replayed", code)
			}))
			defer server.Close()
			defaultClient := *http.DefaultClient
			create, err := NewInitializationCreator(&rest.Config{Host: server.URL}, initializationWriterBackend(t))
			if err != nil {
				t.Fatal(err)
			}
			err = create(context.Background(), &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "example"}})
			if err == nil || initializationWriteSettled(err) {
				t.Fatalf("redirect must remain uncertain: %v", err)
			}
			if requests.Load() != 1 || replays.Load() != 0 {
				t.Errorf("requests = %d, redirect replays = %d", requests.Load(), replays.Load())
			}
			if !reflect.DeepEqual(*http.DefaultClient, defaultClient) {
				t.Error("shared HTTP client was modified")
			}
		})
	}
}

type initializationWriterRoundTripper func(*http.Request) (*http.Response, error)

func (f initializationWriterRoundTripper) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

func TestNewInitializationCreatorTransport(t *testing.T) {
	var requests, transportCalls atomic.Int32
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusCreated)
		_, _ = io.Copy(w, r.Body)
	}))
	defer server.Close()
	config := &rest.Config{
		Host: server.URL, Transport: server.Client().Transport, Timeout: 2 * time.Second,
		WrapTransport: func(base http.RoundTripper) http.RoundTripper {
			return initializationWriterRoundTripper(func(r *http.Request) (*http.Response, error) {
				transportCalls.Add(1)
				return base.RoundTrip(r)
			})
		},
	}
	create, err := NewInitializationCreator(config, initializationWriterBackend(t))
	if err != nil {
		t.Fatal(err)
	}
	if err := create(context.Background(), &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "example"}}); err != nil {
		t.Fatal(err)
	}
	if requests.Load() != 1 || transportCalls.Load() != 1 {
		t.Errorf("configured TLS transport not used: requests=%d transport=%d", requests.Load(), transportCalls.Load())
	}
}

func TestNewInitializationCreatorErrorIdentity(t *testing.T) {
	sentinel := errors.New("synthetic transport failure")
	for _, cause := range []error{context.Canceled, context.DeadlineExceeded, sentinel} {
		t.Run(cause.Error(), func(t *testing.T) {
			config := &rest.Config{Host: "https://example.invalid", Transport: initializationWriterRoundTripper(func(*http.Request) (*http.Response, error) {
				return nil, cause
			})}
			create, err := NewInitializationCreator(config, initializationWriterBackend(t))
			if err != nil {
				t.Fatal(err)
			}
			err = create(context.Background(), &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "example"}})
			if !errors.Is(err, cause) || initializationWriteSettled(err) {
				t.Errorf("uncertain error identity lost: %v", err)
			}
		})
	}
}

func TestInitializationWriteSettled(t *testing.T) {
	resource := schema.GroupResource{Resource: "secrets"}
	for _, code := range []int{400, 401, 403, 404, 405, 409, 413, 415, 422, 429} {
		t.Run(fmt.Sprint(code), func(t *testing.T) {
			err := apierrors.NewGenericServerResponse(code, "POST", resource, "example", "synthetic rejection", 0, false)
			if code == http.StatusRequestEntityTooLarge {
				err = apierrors.NewRequestEntityTooLargeError("synthetic rejection")
			}
			for _, outcome := range []error{err, fmt.Errorf("outer: %w", err)} {
				if !initializationWriteSettled(outcome) {
					t.Errorf("explicit API rejection was not settled: %v", outcome)
				}
			}
			proxy := apierrors.NewGenericServerResponse(code, "POST", resource, "", "upstream request timed out", 0, true)
			if initializationWriteSettled(proxy) || initializationWriteSettled(fmt.Errorf("outer: %w", proxy)) {
				t.Error("synthetic proxy status must remain uncertain")
			}
		})
	}
	if !initializationWriteSettled(nil) {
		t.Error("success must be settled")
	}
	uncertain := []error{
		context.Canceled,
		context.DeadlineExceeded,
		io.EOF,
		errors.New("HTTP 403: upstream timeout"),
		&net.OpError{Op: "write", Net: "tcp", Err: io.EOF},
		&url.Error{Op: "Post", URL: "https://example.invalid", Err: context.DeadlineExceeded},
		apierrors.NewTimeoutError("synthetic timeout", 1),
		apierrors.NewServerTimeout(resource, "create", 1),
		apierrors.NewInternalError(errors.New("synthetic failure")),
		apierrors.NewServiceUnavailable("synthetic failure"),
		&apierrors.StatusError{ErrStatus: metav1.Status{Code: 403}},
		&apierrors.StatusError{ErrStatus: metav1.Status{Status: metav1.StatusFailure, Code: 403, Reason: metav1.StatusReasonUnknown}},
		&apierrors.StatusError{ErrStatus: metav1.Status{Status: metav1.StatusFailure, Code: 429, Reason: metav1.StatusReasonTimeout}},
		&apierrors.StatusError{ErrStatus: metav1.Status{Status: metav1.StatusFailure, Code: 409, Reason: metav1.StatusReasonServerTimeout}},
		errors.Join(apierrors.NewAlreadyExists(resource, "example"), io.EOF),
		errors.Join(apierrors.NewAlreadyExists(resource, "example"), context.Canceled),
	}
	for _, code := range []int{0, 200, 307, 308, 408, 418, 500, 502, 503, 504, 599} {
		uncertain = append(uncertain, apierrors.NewGenericServerResponse(code, "POST", resource, "", "unknown outcome", 0, false))
	}
	for i, err := range uncertain {
		t.Run(fmt.Sprintf("uncertain-%d", i), func(t *testing.T) {
			for _, outcome := range []error{err, fmt.Errorf("outer: %w", err)} {
				if initializationWriteSettled(outcome) {
					t.Errorf("uncertain outcome was classified as settled: %v", outcome)
				}
			}
		})
	}
}
