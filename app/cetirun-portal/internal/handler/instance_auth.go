// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package handler

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/auth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/instanceauth"
	"github.com/Azure/CetiRun/app/cetirun-portal/internal/kube"
	"github.com/Azure/CetiRun/app/internal/browserorigin"
	"k8s.io/apimachinery/pkg/api/meta"
)

type instanceResolver struct{ handler *InstanceHandler }

// Host lookup and authorization use the watched Agent view in production.
// Tests without a background watcher can use their isolated direct client.
func (r instanceResolver) ResolveHost(ctx context.Context, host string) (instanceauth.Target, error) {
	ctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	if indexed, ok := r.handler.InstanceAuthLookup.(interface {
		GetInstanceByHost(context.Context, string) (*api.Agent, error)
	}); ok {
		instance, err := indexed.GetInstanceByHost(ctx, host)
		if kube.IsNotFound(err) {
			return instanceauth.Target{}, instanceauth.ErrDenied
		}
		if err != nil {
			return instanceauth.Target{}, err
		}
		if !instanceBrowserAvailable(instance) {
			return instanceauth.Target{}, instanceauth.ErrDenied
		}
		return instanceauth.Target{Name: instance.Name, UID: string(instance.UID), Host: host}, nil
	}
	lookup := r.handler.InstanceAuthLookup
	if lookup == nil {
		lookup = r.handler.Kube
	}
	instances, err := lookup.ListAllInstances(ctx)
	if err != nil {
		return instanceauth.Target{}, err
	}
	for i := range instances {
		instance := &instances[i]
		candidate, err := browserorigin.Host(instance.Name, string(instance.UID), r.handler.Config.InstanceDomainSuffix)
		if err == nil && candidate == host && instanceBrowserAvailable(instance) {
			return instanceauth.Target{Name: instance.Name, UID: string(instance.UID), Host: candidate}, nil
		}
	}
	return instanceauth.Target{}, instanceauth.ErrDenied
}

func instanceBrowserAvailable(instance *api.Agent) bool {
	return instance != nil && instance.DeletionTimestamp.IsZero() && !instance.Spec.Suspended &&
		instance.Status.Phase == api.PhaseReady && meta.IsStatusConditionTrue(instance.Status.Conditions, api.ConditionIngressReady)
}

func (r instanceResolver) Authorize(ctx context.Context, target instanceauth.Target, claims auth.Claims) error {
	ctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	lookup := r.handler.InstanceAuthLookup
	if lookup == nil {
		lookup = r.handler.Kube
	}
	instance, err := lookup.GetInstanceByName(ctx, target.Name)
	if err != nil {
		if kube.IsNotFound(err) {
			return instanceauth.ErrDenied
		}
		return err
	}
	host, err := browserorigin.Host(instance.Name, string(instance.UID), r.handler.Config.InstanceDomainSuffix)
	if err != nil || target.UID != string(instance.UID) || host != target.Host || !instanceBrowserAvailable(instance) || !ownsInstance(instance, claims) {
		return instanceauth.ErrDenied
	}
	return nil
}

// ConfigureInstanceAuth is used once at startup. Tests can supply an isolated
// store, while production always supplies the shared Redis implementation.
func (h *InstanceHandler) ConfigureInstanceAuth(store instanceauth.Store) error {
	service, err := instanceauth.New(h.Config.PortalOrigin, h.Config.InstanceDomainSuffix, store, instanceResolver{h})
	if err != nil {
		return err
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	if address := h.Config.InstanceGatewayAddress; address != "" {
		if _, port, err := net.SplitHostPort(address); err != nil || port != "443" {
			return errors.New("instance gateway address must use port 443")
		}
		dialer := &net.Dialer{Timeout: 5 * time.Second}
		// Dial the ingress Service while retaining the computed instance hostname
		// for TLS certificate verification, SNI and HTTP Host. No DNS hairpin.
		transport.DialContext = func(ctx context.Context, network, _ string) (net.Conn, error) {
			return dialer.DialContext(ctx, network, address)
		}
	}
	client := &http.Client{Transport: transport, Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	service.Bootstrap = func(ctx context.Context, target instanceauth.Target, ticket string) ([]*http.Cookie, error) {
		return h.bootstrapHermes(ctx, target, ticket, client)
	}
	h.InstanceAuth = service
	proxy, err := url.Parse(h.Config.OAuth2ProxyURL)
	if err != nil || proxy.Scheme != "http" || !strings.HasSuffix(proxy.Hostname(), ".svc.cluster.local") || proxy.Port() != "4180" || proxy.User != nil || proxy.Path != "" || proxy.RawQuery != "" || proxy.Fragment != "" {
		return errors.New("OAuth2 Proxy URL must be an explicit internal Service on port 4180")
	}
	proxyClient := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{Proxy: nil}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	service.SignOut = func(ctx context.Context, cookies []*http.Cookie) error {
		req, _ := http.NewRequestWithContext(ctx, http.MethodGet, proxy.String()+"/oauth2/sign_out", nil)
		for _, c := range cookies {
			if c.Name == "__Host-cetirun_oauth2" || strings.HasPrefix(c.Name, "__Host-cetirun_oauth2_") {
				req.AddCookie(c)
			}
		}
		response, err := proxyClient.Do(req)
		if err != nil {
			return errors.New("platform sign-out is unavailable")
		}
		defer response.Body.Close()
		if response.StatusCode >= 400 {
			return errors.New("platform sign-out failed")
		}
		return nil
	}
	return nil
}

// The handoff sends the native password directly from Portal to the verified
// instance via its normal TLS/authenticated ingress, without browser mediation.
func (h *InstanceHandler) bootstrapHermes(ctx context.Context, target instanceauth.Target, ticket string, client *http.Client) ([]*http.Cookie, error) {
	instance, err := h.Kube.GetInstanceByName(ctx, target.Name)
	if err != nil {
		return nil, err
	}
	if string(instance.UID) != target.UID || !instanceBrowserAvailable(instance) {
		return nil, instanceauth.ErrDenied
	}
	host, err := browserorigin.Host(instance.Name, string(instance.UID), h.Config.InstanceDomainSuffix)
	if err != nil || host != target.Host {
		return nil, instanceauth.ErrDenied
	}
	if instance.Spec.Agent.Type != api.AgentTypeHermes {
		return nil, nil
	}
	password, err := h.Kube.GetAPIServerKey(ctx, instance.Status.Namespace, instance.Spec.GatewayTokenSecretRef)
	if err != nil || password == "" {
		return nil, errors.New("native sign-in credential is unavailable")
	}
	body, _ := json.Marshal(map[string]string{"provider": "basic", "username": "cetirun", "password": password, "next": "/"})
	req, err := http.NewRequestWithContext(ctx, "POST", "https://"+target.Host+"/auth/password-login", bytes.NewReader(body))
	if err != nil {
		return nil, errors.New("native sign-in request is invalid")
	}
	req.Header.Set("Origin", "https://"+target.Host)
	req.Header.Set("Content-Type", "application/json")
	req.AddCookie(&http.Cookie{Name: instanceauth.SessionCookie, Value: ticket})
	response, err := client.Do(req)
	if err != nil {
		return nil, errors.New("native sign-in endpoint is unavailable")
	}
	defer response.Body.Close()
	var result struct {
		OK bool `json:"ok"`
	}
	if response.StatusCode != http.StatusOK || !strings.HasPrefix(response.Header.Get("Content-Type"), "application/json") ||
		json.NewDecoder(io.LimitReader(response.Body, 65536)).Decode(&result) != nil || !result.OK || len(response.Cookies()) == 0 {
		return nil, errors.New("native sign-in failed")
	}
	return response.Cookies(), nil
}
