// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package auth

import (
	"crypto/rand"
	"crypto/rsa"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestWriteError(t *testing.T) {
	w := httptest.NewRecorder()
	writeError(w, http.StatusUnauthorized, "test_code", "test message")

	if w.Code != http.StatusUnauthorized {
		t.Errorf("status = %d, want %d", w.Code, http.StatusUnauthorized)
	}

	ct := w.Header().Get("Content-Type")
	if ct != "application/json" {
		t.Errorf("Content-Type = %q, want %q", ct, "application/json")
	}

	var body map[string]any
	if err := json.NewDecoder(w.Body).Decode(&body); err != nil {
		t.Fatalf("failed to decode response body: %v", err)
	}

	errObj, ok := body["error"].(map[string]any)
	if !ok {
		t.Fatal("response missing 'error' field")
	}
	if errObj["code"] != "test_code" {
		t.Errorf("error code = %v, want %q", errObj["code"], "test_code")
	}
	if errObj["message"] != "test message" {
		t.Errorf("error message = %v, want %q", errObj["message"], "test message")
	}
}

func TestMiddlewareUsesPortalOnlyIdentityTokenHeader(t *testing.T) {
	tenant := "11111111-1111-1111-1111-111111111111"
	client := "22222222-2222-2222-2222-222222222222"
	object := "33333333-3333-3333-3333-333333333333"
	verifier, err := NewOIDCVerifier(tenant, client, "AzureCloud")
	if err != nil {
		t.Fatal(err)
	}
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	verifier.keys["test-key"] = &key.PublicKey
	verifier.fetched = time.Now()
	token := signedToken(t, key, map[string]any{
		"iss": "https://login.microsoftonline.com/" + tenant + "/v2.0",
		"aud": client, "tid": tenant, "oid": object,
		"login_hint": "opaque-login-hint==",
		"nbf":        time.Now().Add(-time.Minute).Unix(), "exp": time.Now().Add(time.Minute).Unix(),
	})
	var captured Claims
	handler := Middleware(nil, verifier)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		captured, _ = ClaimsFromContext(r.Context())
		w.WriteHeader(http.StatusNoContent)
	}))
	req := httptest.NewRequest(http.MethodGet, "/api/test", nil)
	req.Header.Set("X-Auth-Request-Preferred-Username", "alice@example.com")
	req.Header.Set(portalIdentityTokenHeader, "Bearer "+token)
	req.Header.Set("Authorization", "Bearer client-controlled-value")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, req)
	if w.Code != http.StatusNoContent || captured.TenantID != tenant || captured.ObjectID != object || captured.LoginHint != "opaque-login-hint==" {
		t.Fatalf("Portal-only identity token was not verified: status=%d claims=%#v", w.Code, captured)
	}
}

func TestMiddlewareVerifiedAdminRequiresObjectID(t *testing.T) {
	const tenant = "11111111-1111-1111-1111-111111111111"
	const client = "22222222-2222-2222-2222-222222222222"
	const owner = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
	const other = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
	verifier, err := NewOIDCVerifier(tenant, client, "AzureCloud")
	if err != nil {
		t.Fatal(err)
	}
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	verifier.keys["test-key"] = &key.PublicKey
	verifier.fetched = time.Now()
	for _, tc := range []struct {
		name, username, tenant, object string
		admins                         []string
		want                           int
	}{
		{"alias in another domain", "alice@example.org", tenant, other, []string{"alice"}, http.StatusForbidden},
		{"reassigned username", "alice@example.com", tenant, other, []string{"alice", owner}, http.StatusForbidden},
		{"object ID owner", "alice@example.com", tenant, owner, []string{owner}, http.StatusNoContent},
		{"renamed owner", "renamed@example.org", tenant, owner, []string{owner}, http.StatusNoContent},
		{"case insensitive object ID", "renamed@example.org", tenant, owner, []string{strings.ToUpper(owner)}, http.StatusNoContent},
		{"same object in another tenant", "alice@example.com", other, owner, []string{owner}, http.StatusUnauthorized},
	} {
		t.Run(tc.name, func(t *testing.T) {
			handler := Middleware(NewAdminSet(tc.admins), verifier)(RequireAdmin()(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusNoContent)
			})))
			req := httptest.NewRequest(http.MethodGet, "/api/v1/admin/teams", nil)
			req.Header.Set("X-Auth-Request-Preferred-Username", tc.username)
			req.Header.Set(portalIdentityTokenHeader, "Bearer "+signedToken(t, key, map[string]any{
				"iss": "https://login.microsoftonline.com/" + tc.tenant + "/v2.0",
				"aud": client, "tid": tc.tenant, "oid": tc.object,
				"exp": time.Now().Add(time.Minute).Unix(),
			}))
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, req)
			if w.Code != tc.want {
				t.Fatalf("status=%d, want %d: %s", w.Code, tc.want, w.Body.String())
			}
		})
	}
}

func TestMiddlewareAdminGroups(t *testing.T) {
	const tenant = "11111111-1111-1111-1111-111111111111"
	const client = "22222222-2222-2222-2222-222222222222"
	const user = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
	const group = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
	const other = "cccccccc-cccc-cccc-cccc-cccccccccccc"
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	otherKey, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	verifier, err := NewOIDCVerifier(tenant, client, "AzureCloud")
	if err != nil {
		t.Fatal(err)
	}
	verifier.keys["test-key"] = &key.PublicKey
	verifier.fetched = time.Now()
	for _, tc := range []struct {
		name                      string
		claims                    map[string]any
		users, groups             []string
		legacy, wrongKey, noToken bool
		want                      int
	}{
		{name: "member", claims: map[string]any{"groups": []string{group}}, groups: []string{group}, want: http.StatusNoContent},
		{name: "second group matches", claims: map[string]any{"groups": []string{other, group}}, groups: []string{group}, want: http.StatusNoContent},
		{name: "case insensitive", claims: map[string]any{"groups": []string{strings.ToUpper(group)}}, groups: []string{group}, want: http.StatusNoContent},
		{name: "nonmember with forged header", claims: map[string]any{"groups": []string{other}}, groups: []string{group}, want: http.StatusForbidden},
		{name: "missing groups with forged header", groups: []string{group}, want: http.StatusForbidden},
		{name: "null groups", claims: map[string]any{"groups": nil}, groups: []string{group}, want: http.StatusForbidden},
		{name: "empty groups", claims: map[string]any{"groups": []string{}}, groups: []string{group}, want: http.StatusForbidden},
		{name: "group name", claims: map[string]any{"groups": []string{"portal-admins"}}, groups: []string{"portal-admins"}, want: http.StatusForbidden},
		{name: "malformed group list", claims: map[string]any{"groups": group}, groups: []string{group}, want: http.StatusForbidden},
		{name: "mixed group types", claims: map[string]any{"groups": []any{group, 42}}, groups: []string{group}, want: http.StatusForbidden},
		{name: "invalid ID in group list", claims: map[string]any{"groups": []string{group, "invalid"}}, groups: []string{group}, want: http.StatusForbidden},
		{name: "overage with groups", claims: map[string]any{"groups": []string{group}, "_claim_names": map[string]string{"groups": "src1"}}, groups: []string{group}, want: http.StatusForbidden},
		{name: "hasgroups overage", claims: map[string]any{"groups": []string{group}, "hasgroups": true}, groups: []string{group}, want: http.StatusForbidden},
		{name: "unrelated distributed claim", claims: map[string]any{"groups": []string{group}, "_claim_names": map[string]string{"email": "src1"}}, groups: []string{group}, want: http.StatusNoContent},
		{name: "no admin configuration", claims: map[string]any{"groups": []string{group}}, want: http.StatusForbidden},
		{name: "group is not a user entry", claims: map[string]any{"groups": []string{group}}, users: []string{group}, want: http.StatusForbidden},
		{name: "user is not a group entry", groups: []string{user}, want: http.StatusForbidden},
		{name: "object ID fallback with malformed groups", claims: map[string]any{"groups": "malformed"}, users: []string{user}, groups: []string{group}, want: http.StatusNoContent},
		{name: "object ID fallback with overage", claims: map[string]any{"hasgroups": true}, users: []string{user}, groups: []string{group}, want: http.StatusNoContent},
		{name: "wrong tenant", claims: map[string]any{"groups": []string{group}, "tid": other}, groups: []string{group}, want: http.StatusUnauthorized},
		{name: "wrong audience", claims: map[string]any{"groups": []string{group}, "aud": other}, groups: []string{group}, want: http.StatusUnauthorized},
		{name: "expired", claims: map[string]any{"groups": []string{group}, "exp": time.Now().Add(-time.Minute).Unix()}, groups: []string{group}, want: http.StatusUnauthorized},
		{name: "wrong signing key", claims: map[string]any{"groups": []string{group}}, groups: []string{group}, wrongKey: true, want: http.StatusUnauthorized},
		{name: "no token", groups: []string{group}, noToken: true, want: http.StatusUnauthorized},
		{name: "legacy ignores signed groups and headers", claims: map[string]any{"groups": []string{group}}, groups: []string{group}, legacy: true, want: http.StatusForbidden},
		{name: "legacy alias remains admin", users: []string{"alice"}, groups: []string{group}, legacy: true, want: http.StatusNoContent},
	} {
		t.Run(tc.name, func(t *testing.T) {
			claims := map[string]any{
				"iss": "https://login.microsoftonline.com/" + tenant + "/v2.0",
				"aud": client, "tid": tenant, "oid": user,
				"exp": time.Now().Add(time.Minute).Unix(),
			}
			for name, value := range tc.claims {
				claims[name] = value
			}
			signingKey := key
			if tc.wrongKey {
				signingKey = otherKey
			}
			req := httptest.NewRequest(http.MethodGet, "/api/v1/admin/teams", nil)
			req.Header.Set("X-Auth-Request-Preferred-Username", "alice@example.com")
			// A login gateway header cannot supply Portal administration.
			req.Header.Set("X-Auth-Request-Groups", group)
			if !tc.noToken {
				req.Header.Set(portalIdentityTokenHeader, "Bearer "+signedToken(t, signingKey, claims))
			}
			activeVerifier := verifier
			if tc.legacy {
				activeVerifier = nil
			}
			middleware := MiddlewareWithGroups(NewAdminSet(tc.users), NewAdminSet(tc.groups), activeVerifier)
			endpoint := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
			w := httptest.NewRecorder()
			middleware(RequireAdmin()(endpoint)).ServeHTTP(w, req)
			if w.Code != tc.want {
				t.Fatalf("admin status=%d, want %d: %s", w.Code, tc.want, w.Body.String())
			}
			if tc.want == http.StatusForbidden {
				// Lack of admin membership must not prevent ordinary Portal use.
				w = httptest.NewRecorder()
				middleware(endpoint).ServeHTTP(w, req)
				if w.Code != http.StatusNoContent {
					t.Fatalf("ordinary Portal access rejected: %d %s", w.Code, w.Body.String())
				}
			}
		})
	}
}

func TestMiddleware_MissingAuthHeaders(t *testing.T) {
	handler := Middleware(nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodGet, "/api/test", nil)
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, req)

	if w.Code != http.StatusUnauthorized {
		t.Errorf("status = %d, want %d", w.Code, http.StatusUnauthorized)
	}
}

func TestMiddleware_ValidAuthHeaders(t *testing.T) {
	var capturedClaims Claims
	handler := Middleware(nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		claims, ok := ClaimsFromContext(r.Context())
		if !ok {
			t.Error("claims not found in context")
		}
		capturedClaims = claims
		w.WriteHeader(http.StatusOK)
	}))

	req := httptest.NewRequest(http.MethodGet, "/api/test", nil)
	req.Header.Set("X-Auth-Request-Preferred-Username", "alice@example.com")
	req.Header.Set("X-Auth-Request-Email", "alice@example.com")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("status = %d, want %d", w.Code, http.StatusOK)
	}
	if capturedClaims.Alias != "alice" {
		t.Errorf("alias = %q, want %q", capturedClaims.Alias, "alice")
	}
	if capturedClaims.Email != "alice@example.com" {
		t.Errorf("email = %q, want %q", capturedClaims.Email, "alice@example.com")
	}
	if capturedClaims.DisplayName != "alice@example.com" {
		t.Errorf("displayName = %q, want %q", capturedClaims.DisplayName, "alice@example.com")
	}
	if capturedClaims.LoginHint != "alice@example.com" {
		t.Errorf("loginHint = %q, want %q", capturedClaims.LoginHint, "alice@example.com")
	}
}

func TestMiddleware_LoginHintPrefersTenantUsernameOverEmail(t *testing.T) {
	var capturedClaims Claims
	handler := Middleware(nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		capturedClaims, _ = ClaimsFromContext(r.Context())
		w.WriteHeader(http.StatusOK)
	}))

	req := httptest.NewRequest(http.MethodGet, "/api/test", nil)
	req.Header.Set("X-Auth-Request-Preferred-Username", "tenant-user@example.onmicrosoft.com")
	req.Header.Set("X-Auth-Request-Email", "alternate@example.com")
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, req)

	if response.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d", response.Code, http.StatusOK)
	}
	if capturedClaims.LoginHint != "tenant-user@example.onmicrosoft.com" {
		t.Errorf("loginHint = %q, want tenant preferred username", capturedClaims.LoginHint)
	}
}

func TestMiddleware_InvalidAlias(t *testing.T) {
	handler := Middleware(nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodGet, "/api/test", nil)
	req.Header.Set("X-Auth-Request-Preferred-Username", "123invalid@example.com") // starts with number
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, req)

	if w.Code != http.StatusForbidden {
		t.Errorf("status = %d, want %d", w.Code, http.StatusForbidden)
	}
}
