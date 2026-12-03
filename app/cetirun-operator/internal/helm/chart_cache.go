// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"bytes"
	"fmt"
	"strings"

	"helm.sh/helm/v3/pkg/chart"
	"helm.sh/helm/v3/pkg/chart/loader"
	"helm.sh/helm/v3/pkg/registry"
)

const (
	maxCachedCharts     = 16
	maxCachedChartBytes = 64 << 20
)

type cachedChart struct {
	archive  []byte
	lastUsed uint64
}

type chartLoadKey struct {
	client  *registry.Client
	ref     string
	version string
	pinned  bool
}

type chartLoad struct {
	done    chan struct{}
	archive []byte
	err     error
}

// loadArchive is called only after this caller has resolved/authenticated ref.
// Successful bytes can be shared across clients, but in-flight work must retain
// the originating client's credentials and request-specific cancellation. A cold
// cache may therefore download once per concurrent client, rather than coupling
// independent actions to the first client's transport or failure.
func (c *Client) loadArchive(client *registry.Client, ref, version string, pinned bool) ([]byte, error) {
	key := chartLoadKey{client: client, ref: ref, version: version, pinned: pinned}
	c.chartsMu.Lock()
	if cached, ok := c.charts[ref]; ok {
		c.cacheClock++
		cached.lastUsed = c.cacheClock
		c.charts[ref] = cached
		archive := bytes.Clone(cached.archive)
		c.chartsMu.Unlock()
		return archive, nil
	}
	if pending, ok := c.inflight[key]; ok {
		c.chartsMu.Unlock()
		// The same client has the same transport/context. Independent callers
		// of InspectChart create distinct registry clients and never wait here.
		<-pending.done
		return bytes.Clone(pending.archive), pending.err
	}
	if c.inflight == nil {
		c.inflight = make(map[chartLoadKey]*chartLoad)
	}
	pending := &chartLoad{done: make(chan struct{})}
	c.inflight[key] = pending
	c.chartsMu.Unlock()

	archive, err := pullChartArchive(client, ref, version, pinned)
	c.chartsMu.Lock()
	delete(c.inflight, key)
	if err == nil {
		c.cacheArchiveLocked(ref, archive)
	}
	pending.archive, pending.err = archive, err
	close(pending.done)
	c.chartsMu.Unlock()
	return bytes.Clone(archive), err
}

func pullChartArchive(client *registry.Client, ref, version string, pinned bool) ([]byte, error) {
	result, err := client.Pull(ref)
	if err != nil {
		return nil, &ChartDownloadError{Chart: "oci://" + ref, Version: version, Err: err}
	}
	if result == nil || result.Manifest == nil || result.Chart == nil || len(result.Chart.Data) == 0 {
		return nil, fmt.Errorf("registry response did not contain a chart layer")
	}
	_, digest, ok := strings.Cut(ref, "@")
	if !ok || result.Manifest.Digest != digest {
		return nil, fmt.Errorf("registry response manifest digest %q does not match requested %q", result.Manifest.Digest, ref)
	}
	if _, err := validatedChartArchive(result.Chart.Data, version, pinned); err != nil {
		return nil, err
	}
	return bytes.Clone(result.Chart.Data), nil
}

func validatedChartArchive(archive []byte, version string, pinned bool) (*chart.Chart, error) {
	chrt, err := loader.LoadArchive(bytes.NewReader(archive))
	if err != nil {
		return nil, fmt.Errorf("load runtime chart archive: %w", err)
	}
	if pinned && (chrt.Metadata == nil || chrt.Name() != "cetirun" || chrt.Metadata.Version != version) {
		return nil, fmt.Errorf("pinned runtime chart metadata does not match cetirun version %s", version)
	}
	return chrt, nil
}

// cacheArchiveLocked stores only verified immutable archives. Callers hold
// chartsMu; network requests and archive parsing happen outside that lock.
func (c *Client) cacheArchiveLocked(ref string, archive []byte) {
	if len(archive) > maxCachedChartBytes {
		return
	}
	if c.charts == nil {
		c.charts = make(map[string]cachedChart)
	}
	c.cacheClock++
	if cached, ok := c.charts[ref]; ok {
		// Independent clients can finish the same immutable download together.
		cached.lastUsed = c.cacheClock
		c.charts[ref] = cached
		return
	}
	for len(c.charts) >= maxCachedCharts || c.chartBytes+int64(len(archive)) > maxCachedChartBytes {
		var oldest string
		var oldestUse uint64
		for k, cached := range c.charts {
			if oldest == "" || cached.lastUsed < oldestUse {
				oldest, oldestUse = k, cached.lastUsed
			}
		}
		c.chartBytes -= int64(len(c.charts[oldest].archive))
		delete(c.charts, oldest)
	}
	c.charts[ref] = cachedChart{archive: bytes.Clone(archive), lastUsed: c.cacheClock}
	c.chartBytes += int64(len(archive))
}
