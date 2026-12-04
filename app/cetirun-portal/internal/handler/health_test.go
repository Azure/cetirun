// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestReadinessRequiresSessionStoreButLivenessDoesNot(t *testing.T) {
	h := &HealthHandler{KubeClient: newFakeClient(), SessionStorePing: func(context.Context) error {
		return errors.New("synthetic store unavailable")
	}}
	w := httptest.NewRecorder()
	h.Readiness(w, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("readiness = %d", w.Code)
	}
	w = httptest.NewRecorder()
	h.Liveness(w, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if w.Code != http.StatusOK {
		t.Fatalf("liveness = %d", w.Code)
	}
}

func TestReadinessRequiresSynchronizedAuthorizationView(t *testing.T) {
	h := &HealthHandler{InstanceCacheReady: func(context.Context) error { return errors.New("synthetic watch failure") }}
	w := httptest.NewRecorder()
	h.Readiness(w, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("readiness = %d", w.Code)
	}
}

func TestLiveness(t *testing.T) {
	h := &HealthHandler{
		KubeClient: newFakeClient(),
	}

	req := httptest.NewRequest(http.MethodGet, "/healthz", nil)
	w := httptest.NewRecorder()

	h.Liveness(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("status = %d, want %d", w.Code, http.StatusOK)
	}
	if w.Body.String() != "ok" {
		t.Errorf("body = %q, want %q", w.Body.String(), "ok")
	}
}

func TestReadiness_Healthy(t *testing.T) {
	h := &HealthHandler{
		KubeClient: newFakeClient(),
	}

	req := httptest.NewRequest(http.MethodGet, "/readyz", nil)
	w := httptest.NewRecorder()

	h.Readiness(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("status = %d, want %d", w.Code, http.StatusOK)
	}
	if w.Body.String() != "ok" {
		t.Errorf("body = %q, want %q", w.Body.String(), "ok")
	}
}
