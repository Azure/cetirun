// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package instanceauth

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
)

type memoryStore struct {
	mu      sync.Mutex
	records map[string][]byte
	down    bool
	puts    int
	limits  map[string]int64
}

func (s *memoryStore) Put(_ context.Context, k string, v []byte, _ time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.down {
		return errors.New("unavailable")
	}
	s.puts++
	s.records[k] = append([]byte(nil), v...)
	return nil
}
func (s *memoryStore) PutIfAbsent(_ context.Context, k string, v []byte, _ time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.down {
		return errors.New("unavailable")
	}
	if _, exists := s.records[k]; !exists {
		s.records[k] = append([]byte(nil), v...)
	}
	return nil
}
func (s *memoryStore) Claim(_ context.Context, k string, _ time.Duration) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.down {
		return false, errors.New("unavailable")
	}
	if _, exists := s.records[k]; exists {
		return false, nil
	}
	s.records[k] = []byte("1")
	return true, nil
}
func (s *memoryStore) Allow(_ context.Context, k string, limit int64, _ time.Duration) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.down {
		return false, errors.New("unavailable")
	}
	if s.limits == nil {
		s.limits = map[string]int64{}
	}
	s.limits[k]++
	return s.limits[k] <= limit, nil
}
func (s *memoryStore) Get(_ context.Context, k string) ([]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.down {
		return nil, errors.New("unavailable")
	}
	v, ok := s.records[k]
	if !ok {
		return nil, ErrMissing
	}
	return append([]byte(nil), v...), nil
}
func (s *memoryStore) Take(_ context.Context, k string) ([]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.down {
		return nil, errors.New("unavailable")
	}
	v, ok := s.records[k]
	if !ok {
		return nil, ErrMissing
	}
	delete(s.records, k)
	return append([]byte(nil), v...), nil
}
func (s *memoryStore) Delete(_ context.Context, k string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.down {
		return errors.New("unavailable")
	}
	delete(s.records, k)
	return nil
}

type resolver struct {
	targets  map[string]Target
	denied   bool
	resolves atomic.Int64
}

func (r *resolver) ResolveHost(_ context.Context, host string) (Target, error) {
	r.resolves.Add(1)
	v, ok := r.targets[host]
	if !ok || r.denied {
		return Target{}, ErrDenied
	}
	return v, nil
}

func TestStartDoesNotResolveOrAllocateBeforePortalAuthentication(t *testing.T) {
	s, store, lookup := fixture(t)
	for i := 0; i < 10; i++ {
		r := httptest.NewRequest("GET", "https://"+hostA+AuthPrefix+"start?return=/chat", nil)
		r.Header.Set("Sec-Fetch-Mode", "navigate")
		r.Header.Set("Sec-Fetch-Dest", "document")
		r.Header.Set("Sec-Fetch-Site", "same-site")
		w := httptest.NewRecorder()
		s.Start(w, r)
		if w.Code != http.StatusFound {
			t.Fatalf("start = %d", w.Code)
		}
	}
	if lookup.resolves.Load() != 0 || store.puts != 0 {
		t.Fatalf("anonymous starts touched resolver/store: resolves=%d puts=%d", lookup.resolves.Load(), store.puts)
	}
}

func TestAuthorizeWithoutClaimsDoesNotResolveOrStore(t *testing.T) {
	s, store, lookup := fixture(t)
	req := httptest.NewRequest("GET", s.PortalOrigin+AuthorizePath+"?transaction="+token()+"&nonce="+token()+"&host="+url.QueryEscape(hostA), nil)
	out := httptest.NewRecorder()
	s.Authorize(out, req)
	if out.Code != http.StatusForbidden {
		t.Fatalf("anonymous authorize = %d", out.Code)
	}
	if lookup.resolves.Load() != 0 || store.puts != 0 {
		t.Fatalf("anonymous authorize touched resolver/store: resolves=%d puts=%d", lookup.resolves.Load(), store.puts)
	}
}

func TestAnonymousCheckDoesNotResolveHost(t *testing.T) {
	s, store, lookup := fixture(t)
	w := check(s, hostA, nil, "GET", "", "same-origin", "")
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("anonymous check = %d", w.Code)
	}
	if lookup.resolves.Load() != 0 || store.puts != 0 {
		t.Fatalf("anonymous check touched resolver/store: resolves=%d puts=%d", lookup.resolves.Load(), store.puts)
	}
}

func TestAuthorizeStateCannotBeReplayedOrRebound(t *testing.T) {
	s, _, _ := fixture(t)
	r := httptest.NewRequest("GET", "https://"+hostA+AuthPrefix+"start", nil)
	r.Header.Set("Sec-Fetch-Mode", "navigate")
	r.Header.Set("Sec-Fetch-Dest", "document")
	r.Header.Set("Sec-Fetch-Site", "same-site")
	w := httptest.NewRecorder()
	s.Start(w, r)
	authorizeURL := w.Header().Get("Location")
	for i, location := range []string{authorizeURL, strings.Replace(authorizeURL, "host="+url.QueryEscape(hostA), "host="+url.QueryEscape(hostB), 1)} {
		req := httptest.NewRequest("GET", location, nil).WithContext(auth.NewContext(context.Background(), owner))
		req.AddCookie(&http.Cookie{Name: "__Host-cetirun_oauth2", Value: "synthetic-platform-session"})
		out := httptest.NewRecorder()
		s.Authorize(out, req)
		if i == 0 && out.Code != http.StatusFound {
			t.Fatalf("first authorize = %d", out.Code)
		}
		if i == 1 && out.Code != http.StatusForbidden {
			t.Fatalf("rebound authorize = %d", out.Code)
		}
	}
}

func TestAuthorizeConcurrentSameStateOnlyOneGrant(t *testing.T) {
	s, store, lookup := fixture(t)
	r := httptest.NewRequest("GET", "https://"+hostA+AuthPrefix+"start", nil)
	r.Header.Set("Sec-Fetch-Mode", "navigate")
	r.Header.Set("Sec-Fetch-Dest", "document")
	r.Header.Set("Sec-Fetch-Site", "same-site")
	w := httptest.NewRecorder()
	s.Start(w, r)
	location := w.Header().Get("Location")
	results := make(chan int, 16)
	var wg sync.WaitGroup
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			req := httptest.NewRequest("GET", location, nil).WithContext(auth.NewContext(context.Background(), owner))
			req.AddCookie(&http.Cookie{Name: "__Host-cetirun_oauth2", Value: "synthetic-platform-session"})
			out := httptest.NewRecorder()
			s.Authorize(out, req)
			results <- out.Code
		}()
	}
	wg.Wait()
	close(results)
	success := 0
	for code := range results {
		if code == http.StatusFound {
			success++
		} else if code != http.StatusForbidden {
			t.Fatalf("unexpected concurrent authorize status %d", code)
		}
	}
	if success != 1 {
		t.Fatalf("same state produced %d grants", success)
	}
	store.mu.Lock()
	codeRecords := 0
	for key := range store.records {
		if strings.HasPrefix(key, "code:") {
			codeRecords++
		}
	}
	store.mu.Unlock()
	if codeRecords != 1 || lookup.resolves.Load() == 0 {
		t.Fatalf("records/resolution = %d/%d", codeRecords, lookup.resolves.Load())
	}
}

func TestAuthorizeRateLimitDoesNotClaimRejectedState(t *testing.T) {
	s, store, _ := fixture(t)
	for i := 0; i < 61; i++ {
		r := httptest.NewRequest("GET", "https://"+hostA+AuthPrefix+"start", nil)
		r.Header.Set("Sec-Fetch-Mode", "navigate")
		r.Header.Set("Sec-Fetch-Dest", "document")
		r.Header.Set("Sec-Fetch-Site", "same-site")
		start := httptest.NewRecorder()
		s.Start(start, r)
		req := httptest.NewRequest("GET", start.Header().Get("Location"), nil).WithContext(auth.NewContext(context.Background(), owner))
		req.AddCookie(&http.Cookie{Name: "__Host-cetirun_oauth2", Value: "synthetic-platform-session"})
		out := httptest.NewRecorder()
		s.Authorize(out, req)
		want := http.StatusFound
		if i == 60 {
			want = http.StatusForbidden
		}
		if out.Code != want {
			t.Fatalf("authorize %d = %d, want %d", i+1, out.Code, want)
		}
	}
	store.mu.Lock()
	defer store.mu.Unlock()
	claims, transactions := 0, 0
	for key := range store.records {
		if strings.HasPrefix(key, "code:") {
			claims++
		}
		if strings.HasPrefix(key, "transaction:") {
			transactions++
		}
	}
	if claims != 60 || transactions != 60 {
		t.Fatalf("rate limit records = code:%d transaction:%d", claims, transactions)
	}
}
func (r *resolver) Authorize(_ context.Context, target Target, claims auth.Claims) error {
	current, ok := r.targets[target.Host]
	if !ok || current != target || r.denied || claims.ObjectID != "owner" || claims.TenantID != "tenant" {
		return ErrDenied
	}
	return nil
}

const hostA = "a-00000000-0000-4000-8000-000000000001.apps.example.com"
const hostB = "b-00000000-0000-4000-8000-000000000002.apps.example.com"

var owner = auth.Claims{Subject: "owner-subject", TenantID: "tenant", ObjectID: "owner"}

func fixture(t *testing.T) (*Service, *memoryStore, *resolver) {
	t.Helper()
	store := &memoryStore{records: map[string][]byte{}}
	lookup := &resolver{targets: map[string]Target{
		hostA: {Name: "a", UID: "00000000-0000-4000-8000-000000000001", Host: hostA},
		hostB: {Name: "b", UID: "00000000-0000-4000-8000-000000000002", Host: hostB},
	}}
	s, err := New("https://portal.example.com", "apps.example.com", store, lookup)
	if err != nil {
		t.Fatal(err)
	}
	return s, store, lookup
}
func findCookie(t *testing.T, w *httptest.ResponseRecorder, name string) *http.Cookie {
	t.Helper()
	for _, c := range w.Result().Cookies() {
		if c.Name == name {
			if !c.Secure || !c.HttpOnly || c.Path != "/" || c.Domain != "" {
				t.Fatalf("unsafe cookie %s", name)
			}
			return c
		}
	}
	t.Fatalf("missing cookie %s", name)
	return nil
}

type handoff struct {
	callback string
	state    *http.Cookie
	family   *http.Cookie
}

func begin(t *testing.T, s *Service, host string, parent *http.Cookie) handoff {
	t.Helper()
	r := httptest.NewRequest("GET", "https://"+host+AuthPrefix+"start", nil)
	r.Header.Set("Sec-Fetch-Mode", "navigate")
	r.Header.Set("Sec-Fetch-Dest", "document")
	r.Header.Set("Sec-Fetch-Site", "same-site")
	w := httptest.NewRecorder()
	s.Start(w, r)
	if w.Code != 302 {
		t.Fatalf("start = %d", w.Code)
	}
	authorizeURL := w.Header().Get("Location")
	u, _ := url.Parse(authorizeURL)
	state := findCookie(t, w, handshakeCookie+u.Query().Get("transaction"))
	r = httptest.NewRequest("GET", authorizeURL, nil).WithContext(auth.NewContext(context.Background(), owner))
	r.AddCookie(&http.Cookie{Name: "__Host-cetirun_oauth2", Value: "synthetic-platform-session"})
	if parent != nil {
		r.AddCookie(parent)
	}
	w = httptest.NewRecorder()
	s.Authorize(w, r)
	if w.Code != 302 {
		t.Fatalf("authorize = %d", w.Code)
	}
	if parent == nil {
		parent = findCookie(t, w, FamilyCookie)
	}
	return handoff{w.Header().Get("Location"), state, parent}
}
func finish(t *testing.T, s *Service, h handoff) *http.Cookie {
	t.Helper()
	r := httptest.NewRequest("GET", h.callback, nil)
	r.AddCookie(h.state)
	w := httptest.NewRecorder()
	s.Callback(w, r)
	if w.Code != 303 || w.Header().Get("Location") != "/" {
		t.Fatalf("callback = %d, %s", w.Code, w.Body.String())
	}
	if w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("Referrer-Policy") != "no-referrer" {
		t.Fatal("handoff could be retained")
	}
	return findCookie(t, w, SessionCookie)
}
func check(s *Service, host string, c *http.Cookie, method, origin, site, upgrade string) *httptest.ResponseRecorder {
	r := httptest.NewRequest("GET", "http://internal.example.com/internal/instance-auth/", nil)
	r.Header.Set("X-CetiRun-Request-Host", host)
	r.Header.Set("X-CetiRun-Request-Path", "/api/data")
	r.Header.Set("X-CetiRun-Request-Method", method)
	r.Header.Set("Origin", origin)
	r.Header.Set("Sec-Fetch-Site", site)
	r.Header.Set("Upgrade", upgrade)
	if c != nil {
		r.AddCookie(c)
	}
	w := httptest.NewRecorder()
	s.Check(w, r)
	return w
}

func TestInstanceAuthHandoffAndSiblingIsolation(t *testing.T) {
	s, _, _ := fixture(t)
	a := begin(t, s, hostA, nil)
	ca := finish(t, s, a)
	b := begin(t, s, hostB, a.family)
	cb := finish(t, s, b)
	if w := check(s, hostA, ca, "GET", "", "same-origin", ""); w.Code != 200 {
		t.Fatalf("own session = %d", w.Code)
	}
	for _, tc := range []struct {
		name, host, method, origin, site, upgrade string
		c                                         *http.Cookie
	}{
		{"ticket reuse", hostB, "GET", "", "same-origin", "", ca},
		{"sibling GET", hostB, "GET", "https://" + hostA, "same-site", "", cb},
		{"sibling resource without Origin", hostB, "GET", "", "same-site", "", cb},
		{"resource without browser metadata", hostB, "GET", "", "", "", cb},
		{"HEAD without browser metadata", hostB, "HEAD", "", "", "", cb},
		{"sibling POST", hostB, "POST", "https://" + hostA, "same-site", "", cb},
		{"missing write Origin", hostB, "POST", "", "same-origin", "", cb},
		{"null Origin", hostB, "POST", "null", "cross-site", "", cb},
		{"sibling WS", hostB, "GET", "https://" + hostA, "same-site", "websocket", cb},
		{"WS without Origin", hostB, "GET", "", "same-origin", "websocket", cb},
		{"unknown host", "unknown.apps.example.com", "GET", "", "same-origin", "", ca},
		{"Portal target", "portal.example.com", "GET", "", "same-origin", "", ca},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if w := check(s, tc.host, tc.c, tc.method, tc.origin, tc.site, tc.upgrade); w.Code != 403 {
				t.Fatalf("allowed with %d", w.Code)
			}
		})
	}
	if w := check(s, hostB, cb, "POST", "https://"+hostB, "same-origin", ""); w.Code != 200 {
		t.Fatalf("own POST = %d", w.Code)
	}
	if w := check(s, hostB, cb, "GET", "https://"+hostB, "same-origin", "websocket"); w.Code != 200 {
		t.Fatalf("own WS = %d", w.Code)
	}
}

func TestInstanceAuthCallbackProofAndAtomicReplay(t *testing.T) {
	s, _, _ := fixture(t)
	h := begin(t, s, hostA, nil)
	for _, cookieValue := range []string{"", token()} {
		r := httptest.NewRequest("GET", h.callback, nil)
		if cookieValue != "" {
			r.AddCookie(&http.Cookie{Name: h.state.Name, Value: cookieValue})
		}
		w := httptest.NewRecorder()
		s.Callback(w, r)
		if w.Code != 403 {
			t.Fatalf("wrong browser accepted: %d", w.Code)
		}
	}
	other := httptest.NewRequest("GET", strings.Replace(h.callback, hostA, hostB, 1), nil)
	other.AddCookie(h.state)
	w := httptest.NewRecorder()
	s.Callback(w, other)
	if w.Code != 403 {
		t.Fatalf("wrong host accepted: %d", w.Code)
	}
	var wg sync.WaitGroup
	results := make(chan int, 8)
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			r := httptest.NewRequest("GET", h.callback, nil)
			r.AddCookie(h.state)
			w := httptest.NewRecorder()
			s.Callback(w, r)
			results <- w.Code
		}()
	}
	wg.Wait()
	close(results)
	success := 0
	for code := range results {
		if code == 303 {
			success++
		} else if code != 403 {
			t.Errorf("unexpected callback %d", code)
		}
	}
	if success != 1 {
		t.Fatalf("one code established %d sessions", success)
	}
}

func TestInstanceAuthLogoutRevokesEveryInstanceInFamily(t *testing.T) {
	s, _, _ := fixture(t)
	a := begin(t, s, hostA, nil)
	ca := finish(t, s, a)
	cb := finish(t, s, begin(t, s, hostB, a.family))
	r := httptest.NewRequest("POST", s.PortalOrigin+LogoutPath, nil)
	r.AddCookie(a.family)
	r.Header.Set("Origin", "https://"+hostA)
	w := httptest.NewRecorder()
	s.Logout(w, r)
	if w.Code != 403 {
		t.Fatal("logout CSRF accepted")
	}
	r.Header.Set("Origin", s.PortalOrigin)
	w = httptest.NewRecorder()
	s.Logout(w, r)
	if w.Code != 204 {
		t.Fatalf("logout=%d", w.Code)
	}
	for host, c := range map[string]*http.Cookie{hostA: ca, hostB: cb} {
		if w := check(s, host, c, "GET", "", "same-origin", ""); w.Code != 401 {
			t.Fatalf("logout did not revoke %s", host)
		}
	}
}

func TestInstanceAuthOwnershipUIDAndStoreFailures(t *testing.T) {
	s, store, lookup := fixture(t)
	c := finish(t, s, begin(t, s, hostA, nil))
	lookup.denied = true
	if w := check(s, hostA, c, "GET", "", "same-origin", ""); w.Code != 403 {
		t.Fatal("owner/state change accepted")
	}
	lookup.denied = false
	target := lookup.targets[hostA]
	target.UID = "replacement"
	lookup.targets[hostA] = target
	if w := check(s, hostA, c, "GET", "", "same-origin", ""); w.Code != 403 {
		t.Fatal("replacement UID accepted")
	}
	store.down = true
	if w := check(s, hostA, c, "GET", "", "same-origin", ""); w.Code != 503 {
		t.Fatal("store outage must fail closed")
	}
}

func TestInstanceAuthExpiryAndAPIUnauthenticated(t *testing.T) {
	s, _, _ := fixture(t)
	now := time.Now()
	s.now = func() time.Time { return now }
	h := begin(t, s, hostA, nil)
	c := finish(t, s, h)
	now = now.Add(31 * time.Minute)
	if w := check(s, hostA, c, "GET", "", "same-origin", ""); w.Code != 401 {
		t.Fatalf("expired API=%d", w.Code)
	}
	h = begin(t, s, hostA, h.family)
	now = now.Add(61 * time.Second)
	r := httptest.NewRequest("GET", h.callback, nil)
	r.AddCookie(h.state)
	w := httptest.NewRecorder()
	s.Callback(w, r)
	if w.Code != 403 {
		t.Fatalf("expired handoff=%d", w.Code)
	}
}

func TestInstanceAuthSeparateReplicaAndOpenRedirects(t *testing.T) {
	s, store, lookup := fixture(t)
	h := begin(t, s, hostA, nil)
	other, err := New(s.PortalOrigin, s.Suffix, store, lookup)
	if err != nil {
		t.Fatal(err)
	}
	c := finish(t, other, h)
	if w := check(s, hostA, c, "GET", "", "same-origin", ""); w.Code != 200 {
		t.Fatal("replicas cannot share session")
	}
	for _, input := range []string{"https://evil.example/", "//evil.example/", "/%2f/evil.example/", "/\\evil.example/", "/_cetirun/auth/callback?code=x", "/" + strings.Repeat("a", 4096)} {
		if got := safeReturn(input); got != "/" {
			t.Errorf("unsafe return %q -> %q", input, got)
		}
	}
	for _, portal := range []string{"https://apps.example.com", "https://portal.apps.example.com", "http://portal.example.com", "https://portal.example.com/path"} {
		if _, err := New(portal, s.Suffix, store, lookup); err == nil {
			t.Errorf("invalid Portal %s", portal)
		}
	}
}

func TestInstanceAuthFirstLaunchesWithoutFamilyCookieShareRevocation(t *testing.T) {
	s, store, lookup := fixture(t)
	replica, _ := New(s.PortalOrigin, s.Suffix, store, lookup)
	// Neither navigation has received the other's Set-Cookie response yet.
	a := begin(t, s, hostA, nil)
	b := begin(t, replica, hostB, nil)
	if a.family.Value != b.family.Value {
		t.Fatal("parallel first launches formed different families")
	}
	ca, cb := finish(t, s, a), finish(t, replica, b)
	r := httptest.NewRequest("POST", s.PortalOrigin+LogoutPath, nil)
	r.Header.Set("Origin", s.PortalOrigin)
	r.AddCookie(b.family)
	w := httptest.NewRecorder()
	s.Logout(w, r)
	if w.Code != 204 {
		t.Fatalf("logout: %d", w.Code)
	}
	for host, c := range map[string]*http.Cookie{hostA: ca, hostB: cb} {
		if check(replica, host, c, "GET", "", "same-origin", "").Code != 401 {
			t.Fatal("sibling family survived logout")
		}
	}
	// A stale parent ticket cannot resurrect the family after a delayed response.
	r = httptest.NewRequest("GET", s.PortalOrigin+AuthorizePath, nil)
	r.AddCookie(&http.Cookie{Name: "__Host-cetirun_oauth2", Value: "synthetic-platform-session"})
	if _, _, err := s.family(httptest.NewRecorder(), r, owner); !errors.Is(err, ErrDenied) {
		t.Fatal("revoked family was resurrected")
	}
}

func TestInstanceAuthPortalAccountSwitchAndTokenExpiry(t *testing.T) {
	s, _, _ := fixture(t)
	h := begin(t, s, hostA, nil)
	c := finish(t, s, h)
	nextCalled := false
	observe := s.ObservePortal(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { nextCalled = true }))
	r := httptest.NewRequest("GET", s.PortalOrigin+"/api/v1/me", nil)
	r.AddCookie(h.family)
	r = r.WithContext(auth.NewContext(r.Context(), auth.Claims{TenantID: "tenant", ObjectID: "another-owner"}))
	observe.ServeHTTP(httptest.NewRecorder(), r)
	if !nextCalled || check(s, hostA, c, "GET", "", "same-origin", "").Code != 401 {
		t.Fatal("account switch retained previous owner's instances")
	}
	// Expiry is capped by the identity proof used for issuance.
	s, _, _ = fixture(t)
	h = begin(t, s, hostA, nil)
	u, _ := url.Parse(h.callback)
	code := u.Query().Get("code")
	var g grant
	if err := s.read(context.Background(), key("code", code), &g, false); err != nil {
		t.Fatal(err)
	}
	g.Claims.ExpiresUnix = s.now().Add(20 * time.Second).Unix()
	if err := s.put(context.Background(), key("code", code), g, g.Expires); err != nil {
		t.Fatal(err)
	}
	c = finish(t, s, h)
	if c.MaxAge > 20 {
		t.Fatalf("instance session outlives identity proof: %ds", c.MaxAge)
	}
}

func TestLogoutRevokesHandoffBeforeFamilyCookieArrives(t *testing.T) {
	s, _, _ := fixture(t)
	h := begin(t, s, hostA, nil)
	// The authorization response, including FamilyCookie, has not yet reached
	// the browser when a concurrent Portal tab signs out.
	r := httptest.NewRequest("POST", s.PortalOrigin+LogoutPath, nil)
	r.Header.Set("Origin", s.PortalOrigin)
	r.AddCookie(&http.Cookie{Name: "__Host-cetirun_oauth2", Value: "synthetic-platform-session"})
	// A stale FamilyCookie can equal the derived parent family handle. It must
	// not suppress the unconditional parent revocation below.
	parent := parentFamilyToken(r)
	r.AddCookie(&http.Cookie{Name: FamilyCookie, Value: parent})
	w := httptest.NewRecorder()
	s.Logout(w, r)
	if w.Code != http.StatusNoContent {
		t.Fatalf("logout = %d", w.Code)
	}
	r = httptest.NewRequest("GET", h.callback, nil)
	r.AddCookie(h.state)
	w = httptest.NewRecorder()
	s.Callback(w, r)
	if w.Code != http.StatusForbidden {
		t.Fatalf("pending handoff survived logout: %d", w.Code)
	}
	for _, c := range w.Result().Cookies() {
		if c.Name == SessionCookie && c.Value != "" {
			t.Fatal("logout issued a session")
		}
	}
}

func TestUnknownFamilyCookieDoesNotCreateRevocationTombstone(t *testing.T) {
	s, store, _ := fixture(t)
	unknown := token()
	r := httptest.NewRequest("GET", "https://"+s.PortalOrigin[len("https://"):]+AuthorizePath+"?transaction="+token(), nil)
	r.AddCookie(&http.Cookie{Name: FamilyCookie, Value: unknown})
	// Calling family directly models a verified Portal authorize request. The
	// unknown browser value must be discarded without filling Redis with a
	// long-lived tombstone.
	if _, _, err := s.family(httptest.NewRecorder(), r, owner); !errors.Is(err, ErrDenied) {
		t.Fatalf("family without parent ticket = %v", err)
	}
	if _, ok := store.records["revoked:"+key("family", unknown)]; ok {
		t.Fatal("unknown family cookie created a revocation tombstone")
	}
}

func TestHandoffBootstrapsNativeLoginForDeepLinks(t *testing.T) {
	for _, path := range []string{"/chat/saved?view=full", "/term/", "/desktop/"} {
		t.Run(path, func(t *testing.T) {
			s, _, lookup := fixture(t)
			called := false
			s.Bootstrap = func(ctx context.Context, target Target, ticket string) ([]*http.Cookie, error) {
				called = true
				if target != lookup.targets[hostA] || !validToken(ticket) {
					t.Fatal("bootstrap did not receive the verified target and session")
				}
				return []*http.Cookie{{Name: "native", Value: "synthetic-native-session", HttpOnly: true}}, nil
			}
			h := begin(t, s, hostA, nil)
			u, _ := url.Parse(h.callback)
			var g grant
			if err := s.read(context.Background(), key("code", u.Query().Get("code")), &g, false); err != nil {
				t.Fatal(err)
			}
			g.Transaction.Return = path
			if err := s.put(context.Background(), key("code", u.Query().Get("code")), g, g.Expires); err != nil {
				t.Fatal(err)
			}
			r := httptest.NewRequest("GET", h.callback, nil)
			r.AddCookie(h.state)
			w := httptest.NewRecorder()
			s.Callback(w, r)
			if w.Code != http.StatusSeeOther || w.Header().Get("Location") != path || !called {
				t.Fatalf("deep link bootstrap = %d, %q, called=%v", w.Code, w.Header().Get("Location"), called)
			}
			findCookie(t, w, "native")
		})
	}
}
