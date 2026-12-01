// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package instanceauth

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
)

// This optional browser test uses only loopback TLS and synthetic identities.
// It tests the real session handlers and Chromium's cookie/origin behavior; it
// does not qualify Envoy, Entra, workload images or a live deployment.
func TestInstanceAuthChromiumIsolation(t *testing.T) {
	module := os.Getenv("CETIRUN_PLAYWRIGHT_MODULE")
	if module == "" {
		t.Skip("set CETIRUN_PLAYWRIGHT_MODULE to a pinned local playwright module")
	}
	s, _, _ := fixture(t)
	var writes atomic.Int32
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Host == "portal.example.com" {
			switch r.URL.Path {
			case AuthorizePath:
				s.Authorize(w, r.WithContext(auth.NewContext(r.Context(), owner)))
			case LogoutPath:
				s.Logout(w, r)
			case "/":
				w.Header().Set("Content-Type", "text/html")
				fmt.Fprint(w, "<!doctype html><title>Portal</title>")
			default:
				if !BrowserRequestAllowed(r.Method, r.Host, r.Header) {
					http.Error(w, "forbidden", 403)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprint(w, `{"portalSecret":"private"}`)
			}
			return
		}
		if r.URL.Path == AuthPrefix+"start" {
			s.Start(w, r)
			return
		}
		if r.URL.Path == AuthPrefix+"callback" {
			s.Callback(w, r)
			return
		}
		checkRequest := r.Clone(r.Context())
		checkRequest.Header.Set("X-CetiRun-Request-Host", r.Host)
		checkRequest.Header.Set("X-CetiRun-Request-Path", r.URL.RequestURI())
		checkRequest.Header.Set("X-CetiRun-Request-Method", r.Method)
		decision := httptest.NewRecorder()
		s.Check(decision, checkRequest)
		if decision.Code != http.StatusOK {
			for k, v := range decision.Header() {
				w.Header()[k] = v
			}
			w.WriteHeader(decision.Code)
			w.Write(decision.Body.Bytes())
			return
		}
		switch r.URL.Path {
		case "/":
			w.Header().Set("Content-Type", "text/html")
			fmt.Fprint(w, `<!doctype html><title>Instance</title><script>localStorage.setItem("instance-record",location.host)</script>`)
		case "/write":
			writes.Add(1)
			w.WriteHeader(204)
		case "/data":
			// Even a workload allowing credentialed CORS cannot bypass ingress auth.
			w.Header().Set("Access-Control-Allow-Origin", "https://"+hostA)
			w.Header().Set("Access-Control-Allow-Credentials", "true")
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(map[string]any{"host": r.Host, "writes": writes.Load()})
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	cmd := exec.Command("node", "browser.cjs")
	cmd.Env = append(os.Environ(), "CETIRUN_PLAYWRIGHT_MODULE="+module, "CETIRUN_BROWSER_ENDPOINT="+strings.TrimPrefix(server.URL, "https://"))
	if output, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("browser isolation: %v\n%s", err, output)
	} else {
		t.Log(strings.TrimSpace(string(output)))
	}
	if writes.Load() != 1 {
		t.Fatalf("cross-origin request reached a workload: writes=%d", writes.Load())
	}
}
