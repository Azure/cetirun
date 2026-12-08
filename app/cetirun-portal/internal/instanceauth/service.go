// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// Package instanceauth establishes browser sessions for one immutable Agent origin.
// Only the Portal authenticates with OIDC. A one-use, browser-bound handoff creates
// a host-only instance session; neither parent-domain cookies nor OIDC credentials
// are sent to workloads.
package instanceauth

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
	"github.com/Azure/CetiRun/app/internal/browserorigin"
)

const (
	SessionCookie   = "__Host-cetirun_instance"
	FamilyCookie    = "__Host-cetirun_family"
	handshakeCookie = "__Host-cetirun_handshake_"
	AuthPrefix      = "/_cetirun/auth/"
	AuthorizePath   = "/api/v1/instance-auth/authorize"
	LogoutPath      = "/api/v1/instance-auth/logout"
	sessionTTL      = 30 * time.Minute
	familyTTL       = 8 * time.Hour
	handshakeTTL    = 5 * time.Minute
	codeTTL         = time.Minute
)

var ErrDenied = errors.New("instance access denied")

type Target struct{ Name, UID, Host string }

// Resolver must re-read current ownership and availability in Authorize. Host is
// computed from trusted configuration and the object's UID, never status URLs.
type Resolver interface {
	ResolveHost(context.Context, string) (Target, error)
	Authorize(context.Context, Target, auth.Claims) error
}

type Service struct {
	PortalOrigin string
	Suffix       string
	Store        Store
	Resolver     Resolver
	// Bootstrap optionally signs in the native application through the verified
	// gateway. It returns application cookies only, never platform credentials.
	Bootstrap func(context.Context, Target, string) ([]*http.Cookie, error)
	SignOut   func(context.Context, []*http.Cookie) error
	now       func() time.Time
}

type transaction struct {
	Target    Target
	Return    string
	NonceHash string
	State     string
	Expires   time.Time
}
type family struct {
	Claims  auth.Claims
	Expires time.Time
}
type grant struct {
	Transaction transaction
	Family      string
	Claims      auth.Claims
	Expires     time.Time
}
type session struct {
	Target  Target
	Family  string
	Claims  auth.Claims
	Expires time.Time
}

func New(portalOrigin, suffix string, store Store, resolver Resolver) (*Service, error) {
	u, err := url.Parse(portalOrigin)
	if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil || u.Path != "" || u.RawQuery != "" || u.Fragment != "" || u.Port() != "" ||
		browserorigin.ValidateSuffix(suffix) != nil || u.Host == suffix || strings.HasSuffix(u.Host, "."+suffix) || store == nil || resolver == nil {
		return nil, errors.New("instance authentication requires separate HTTPS Portal and instance domains and a shared store")
	}
	return &Service{PortalOrigin: portalOrigin, Suffix: suffix, Store: store, Resolver: resolver, now: time.Now}, nil
}

func token() string {
	// crypto/rand.Text provides at least 128 bits; use 256 bits for handoff and session tickets.
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		panic("system random source unavailable")
	}
	return base64.RawURLEncoding.EncodeToString(b)
}
func digest(value string) string    { d := sha256.Sum256([]byte(value)); return hex.EncodeToString(d[:]) }
func key(kind, value string) string { return kind + ":" + digest(value) }
func validToken(value string) bool {
	decoded, err := base64.RawURLEncoding.DecodeString(value)
	return err == nil && len(decoded) == 32 && base64.RawURLEncoding.EncodeToString(decoded) == value
}
func (s *Service) put(ctx context.Context, key string, value any, expiry time.Time) error {
	b, err := json.Marshal(value)
	if err != nil {
		return err
	}
	ttl := expiry.Sub(s.now())
	if ttl <= 0 {
		return ErrMissing
	}
	return s.Store.Put(ctx, key, b, ttl)
}
func (s *Service) read(ctx context.Context, key string, value any, take bool) error {
	var b []byte
	var err error
	if take {
		b, err = s.Store.Take(ctx, key)
	} else {
		b, err = s.Store.Get(ctx, key)
	}
	if err != nil {
		return err
	}
	if len(b) > 16384 || json.Unmarshal(b, value) != nil {
		return ErrDenied
	}
	return nil
}
func headers(w http.ResponseWriter) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.Header().Set("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
}
func fail(w http.ResponseWriter, err error) {
	status := http.StatusServiceUnavailable
	if errors.Is(err, ErrDenied) || errors.Is(err, ErrMissing) {
		status = http.StatusForbidden
	}
	http.Error(w, http.StatusText(status), status)
}
func setCookie(w http.ResponseWriter, name, value string, expiry time.Time, now time.Time) {
	http.SetCookie(w, &http.Cookie{Name: name, Value: value, Path: "/", Secure: true, HttpOnly: true,
		SameSite: http.SameSiteLaxMode, Expires: expiry, MaxAge: int(expiry.Sub(now).Seconds())})
}
func clearCookie(w http.ResponseWriter, name string) {
	http.SetCookie(w, &http.Cookie{Name: name, Path: "/", Secure: true, HttpOnly: true, SameSite: http.SameSiteLaxMode, MaxAge: -1})
}
func cookie(r *http.Request, name string) string {
	// Duplicate session cookies indicate ambiguity; never accept the first one.
	var value string
	count := 0
	for _, c := range r.Cookies() {
		if c.Name == name {
			value = c.Value
			count++
		}
	}
	if count != 1 || !validToken(value) {
		return ""
	}
	return value
}
func (s *Service) instanceHost(host string) bool {
	return host == strings.ToLower(host) && !strings.ContainsAny(host, ":/@\\") && strings.HasSuffix(host, "."+s.Suffix) &&
		!strings.Contains(strings.TrimSuffix(host, "."+s.Suffix), ".")
}
func safeReturn(value string) string {
	if value == "" {
		return "/"
	}
	if len(value) > 4096 {
		return "/"
	}
	u, err := url.ParseRequestURI(value)
	if err != nil || u.IsAbs() || u.Host != "" || u.Fragment != "" || !strings.HasPrefix(u.Path, "/") || strings.HasPrefix(u.Path, "//") ||
		strings.ContainsAny(u.Path, "\\\r\n") || strings.HasPrefix(u.Path, "/_cetirun/") {
		return "/"
	}
	return u.RequestURI()
}

// BrowserRequestAllowed separates navigation from resource/API/WS requests. Same
// site is not same origin: sibling apps must not use a destination's session.
func BrowserRequestAllowed(method, host string, h http.Header) bool {
	origin := h.Get("Origin")
	if origin != "" && origin != "https://"+host {
		return false
	}
	if strings.EqualFold(h.Get("Upgrade"), "websocket") {
		return origin == "https://"+host
	}
	if method != "GET" && method != "HEAD" {
		return origin == "https://"+host
	}
	if h.Get("Sec-Fetch-Mode") == "navigate" && h.Get("Sec-Fetch-Dest") == "document" {
		return true
	}
	site := h.Get("Sec-Fetch-Site")
	// An absent Origin alone cannot establish where a resource request came
	// from. Require Fetch Metadata or an explicit matching Origin.
	return site == "same-origin" || origin == "https://"+host && site == ""
}

func (s *Service) Start(w http.ResponseWriter, r *http.Request) {
	headers(w)
	if r.Method != "GET" || !s.instanceHost(r.Host) || !BrowserRequestAllowed(r.Method, r.Host, r.Header) {
		fail(w, ErrDenied)
		return
	}
	state, nonce := token(), token()
	expires := s.now().Add(handshakeTTL)
	setCookie(w, handshakeCookie+state, nonce, expires, s.now())
	// Do not resolve the instance or allocate Redis state before Portal OAuth
	// authentication. The host, return path and nonce are public handoff
	// parameters; Authorize binds them to the verified identity and creates a
	// one-use transaction only after that check.
	location := s.PortalOrigin + AuthorizePath + "?transaction=" + url.QueryEscape(state) +
		"&host=" + url.QueryEscape(r.Host) + "&return=" + url.QueryEscape(safeReturn(r.URL.Query().Get("return"))) +
		"&nonce=" + url.QueryEscape(nonce)
	http.Redirect(w, r, location, http.StatusFound)
}

func sameIdentity(a, b auth.Claims) bool {
	if a.TenantID != "" || a.ObjectID != "" || b.TenantID != "" || b.ObjectID != "" {
		return a.TenantID != "" && a.ObjectID != "" && a.TenantID == b.TenantID && a.ObjectID == b.ObjectID
	}
	return a.Subject != "" && a.Subject == b.Subject && a.Email == b.Email && a.Alias == b.Alias
}
func (s *Service) family(w http.ResponseWriter, r *http.Request, claims auth.Claims) (string, family, error) {
	value := cookie(r, FamilyCookie)
	var f family
	if value != "" {
		err := s.read(r.Context(), key("family", value), &f, false)
		if err != nil && !errors.Is(err, ErrMissing) {
			return "", f, err
		}
		if err == nil && f.Expires.After(s.now()) && sameIdentity(f.Claims, claims) {
			if err := s.notRevoked(r.Context(), key("family", value)); err != nil {
				return "", f, err
			}
			return key("family", value), f, nil
		}
		// Only revoke a family that was actually present.  A stale or forged
		// browser cookie must not create an eight-hour tombstone in Redis.
		if err == nil {
			if err := s.revoke(r.Context(), key("family", value)); err != nil {
				return "", f, err
			}
		}
	}
	// Concurrent first launches must join the same family. Derive a one-way
	// handle from the verified browser login ticket, without interpreting the
	// OAuth2 Proxy format or storing the ticket. SetNX preserves the original
	// absolute lifetime when several Portal replicas authorize simultaneously.
	value = parentFamilyToken(r)
	if value == "" {
		return "", f, ErrDenied
	}
	if err := s.notRevoked(r.Context(), key("family", value)); err != nil {
		return "", f, err
	}
	f = family{Claims: claims, Expires: s.now().Add(familyTTL)}
	data, _ := json.Marshal(f)
	if err := s.Store.PutIfAbsent(r.Context(), key("family", value), data, familyTTL); err != nil {
		return "", f, err
	}
	if err := s.read(r.Context(), key("family", value), &f, false); err != nil {
		return "", f, err
	}
	if !f.Expires.After(s.now()) || !sameIdentity(f.Claims, claims) {
		return "", f, ErrDenied
	}
	setCookie(w, FamilyCookie, value, f.Expires, s.now())
	return key("family", value), f, nil
}

func parentFamilyToken(r *http.Request) string {
	const name = "__Host-cetirun_oauth2"
	parts := map[string]string{}
	for _, c := range r.Cookies() {
		selected := c.Name == name
		if strings.HasPrefix(c.Name, name+"_") {
			_, err := strconv.ParseUint(strings.TrimPrefix(c.Name, name+"_"), 10, 32)
			selected = err == nil
		}
		if selected {
			if _, duplicate := parts[c.Name]; duplicate || c.Value == "" {
				return ""
			}
			parts[c.Name] = c.Value
		}
	}
	if len(parts) == 0 {
		return ""
	}
	names := make([]string, 0, len(parts))
	for name := range parts {
		names = append(names, name)
	}
	sort.Strings(names)
	var value strings.Builder
	value.WriteString("cetirun-instance-family\x00")
	for _, name := range names {
		value.WriteString(name)
		value.WriteByte(0)
		value.WriteString(parts[name])
		value.WriteByte(0)
	}
	hash := sha256.Sum256([]byte(value.String()))
	return base64.RawURLEncoding.EncodeToString(hash[:])
}

func (s *Service) notRevoked(ctx context.Context, familyKey string) error {
	_, err := s.Store.Get(ctx, "revoked:"+familyKey)
	if errors.Is(err, ErrMissing) {
		return nil
	}
	if err == nil {
		return ErrDenied
	}
	return err
}

func (s *Service) revoke(ctx context.Context, familyKey string) error {
	// Retain a tombstone: a concurrent authorization must not resurrect a family
	// with SetNX after sign-out removed its record.
	if err := s.Store.Put(ctx, "revoked:"+familyKey, []byte("1"), familyTTL+handshakeTTL); err != nil {
		return err
	}
	return s.Store.Delete(ctx, familyKey)
}

// Authorize is mounted behind the Portal's existing verified identity middleware.
func (s *Service) Authorize(w http.ResponseWriter, r *http.Request) {
	headers(w)
	claims, ok := auth.ClaimsFromContext(r.Context())
	// Retain only authorization identity, never login hints or administrative UI claims.
	claims = auth.Claims{Subject: claims.Subject, TenantID: claims.TenantID, ObjectID: claims.ObjectID,
		Alias: claims.Alias, Email: claims.Email, ExpiresUnix: claims.ExpiresUnix}
	state, nonce, host := r.URL.Query().Get("transaction"), r.URL.Query().Get("nonce"), r.URL.Query().Get("host")
	returnPath := safeReturn(r.URL.Query().Get("return"))
	if !ok || !sameIdentity(claims, claims) || r.Method != "GET" || "https://"+r.Host != s.PortalOrigin || !validToken(state) || !validToken(nonce) || !s.instanceHost(host) {
		fail(w, ErrDenied)
		return
	}
	target, err := s.Resolver.ResolveHost(r.Context(), host)
	if err != nil || target.Host != host || !s.instanceHost(target.Host) {
		if err == nil {
			err = ErrDenied
		}
		fail(w, err)
		return
	}
	if err := s.Resolver.Authorize(r.Context(), target, claims); err != nil {
		fail(w, err)
		return
	}
	tx := transaction{Target: target, Return: returnPath, NonceHash: digest(nonce), State: state, Expires: s.now().Add(handshakeTTL)}
	familyKey, _, err := s.family(w, r, claims)
	if err != nil {
		fail(w, err)
		return
	}
	allowed, err := s.Store.Allow(r.Context(), "grant:"+familyKey, 60, time.Minute)
	if err != nil {
		fail(w, err)
		return
	}
	if !allowed {
		fail(w, ErrDenied)
		return
	}
	// Reserve the state only after the authenticated family is within its
	// grant budget. This prevents rejected requests from filling Redis with
	// transaction tombstones.
	claimed, err := s.Store.Claim(r.Context(), key("transaction", state), handshakeTTL)
	if err != nil {
		fail(w, err)
		return
	}
	if !claimed {
		fail(w, ErrDenied)
		return
	}
	code := token()
	g := grant{Transaction: tx, Family: familyKey, Claims: claims, Expires: s.now().Add(codeTTL)}
	if err := s.put(r.Context(), key("code", code), g, g.Expires); err != nil {
		fail(w, err)
		return
	}
	http.Redirect(w, r, "https://"+tx.Target.Host+AuthPrefix+"callback?code="+url.QueryEscape(code)+"&state="+url.QueryEscape(state), http.StatusFound)
}

func (s *Service) Callback(w http.ResponseWriter, r *http.Request) {
	headers(w)
	code, state := r.URL.Query().Get("code"), r.URL.Query().Get("state")
	if r.Method != "GET" || !s.instanceHost(r.Host) || !validToken(code) || !validToken(state) {
		fail(w, ErrDenied)
		return
	}
	var g grant
	if err := s.read(r.Context(), key("code", code), &g, false); err != nil {
		fail(w, err)
		return
	}
	nonce := cookie(r, handshakeCookie+state)
	if nonce == "" || !g.Expires.After(s.now()) || !g.Transaction.Expires.After(s.now()) || g.Transaction.State != state ||
		g.Transaction.Target.Host != r.Host || subtle.ConstantTimeCompare([]byte(digest(nonce)), []byte(g.Transaction.NonceHash)) != 1 {
		fail(w, ErrDenied)
		return
	}
	if err := s.read(r.Context(), key("code", code), &g, true); err != nil {
		fail(w, err)
		return
	}
	clearCookie(w, handshakeCookie+state)
	if err := s.Resolver.Authorize(r.Context(), g.Transaction.Target, g.Claims); err != nil {
		fail(w, err)
		return
	}
	var f family
	if err := s.notRevoked(r.Context(), g.Family); err != nil {
		fail(w, err)
		return
	}
	if err := s.read(r.Context(), g.Family, &f, false); err != nil {
		fail(w, err)
		return
	}
	if !f.Expires.After(s.now()) || !sameIdentity(f.Claims, g.Claims) {
		fail(w, ErrDenied)
		return
	}
	expiry := s.now().Add(sessionTTL)
	if g.Claims.ExpiresUnix != 0 && time.Unix(g.Claims.ExpiresUnix, 0).Before(expiry) {
		expiry = time.Unix(g.Claims.ExpiresUnix, 0)
	}
	if f.Expires.Before(expiry) {
		expiry = f.Expires
	}
	value := token()
	entry := session{Target: g.Transaction.Target, Family: g.Family, Claims: g.Claims, Expires: expiry}
	if err := s.put(r.Context(), key("session", value), entry, expiry); err != nil {
		fail(w, err)
		return
	}
	if s.Bootstrap != nil {
		cookies, err := s.Bootstrap(r.Context(), entry.Target, value)
		if err != nil {
			_ = s.Store.Delete(r.Context(), key("session", value))
			fail(w, err)
			return
		}
		for _, c := range cookies {
			if strings.HasPrefix(c.Name, "__Host-cetirun_") || strings.HasPrefix(c.Name, "_cetirun_") {
				continue
			}
			c.Domain, c.Path, c.Secure = "", "/", true
			http.SetCookie(w, c)
		}
	}
	setCookie(w, SessionCookie, value, expiry, s.now())
	http.Redirect(w, r, safeReturn(g.Transaction.Return), http.StatusSeeOther)
}

// Check is exposed only on the gateway-only internal listener. The security
// filter overwrites the request metadata before ext_authz, including Host.
func (s *Service) Check(w http.ResponseWriter, r *http.Request) {
	headers(w)
	host, path, method := r.Header.Get("X-CetiRun-Request-Host"), r.Header.Get("X-CetiRun-Request-Path"), r.Header.Get("X-CetiRun-Request-Method")
	if !s.instanceHost(host) || path == "" || method == "" || !BrowserRequestAllowed(method, host, r.Header) {
		fail(w, ErrDenied)
		return
	}
	value := cookie(r, SessionCookie)
	var entry session
	err := ErrMissing
	if value != "" {
		err = s.read(r.Context(), key("session", value), &entry, false)
	}
	if err != nil && !errors.Is(err, ErrMissing) {
		fail(w, err)
		return
	}
	if err != nil || !entry.Expires.After(s.now()) {
		s.requireSignIn(w, r, host, path, method)
		return
	}
	if entry.Target.Host != host {
		fail(w, ErrDenied)
		return
	}
	var f family
	if err := s.notRevoked(r.Context(), entry.Family); err != nil {
		if errors.Is(err, ErrDenied) {
			s.requireSignIn(w, r, host, path, method)
		} else {
			fail(w, err)
		}
		return
	}
	if err := s.read(r.Context(), entry.Family, &f, false); err != nil {
		if errors.Is(err, ErrMissing) {
			s.requireSignIn(w, r, host, path, method)
		} else {
			fail(w, err)
		}
		return
	}
	if !f.Expires.After(s.now()) || !sameIdentity(f.Claims, entry.Claims) {
		s.requireSignIn(w, r, host, path, method)
		return
	}
	if err := s.Resolver.Authorize(r.Context(), entry.Target, entry.Claims); err != nil {
		fail(w, err)
		return
	}
	w.Header().Set("X-CetiRun-Owner-Tenant-ID", entry.Claims.TenantID)
	w.Header().Set("X-CetiRun-Owner-Object-ID", entry.Claims.ObjectID)
	w.Header().Set("X-CetiRun-Instance-Name", entry.Target.Name)
	w.Header().Set("X-CetiRun-Instance-UID", entry.Target.UID)
	w.WriteHeader(http.StatusOK)
}

func (s *Service) requireSignIn(w http.ResponseWriter, r *http.Request, host, path, method string) {
	if method == "GET" && r.Header.Get("Sec-Fetch-Mode") == "navigate" && r.Header.Get("Sec-Fetch-Dest") == "document" {
		w.Header().Set("Location", "https://"+host+AuthPrefix+"start?return="+url.QueryEscape(safeReturn(path)))
		w.WriteHeader(http.StatusFound)
	} else {
		http.Error(w, "Sign in to this instance", http.StatusUnauthorized)
	}
}

func (s *Service) Logout(w http.ResponseWriter, r *http.Request) {
	headers(w)
	if r.Method != "POST" || "https://"+r.Host != s.PortalOrigin || r.Header.Get("Origin") != s.PortalOrigin {
		fail(w, ErrDenied)
		return
	}
	// An initial handoff can be in flight before its FamilyCookie reaches the
	// browser. Revoke the current login-derived family as well as an established
	// family that survived an OAuth ticket refresh.
	families := map[string]bool{}
	for index, value := range []string{cookie(r, FamilyCookie), parentFamilyToken(r)} {
		if value == "" || families[value] {
			continue
		}
		// A FamilyCookie is client-controlled and may be stale or forged.  Do
		// not create a revocation tombstone unless it names an existing family.
		// The parent OAuth family is intentionally revoked unconditionally so a
		// real platform logout also closes an in-flight handoff.
		if index == 0 {
			var existing family
			if err := s.read(r.Context(), key("family", value), &existing, false); errors.Is(err, ErrMissing) {
				continue
			} else if err != nil {
				fail(w, err)
				return
			}
		}
		families[value] = true
		if err := s.revoke(r.Context(), key("family", value)); err != nil {
			fail(w, err)
			return
		}
	}
	clearCookie(w, FamilyCookie)
	if s.SignOut != nil {
		if err := s.SignOut(r.Context(), r.Cookies()); err != nil {
			fail(w, err)
			return
		}
	}
	for _, c := range r.Cookies() {
		if c.Name == "__Host-cetirun_oauth2" || strings.HasPrefix(c.Name, "__Host-cetirun_oauth2_") {
			clearCookie(w, c.Name)
		}
	}
	clearCookie(w, "__Host-cetirun_oauth2")
	if strings.HasPrefix(r.Header.Get("Content-Type"), "application/x-www-form-urlencoded") {
		http.Redirect(w, r, "/oauth2/sign_in", http.StatusSeeOther)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

// SignOutPage keeps direct sign-out navigation from bypassing family revocation.
// A GET never changes authentication state.
func (s *Service) SignOutPage(w http.ResponseWriter, r *http.Request) {
	headers(w)
	if "https://"+r.Host != s.PortalOrigin {
		fail(w, ErrDenied)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Content-Security-Policy", "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
	w.Write([]byte(`<!doctype html><html lang="en"><meta charset="utf-8"><title>Sign out</title><h1>Sign out of CetiRun</h1><form action="/api/v1/instance-auth/logout" method="post"><button type="submit">Sign out of Portal and instances</button></form></html>`))
}

// ObservePortal revokes the previous browser family's instances after an account
// switch is observed on any authenticated Portal API, not only on a new launch.
func (s *Service) ObservePortal(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if value := cookie(r, FamilyCookie); value != "" {
			claims, ok := auth.ClaimsFromContext(r.Context())
			if !ok {
				fail(w, ErrDenied)
				return
			}
			var f family
			err := s.read(r.Context(), key("family", value), &f, false)
			if err != nil && !errors.Is(err, ErrMissing) {
				fail(w, err)
				return
			}
			if err != nil || !sameIdentity(f.Claims, claims) || !f.Expires.After(s.now()) {
				if err == nil {
					if err := s.revoke(r.Context(), key("family", value)); err != nil {
						fail(w, err)
						return
					}
				}
				clearCookie(w, FamilyCookie)
			}
		}
		next.ServeHTTP(w, r)
	})
}
