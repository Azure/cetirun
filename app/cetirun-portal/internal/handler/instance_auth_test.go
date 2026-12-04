// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/config"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/instanceauth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	"github.com/Azure/CetiRun/app/internal/browserorigin"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func TestInstanceResolverUsesAuthorizationViewAndFailsClosedWhenUnavailable(t *testing.T) {
	instance := sampleInstance()
	instance.UID = "00000000-0000-4000-8000-000000000001"
	instance.Status.Conditions = append(instance.Status.Conditions, metav1.Condition{Type: api.ConditionIngressReady, Status: metav1.ConditionTrue})
	h := &InstanceHandler{Config: config.Config{InstanceDomainSuffix: "apps.example.com"},
		InstanceAuthLookup: kube.NewClient(newFakeClient(instance))}
	// Deliberately omit the direct Kubernetes client. Authorization must use
	// the configured view and never fall back to per-request API calls.
	r := instanceResolver{h}
	host, err := browserorigin.Host(instance.Name, string(instance.UID), h.Config.InstanceDomainSuffix)
	if err != nil {
		t.Fatal(err)
	}
	target, err := r.ResolveHost(context.Background(), host)
	if err != nil {
		t.Fatal(err)
	}
	if err := r.Authorize(context.Background(), target, auth.Claims{Alias: instance.Spec.User.Alias}); err != nil {
		t.Fatal(err)
	}
	if err := r.Authorize(context.Background(), target, auth.Claims{Alias: "other-owner"}); !errors.Is(err, instanceauth.ErrDenied) {
		t.Fatalf("wrong owner accepted: %v", err)
	}
	h.InstanceAuthLookup = kube.NewInstanceAccessCache(nil, h.Config.InstanceDomainSuffix)
	if _, err := r.ResolveHost(context.Background(), host); !errors.Is(err, kube.ErrInstanceAccessUnavailable) {
		t.Fatalf("unsynced lookup: %v", err)
	}
	if err := r.Authorize(context.Background(), target, auth.Claims{Alias: instance.Spec.User.Alias}); !errors.Is(err, kube.ErrInstanceAccessUnavailable) {
		t.Fatalf("unsynced authorization: %v", err)
	}
}

func TestHermesBootstrapUsesVerifiedInstanceTLSAndServerCredential(t *testing.T) {
	instance := sampleInstance()
	instance.UID = "00000000-0000-4000-8000-000000000001"
	instance.Spec.Agent.Type = api.AgentTypeHermes
	instance.Spec.GatewayTokenSecretRef = "gateway-token"
	instance.Status.Conditions = append(instance.Status.Conditions, metav1.Condition{Type: api.ConditionIngressReady, Status: metav1.ConditionTrue})
	secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "gateway-token", Namespace: instance.Status.Namespace},
		Data: map[string][]byte{"API_SERVER_KEY": []byte("synthetic-native-password")}}
	h := &InstanceHandler{Kube: kube.NewClient(newFakeClient(instance, secret)), Config: config.Config{InstanceDomainSuffix: "apps.example.com"}}
	host, err := browserorigin.Host(instance.Name, string(instance.UID), h.Config.InstanceDomainSuffix)
	if err != nil {
		t.Fatal(err)
	}
	target := instanceauth.Target{Name: instance.Name, UID: string(instance.UID), Host: host}
	var received atomic.Int32
	native := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		received.Add(1)
		if r.Host != host || r.TLS.ServerName != host || r.Method != "POST" || r.URL.Path != "/auth/password-login" || r.URL.RawQuery != "" {
			t.Errorf("unexpected native request: %s %s host=%s SNI=%s", r.Method, r.URL, r.Host, r.TLS.ServerName)
		}
		if r.Header.Get("Origin") != "https://"+host || r.Header.Get("Authorization") != "" || len(r.Cookies()) != 1 {
			t.Error("bootstrap leaked or omitted transport credentials")
		}
		c, err := r.Cookie(instanceauth.SessionCookie)
		if err != nil || c.Value != "synthetic-session-ticket" {
			t.Error("missing instance session")
		}
		var body map[string]string
		if json.NewDecoder(r.Body).Decode(&body) != nil || body["password"] != "synthetic-native-password" || body["next"] != "/" {
			t.Error("bootstrap did not deliver the server-side native login")
		}
		w.Header().Set("Content-Type", "application/json")
		http.SetCookie(w, &http.Cookie{Name: "native", Value: "synthetic-native-session", HttpOnly: true})
		w.Write([]byte(`{"ok":true}`))
	}))
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	cert := &x509.Certificate{SerialNumber: big.NewInt(1), DNSNames: []string{host}, NotBefore: time.Now().Add(-time.Minute), NotAfter: time.Now().Add(time.Hour),
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}
	der, err := x509.CreateCertificate(rand.Reader, cert, cert, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	native.TLS = &tls.Config{Certificates: []tls.Certificate{{Certificate: [][]byte{der}, PrivateKey: key}}}
	native.StartTLS()
	defer native.Close()
	roots := x509.NewCertPool()
	roots.AddCert(native.Certificate())
	transport := &http.Transport{TLSClientConfig: &tls.Config{RootCAs: roots}, DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, network, native.Listener.Addr().String())
	}}
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport, Timeout: 3 * time.Second}
	cookies, err := h.bootstrapHermes(context.Background(), target, "synthetic-session-ticket", client)
	if err != nil || len(cookies) != 1 || received.Load() != 1 {
		t.Fatalf("bootstrap failed: cookies=%d received=%d err=%v", len(cookies), received.Load(), err)
	}
	for _, invalid := range []instanceauth.Target{
		{Name: target.Name, UID: "replacement", Host: host},
		{Name: target.Name, UID: target.UID, Host: "other.apps.example.com"},
	} {
		if _, err := h.bootstrapHermes(context.Background(), invalid, "synthetic-session-ticket", client); err == nil {
			t.Fatal("mismatched target accepted")
		}
	}
	if received.Load() != 1 {
		t.Fatal("mismatched target received the native password")
	}
	// Trusting an unrelated CA never bypasses instance-host TLS verification.
	bad := transport.Clone()
	bad.TLSClientConfig.RootCAs = x509.NewCertPool()
	defer bad.CloseIdleConnections()
	if _, err := h.bootstrapHermes(context.Background(), target, "synthetic-session-ticket", &http.Client{Transport: bad, Timeout: time.Second}); err == nil {
		t.Fatal("untrusted instance certificate accepted")
	}
	if received.Load() != 1 {
		t.Fatal("unverified TLS endpoint received the native password")
	}
}
