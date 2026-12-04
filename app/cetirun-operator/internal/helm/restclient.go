// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"sync"

	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/client-go/discovery"
	"k8s.io/client-go/discovery/cached/memory"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/restmapper"
	"k8s.io/client-go/tools/clientcmd"
	"k8s.io/client-go/tools/clientcmd/api"
)

// inClusterClientGetter implements genericclioptions.RESTClientGetter using an in-cluster REST config.
type inClusterClientGetter struct {
	restConfig *rest.Config
	namespace  string
	mu         sync.Mutex
	discovery  discovery.CachedDiscoveryInterface
	mapper     meta.RESTMapper
}

func restClientGetter(cfg *rest.Config, namespace string) *inClusterClientGetter {
	return &inClusterClientGetter{restConfig: cfg, namespace: namespace}
}

func (g *inClusterClientGetter) ToRESTConfig() (*rest.Config, error) {
	return g.restConfig, nil
}

func (g *inClusterClientGetter) ToDiscoveryClient() (discovery.CachedDiscoveryInterface, error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.discoveryClientLocked()
}

func (g *inClusterClientGetter) discoveryClientLocked() (discovery.CachedDiscoveryInterface, error) {
	if g.discovery != nil {
		return g.discovery, nil
	}
	dc, err := discovery.NewDiscoveryClientForConfig(g.restConfig)
	if err != nil {
		return nil, err
	}
	g.discovery = memory.NewMemCacheClient(dc)
	return g.discovery, nil
}

func (g *inClusterClientGetter) ToRESTMapper() (meta.RESTMapper, error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.mapper != nil {
		return g.mapper, nil
	}
	dc, err := g.discoveryClientLocked()
	if err != nil {
		return nil, err
	}
	// Keep the discovery client and mapper tied to this getter. In particular,
	// do not share either across Helm actions: rest.Config may wrap requests
	// with an operation-specific context or authorization guard.
	g.mapper = restmapper.NewDeferredDiscoveryRESTMapper(dc)
	return g.mapper, nil
}

func (g *inClusterClientGetter) ToRawKubeConfigLoader() clientcmd.ClientConfig {
	return clientcmd.NewDefaultClientConfig(
		api.Config{},
		&clientcmd.ConfigOverrides{
			Context: api.Context{
				Namespace: g.namespace,
			},
		},
	)
}
