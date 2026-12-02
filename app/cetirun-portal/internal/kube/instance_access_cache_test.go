// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/watch"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

type accessWatchSource struct {
	client.WithWatch
	lists   atomic.Int32
	down    atomic.Bool
	watches chan *watch.RaceFreeFakeWatcher
	version chan string
}

func (s *accessWatchSource) List(_ context.Context, object client.ObjectList, _ ...client.ListOption) error {
	s.lists.Add(1)
	if s.down.Load() {
		return errors.New("synthetic API failure")
	}
	*object.(*api.AgentList) = api.AgentList{ListMeta: metav1.ListMeta{ResourceVersion: "123"}, Items: []api.Agent{
		{ObjectMeta: metav1.ObjectMeta{Name: "demo", UID: "00000000-0000-4000-8000-000000000001"}},
	}}
	return nil
}

func (s *accessWatchSource) Watch(_ context.Context, _ client.ObjectList, options ...client.ListOption) (watch.Interface, error) {
	opts := &client.ListOptions{}
	for _, option := range options {
		option.ApplyToList(opts)
	}
	s.version <- opts.Raw.ResourceVersion
	w := watch.NewRaceFreeFake()
	s.watches <- w
	return w, nil
}

func accessEventually(t *testing.T, predicate func() bool) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for !predicate() {
		if time.Now().After(deadline) {
			t.Fatal("watch state did not converge")
		}
		time.Sleep(time.Millisecond)
	}
}

func TestInstanceAccessCacheFollowsChangesWithoutPerRequestAPIReads(t *testing.T) {
	source := &accessWatchSource{watches: make(chan *watch.RaceFreeFakeWatcher, 4), version: make(chan string, 4)}
	c := NewInstanceAccessCache(source, "apps.example.com")
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { c.Run(ctx); close(done) }()
	t.Cleanup(func() { cancel(); <-done })
	accessEventually(t, func() bool { return c.Ready(ctx) == nil })
	stream := <-source.watches
	if rv := <-source.version; rv != "123" {
		t.Fatalf("watch did not follow snapshot resourceVersion: %q", rv)
	}
	for range 100 {
		instance, err := c.GetInstanceByName(ctx, "demo")
		if err != nil || instance.UID != "00000000-0000-4000-8000-000000000001" {
			t.Fatalf("cached get: %v", err)
		}
		instance.Name = "must-not-mutate-cache"
		if _, err := c.ListAllInstances(ctx); err != nil {
			t.Fatal(err)
		}
	}
	if source.lists.Load() != 1 {
		t.Fatalf("requests made %d API lists", source.lists.Load())
	}
	oldHost := "demo-00000000-0000-4000-8000-000000000001.apps.example.com"
	newHost := "demo-00000000-0000-4000-8000-000000000002.apps.example.com"
	if _, err := c.GetInstanceByHost(ctx, oldHost); err != nil {
		t.Fatal(err)
	}
	for range 100 {
		if _, err := c.GetInstanceByHost(ctx, "unknown.apps.example.com"); !IsNotFound(err) {
			t.Fatalf("unknown host: %v", err)
		}
	}
	if source.lists.Load() != 1 {
		t.Fatal("unknown hosts queried the API")
	}
	changed := &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: "demo", UID: "00000000-0000-4000-8000-000000000002"}}
	changed.Spec.User.Alias = "new-owner"
	changed.Spec.Suspended = true
	changed.Status.Phase = api.PhaseReady
	changed.Status.Conditions = []metav1.Condition{{Type: api.ConditionIngressReady, Status: metav1.ConditionFalse}}
	stream.Modify(changed)
	accessEventually(t, func() bool {
		v, err := c.GetInstanceByName(ctx, "demo")
		return err == nil && v.UID == changed.UID && v.Spec.User.Alias == "new-owner" && v.Spec.Suspended &&
			len(v.Status.Conditions) == 1 && v.Status.Conditions[0].Status == metav1.ConditionFalse
	})
	deleting := changed.DeepCopy()
	if _, err := c.GetInstanceByHost(ctx, oldHost); !IsNotFound(err) {
		t.Fatalf("replaced host retained: %v", err)
	}
	if _, err := c.GetInstanceByHost(ctx, newHost); err != nil {
		t.Fatal(err)
	}
	now := metav1.Now()
	deleting.DeletionTimestamp = &now
	stream.Modify(deleting)
	accessEventually(t, func() bool {
		v, err := c.GetInstanceByName(ctx, "demo")
		return err == nil && !v.DeletionTimestamp.IsZero()
	})
	stream.Delete(deleting)
	accessEventually(t, func() bool { _, err := c.GetInstanceByName(ctx, "demo"); return IsNotFound(err) })
	if _, err := c.GetInstanceByHost(ctx, newHost); !IsNotFound(err) {
		t.Fatalf("deleted host retained: %v", err)
	}

	source.down.Store(true)
	stream.Stop()
	accessEventually(t, func() bool { return errors.Is(c.Ready(ctx), ErrInstanceAccessUnavailable) })
	if _, err := c.GetInstanceByName(ctx, "demo"); !errors.Is(err, ErrInstanceAccessUnavailable) {
		t.Fatalf("closed watch served data: %v", err)
	}
	source.down.Store(false)
	accessEventually(t, func() bool { return c.Ready(ctx) == nil })
	if source.lists.Load() < 2 {
		t.Fatal("reconnected without a new snapshot")
	}
	cancel()
	if err := c.Ready(context.Background()); !errors.Is(err, ErrInstanceAccessUnavailable) {
		t.Fatalf("cancelled cache remained ready: %v", err)
	}
}

func TestInstanceAccessCacheRejectsUnsyncedAndExpiredViews(t *testing.T) {
	c := NewInstanceAccessCache(nil, "apps.example.com")
	ctx := context.Background()
	for _, expired := range []bool{false, true} {
		if expired {
			c.ctx = ctx
			c.instances = map[string]*api.Agent{"demo": {ObjectMeta: metav1.ObjectMeta{Name: "demo"}}}
			c.validUntil = time.Now().Add(-time.Second)
		}
		if err := c.Ready(ctx); !errors.Is(err, ErrInstanceAccessUnavailable) {
			t.Fatalf("unexpected readiness: %v", err)
		}
		if _, err := c.GetInstanceByName(ctx, "demo"); !errors.Is(err, ErrInstanceAccessUnavailable) {
			t.Fatalf("unexpected get: %v", err)
		}
		if _, err := c.ListAllInstances(ctx); !errors.Is(err, ErrInstanceAccessUnavailable) {
			t.Fatalf("unexpected list: %v", err)
		}
	}
}
