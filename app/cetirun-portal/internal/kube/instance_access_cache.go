// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"errors"
	"sync"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/internal/browserorigin"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/watch"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

var ErrInstanceAccessUnavailable = errors.New("instance authorization cache is unavailable")

// InstanceAccessCache serves only browser authorization reads. Mutations and
// native credential bootstrap continue to use the direct Kubernetes client.
// Each snapshot is followed from its resourceVersion, so changes between the
// list and watch are retained. A closed/failed watch invalidates the snapshot;
// recovery requires a fresh list and watch, never a request-time API fallback.
type InstanceAccessCache struct {
	source     client.WithWatch
	suffix     string
	mu         sync.RWMutex
	instances  map[string]*api.Agent
	hosts      map[string]string
	validUntil time.Time
	ctx        context.Context
}

func NewInstanceAccessCache(source client.WithWatch, suffix string) *InstanceAccessCache {
	return &InstanceAccessCache{source: source, suffix: suffix}
}

func (c *InstanceAccessCache) invalidate() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.instances = nil
	c.hosts = nil
	c.validUntil = time.Time{}
}

// Run must be called once for the lifetime of the Portal. The bounded watch
// also stops an unresponsive connection from keeping old authorization data
// usable indefinitely, even if a transport fails to deliver its close event.
func (c *InstanceAccessCache) Run(ctx context.Context) {
	c.mu.Lock()
	c.ctx = ctx
	c.mu.Unlock()
	defer c.invalidate()
	for ctx.Err() == nil {
		started := time.Now()
		c.follow(ctx)
		c.invalidate()
		// Reopen a healthy timed-out watch immediately; back off fast failures.
		delay := time.Second - time.Since(started)
		if delay <= 0 {
			continue
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(delay):
		}
	}
}

func (c *InstanceAccessCache) follow(ctx context.Context) {
	listCtx, cancelList := context.WithTimeout(ctx, 10*time.Second)
	list := &api.AgentList{}
	err := c.source.List(listCtx, list)
	cancelList()
	if err != nil || list.ResourceVersion == "" {
		return
	}
	watchCtx, cancelWatch := context.WithTimeout(ctx, 35*time.Second)
	defer cancelWatch()
	seconds := int64(30)
	stream, err := c.source.Watch(watchCtx, &api.AgentList{}, &client.ListOptions{Raw: &metav1.ListOptions{
		ResourceVersion: list.ResourceVersion, TimeoutSeconds: &seconds, AllowWatchBookmarks: true,
	}})
	if err != nil {
		return
	}
	defer stream.Stop()
	instances := make(map[string]*api.Agent, len(list.Items))
	hosts := make(map[string]string, len(list.Items))
	for i := range list.Items {
		instances[list.Items[i].Name] = list.Items[i].DeepCopy()
		if host, err := browserorigin.Host(list.Items[i].Name, string(list.Items[i].UID), c.suffix); err == nil {
			hosts[host] = list.Items[i].Name
		}
	}
	c.mu.Lock()
	c.instances = instances
	c.hosts = hosts
	c.validUntil, _ = watchCtx.Deadline()
	c.mu.Unlock()
	for {
		select {
		case <-watchCtx.Done():
			return
		case event, ok := <-stream.ResultChan():
			if !ok || event.Type == watch.Error {
				return
			}
			if event.Type == watch.Bookmark {
				continue
			}
			instance, ok := event.Object.(*api.Agent)
			if !ok || instance.Name == "" {
				return
			}
			c.mu.Lock()
			switch event.Type {
			case watch.Added, watch.Modified:
				c.removeHost(c.instances[instance.Name])
				c.instances[instance.Name] = instance.DeepCopy()
				if host, err := browserorigin.Host(instance.Name, string(instance.UID), c.suffix); err == nil {
					c.hosts[host] = instance.Name
				}
			case watch.Deleted:
				if current := c.instances[instance.Name]; current != nil && current.UID == instance.UID {
					c.removeHost(current)
					delete(c.instances, instance.Name)
				}
			default:
				c.mu.Unlock()
				return
			}
			c.mu.Unlock()
		}
	}
}

func (c *InstanceAccessCache) removeHost(instance *api.Agent) {
	if instance != nil {
		if host, err := browserorigin.Host(instance.Name, string(instance.UID), c.suffix); err == nil {
			delete(c.hosts, host)
		}
	}
}

// GetInstanceByHost avoids a full Agent scan, including for unknown hosts.
func (c *InstanceAccessCache) GetInstanceByHost(ctx context.Context, host string) (*api.Agent, error) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if !c.available() {
		return nil, ErrInstanceAccessUnavailable
	}
	instance := c.instances[c.hosts[host]]
	if instance == nil {
		return nil, apierrors.NewNotFound(api.GroupVersion.WithResource("agents").GroupResource(), host)
	}
	return instance.DeepCopy(), nil
}

func (c *InstanceAccessCache) available() bool {
	return c.ctx != nil && c.ctx.Err() == nil && c.instances != nil && time.Now().Before(c.validUntil)
}

func (c *InstanceAccessCache) Ready(ctx context.Context) error {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if !c.available() {
		return ErrInstanceAccessUnavailable
	}
	return nil
}

func (c *InstanceAccessCache) GetInstanceByName(ctx context.Context, name string) (*api.Agent, error) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if !c.available() {
		return nil, ErrInstanceAccessUnavailable
	}
	instance := c.instances[name]
	if instance == nil {
		return nil, apierrors.NewNotFound(api.GroupVersion.WithResource("agents").GroupResource(), name)
	}
	return instance.DeepCopy(), nil
}

func (c *InstanceAccessCache) ListAllInstances(ctx context.Context) ([]api.Agent, error) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if !c.available() {
		return nil, ErrInstanceAccessUnavailable
	}
	result := make([]api.Agent, 0, len(c.instances))
	for _, instance := range c.instances {
		result = append(result, *instance.DeepCopy())
	}
	return result, nil
}
