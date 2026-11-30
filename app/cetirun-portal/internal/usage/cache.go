// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package usage

import (
	"sync"
	"time"
)

const (
	// cacheTTL is how long the report keeps the result of a query for each
	// scope, filter and page. A Dev SKU Kusto cluster has little query
	// capacity. The cache removes a result when it expires, so a result,
	// with the owner aliases of a report, stays in memory no longer.
	cacheTTL = 5 * time.Minute
	// cacheEntries bounds the number of kept results.
	cacheEntries = 512
)

type cacheEntry struct {
	value   any
	expires time.Time
	timer   cacheTimer
}

// cacheTimer is the part of a *time.Timer that the cache uses.
type cacheTimer interface {
	Stop() bool
}

// cache keeps query results for cacheTTL. A kept value is never changed:
// the report returns copies of it.
type cache struct {
	mu      sync.Mutex
	now     func() time.Time
	after   func(time.Duration, func()) cacheTimer
	entries map[string]cacheEntry
}

func newCache() *cache {
	return &cache{
		now:     time.Now,
		after:   func(d time.Duration, f func()) cacheTimer { return time.AfterFunc(d, f) },
		entries: map[string]cacheEntry{},
	}
}

func (c *cache) get(key string) (any, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	entry, ok := c.entries[key]
	if !ok {
		return nil, false
	}
	if !c.now().Before(entry.expires) {
		c.remove(key)
		return nil, false
	}
	return entry.value, true
}

func (c *cache) put(key string, value any) {
	c.mu.Lock()
	defer c.mu.Unlock()
	now := c.now()
	c.remove(key)
	if len(c.entries) >= cacheEntries {
		for k, entry := range c.entries {
			if !now.Before(entry.expires) {
				c.remove(k)
			}
		}
	}
	if len(c.entries) >= cacheEntries {
		// Without an expired entry, the one that expires first goes.
		first, at := "", time.Time{}
		for k, entry := range c.entries {
			if first == "" || entry.expires.Before(at) {
				first, at = k, entry.expires
			}
		}
		c.remove(first)
	}
	expires := now.Add(cacheTTL)
	c.entries[key] = cacheEntry{value: value, expires: expires, timer: c.after(cacheTTL, func() { c.expire(key, expires) })}
}

// expire removes the entry of a key when it expires, unless a later put
// replaced it.
func (c *cache) expire(key string, expires time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if entry, ok := c.entries[key]; ok && entry.expires.Equal(expires) {
		delete(c.entries, key)
	}
}

// remove deletes the entry of a key and stops its timer. The caller holds
// the lock.
func (c *cache) remove(key string) {
	if entry, ok := c.entries[key]; ok {
		if entry.timer != nil {
			entry.timer.Stop()
		}
		delete(c.entries, key)
	}
}
