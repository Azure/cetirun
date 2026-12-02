// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package server

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"testing/fstest"

	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/config"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/handler"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/instanceauth"
)

func TestPortalRejectsSiblingOriginDespiteSameSite(t *testing.T) {
	for _, method := range []string{"GET", "POST", "PATCH", "DELETE"} {
		t.Run(method, func(t *testing.T) {
			called := false
			h := portalBrowserBoundary("https://portal.example.com", http.HandlerFunc(func(http.ResponseWriter, *http.Request) { called = true }))
			r := httptest.NewRequest(method, "https://portal.example.com/api/v1/instances", nil)
			r.Header.Set("Origin", "https://a.apps.example.com")
			r.Header.Set("Sec-Fetch-Site", "same-site")
			w := httptest.NewRecorder()
			h.ServeHTTP(w, r)
			if w.Code != 403 || called {
				t.Fatal("sibling page reached Portal API")
			}
			r.Header.Set("Origin", "https://portal.example.com")
			r.Header.Set("Sec-Fetch-Site", "same-origin")
			w = httptest.NewRecorder()
			h.ServeHTTP(w, r)
			if !called || w.Code != 200 {
				t.Fatal("Portal's own request was blocked")
			}
		})
	}
}

type unavailableFamilyStore struct{ instanceauth.Store }

func (unavailableFamilyStore) Get(context.Context, string) ([]byte, error) {
	return nil, errors.New("synthetic family store unavailable")
}

func TestAuditedAPIPreservesBrowserAndSessionBoundary(t *testing.T) {
	const origin = "https://portal.example.com"
	mux := New(fstest.MapFS{}, &handler.InstanceHandler{
		Config:       config.Config{PortalOrigin: origin},
		InstanceAuth: &instanceauth.Service{PortalOrigin: origin, Store: unavailableFamilyStore{}},
	}, &handler.HealthHandler{}, &handler.FeaturesHandler{}, &handler.ConfigHandler{}, &handler.MeHandler{},
		&handler.AdminTeamHandler{}, &handler.AdminInstanceHandler{}, &handler.AdminPolicyHandler{},
		auth.Middleware(nil), auth.RequireAdmin())
	for _, tc := range []struct {
		name, method, path, requestOrigin string
		signedIn, familyCookie            bool
		status, auditCount                int
	}{
		{"unauthenticated", "POST", "/api/v1/instances/alice/resume", origin, false, false, 401, 0},
		{"sibling origin", "POST", "/api/v1/instances/alice/resume", "https://a.apps.example.com", true, false, 403, 0},
		{"audited change", "POST", "/api/v1/instances/alice/resume", origin, true, false, 428, 1},
		{"family observation", "GET", "/api/v1/usage", origin, true, true, 503, 0},
		{"handoff route", "GET", instanceauth.AuthorizePath, origin, true, false, 403, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := captureServerLogs(t)
			r := httptest.NewRequest(tc.method, origin+tc.path, nil)
			r.Header.Set("Origin", tc.requestOrigin)
			if tc.signedIn {
				r.Header.Set("X-Auth-Request-Email", "alice@example.com")
			}
			if tc.familyCookie {
				r.AddCookie(&http.Cookie{Name: instanceauth.FamilyCookie, Value: strings.Repeat("A", 43)})
			}
			w := httptest.NewRecorder()
			mux.ServeHTTP(w, r)
			if w.Code != tc.status {
				t.Fatalf("status=%d body=%s, want %d", w.Code, w.Body.String(), tc.status)
			}
			lines := auditLines(t, logs)
			if len(lines) != tc.auditCount {
				t.Fatalf("audit lines=%+v, want %d", lines, tc.auditCount)
			}
			if len(lines) == 1 && (lines[0].Action != "agent.resume" || lines[0].Actor.Alias != "alice") {
				t.Fatalf("unexpected audit attribution: %+v", lines)
			}
		})
	}
}
