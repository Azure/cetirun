// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package server

import (
	"net/http"
	"strings"

	"github.com/Azure/CetiRun/app/cetirun-portal/internal/instanceauth"
)

// The gateway's OIDC identity authenticates the user, not the page issuing a
// request. All management endpoints share the same exact-origin browser guard.
func portalBrowserBoundary(origin string, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if origin != "" && ("https://"+r.Host != origin || !instanceauth.BrowserRequestAllowed(r.Method, strings.TrimPrefix(origin, "https://"), r.Header)) {
			http.Error(w, "Request origin is not allowed", http.StatusForbidden)
			return
		}
		next.ServeHTTP(w, r)
	})
}
