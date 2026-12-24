// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"slices"
	"strings"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/durationpb"
	networking "istio.io/api/networking/v1beta1"
	istio "istio.io/client-go/pkg/apis/networking/v1beta1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
)

const (
	destinationRuleHostIndex = "spec.host"
	hermesWebappHostIndex    = "sandbox.hermesWebappHosts"
)

func destinationRuleHost(obj client.Object) string {
	host := strings.TrimSuffix(obj.(*istio.DestinationRule).Spec.Host, ".")
	if strings.HasPrefix(host, "*") {
		return host
	}
	service, domain, _ := strings.Cut(host, ".")
	ns := obj.GetNamespace()
	if domain == "" || domain == ns || domain == ns+".svc" {
		return service + "." + ns + ".svc.cluster.local"
	}
	return host
}

func indexDestinationRuleHost(obj client.Object) []string {
	return []string{destinationRuleHost(obj)}
}

func indexHermesWebappHosts(obj client.Object) []string {
	agent := obj.(*api.Agent)
	if agent.Spec.Agent.Type != api.AgentTypeHermes || agent.Spec.SandboxRef == "" {
		return nil
	}
	return webappPolicyHosts(instanceServiceName(agent.Name) + "." + instanceNamespace(agent.Name) + ".svc.cluster.local")
}

// A rule can name the service or use a wildcard at any DNS label boundary.
func webappPolicyHosts(host string) []string {
	hosts := []string{host, "*"}
	for i, ch := range host {
		if ch == '.' {
			hosts = append(hosts, "*"+host[i:])
		}
	}
	return hosts
}

func (r *AgentReconciler) enqueueHermesWebappAgents(ctx context.Context, obj client.Object) []reconcile.Request {
	agents := &api.AgentList{}
	if err := r.istioRuleCache.List(ctx, agents, client.MatchingFields{hermesWebappHostIndex: destinationRuleHost(obj)}); err != nil {
		log.FromContext(ctx).Error(err, "list Hermes Agents for destination rule")
		return nil
	}
	var requests []reconcile.Request
	for i := range agents.Items {
		requests = append(requests, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(&agents.Items[i])})
	}
	return requests
}

// The Gateway resource and the proxies that connect to the Webapp can be in different namespaces.
func hermesWebappConsumers(ingress []sandboxpolicy.Destination) []string {
	var namespaces []string
	for _, destination := range ingress {
		for _, port := range destination.Ports {
			if port.Port == hermesWebappPort && (port.Protocol == "" || port.Protocol == corev1.ProtocolTCP) {
				namespaces = append(namespaces, destination.Peer.Namespace)
				break
			}
		}
	}
	return uniqueReferences(namespaces)
}

func webappPolicyVisibleTo(rule *istio.DestinationRule, consumer string) bool {
	if rule.Spec.WorkloadSelector != nil && rule.Namespace != consumer {
		return false
	}
	exports := rule.Spec.ExportTo
	return len(exports) == 0 || slices.Contains(exports, "*") || slices.Contains(exports, consumer) ||
		rule.Namespace == consumer && slices.Contains(exports, ".")
}

// The mesh root is unknown. Preserve any matching external policy visible to a proxy.
func (r *AgentReconciler) webappPoolExports(ctx context.Context, namespace string, hosts, consumers []string) ([]string, error) {
	exports := slices.Clone(consumers)
	lookup := func(reader client.Reader, opts ...client.ListOption) error {
		rules := &istio.DestinationRuleList{}
		if err := reader.List(ctx, rules, opts...); err != nil {
			return err
		}
		for _, rule := range rules.Items {
			if rule.Namespace == namespace || !slices.Contains(hosts, destinationRuleHost(rule)) {
				continue
			}
			exports = slices.DeleteFunc(exports, func(ns string) bool { return webappPolicyVisibleTo(rule, ns) })
		}
		return nil
	}
	if r.istioRuleCache == nil {
		// Standalone clients do not have the manager's field indexes.
		err := lookup(r.Client)
		return exports, err
	}
	for _, key := range hosts {
		err := lookup(r.istioRuleCache, client.MatchingFields{destinationRuleHostIndex: key})
		if err != nil || len(exports) == 0 {
			return exports, err
		}
	}
	return exports, nil
}

func (r *AgentReconciler) reconcileHermesWebappPool(ctx context.Context, agent *api.Agent, consumers []string) error {
	const name = "cetirun-hermes-webapp"
	namespace := instanceNamespace(agent.Name)
	host := instanceServiceName(agent.Name) + "." + namespace + ".svc.cluster.local"
	hosts := webappPolicyHosts(host)
	rules := &istio.DestinationRuleList{}
	if err := r.customReader().List(ctx, rules, client.InNamespace(namespace)); err != nil {
		return err
	}
	var current *istio.DestinationRule
	for _, rule := range rules.Items {
		if rule.Name == name {
			if !sandboxBuiltinOwned(rule, agent) || rule.Annotations[customAgentUID] != string(agent.UID) {
				return nil
			}
			current = rule
			continue
		}
		// Istio merges rules for a host. Leave existing traffic policy in control.
		if slices.Contains(hosts, destinationRuleHost(rule)) {
			consumers = nil
		}
	}
	if len(consumers) > 0 {
		var err error
		consumers, err = r.webappPoolExports(ctx, namespace, hosts, consumers)
		if err != nil {
			return err
		}
	}
	// An empty exportTo defaults to all namespaces.
	if len(consumers) == 0 {
		if current == nil {
			return nil
		}
		return client.IgnoreNotFound(r.Delete(ctx, current, client.Preconditions{UID: &current.UID, ResourceVersion: &current.ResourceVersion}))
	}

	// Retire idle HTTP connections before Uvicorn's five-second keep-alive expires.
	policy := &networking.TrafficPolicy_PortTrafficPolicy{
		Port: &networking.PortSelector{Number: hermesWebappPort},
		ConnectionPool: &networking.ConnectionPoolSettings{
			Http: &networking.ConnectionPoolSettings_HTTPSettings{IdleTimeout: durationpb.New(3 * time.Second)},
		},
	}
	desired := &istio.DestinationRule{
		ObjectMeta: metav1.ObjectMeta{
			Name: name, Namespace: namespace,
			OwnerReferences: []metav1.OwnerReference{sandboxworkload.AgentOwner(agent.Name, agent.UID)},
			Annotations:     map[string]string{customAgentUID: string(agent.UID)},
		},
		Spec: networking.DestinationRule{
			Host: host, ExportTo: consumers,
			TrafficPolicy: &networking.TrafficPolicy{PortLevelSettings: []*networking.TrafficPolicy_PortTrafficPolicy{policy}},
		},
	}
	if current == nil {
		return r.Create(ctx, desired)
	}
	if proto.Equal(&current.Spec, &desired.Spec) {
		return nil
	}
	desired.ObjectMeta = current.ObjectMeta
	return r.Update(ctx, desired)
}
