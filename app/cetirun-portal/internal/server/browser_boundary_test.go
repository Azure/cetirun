// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package server

import (
	"net/http"
	"net/http/httptest"
	"testing"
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
