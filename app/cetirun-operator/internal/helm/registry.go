// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"encoding/json"

	"helm.sh/helm/v3/pkg/chart"
	"helm.sh/helm/v3/pkg/release"
)

func nativeNoopUpgrade(previous *release.Release, desired *chart.Chart, values map[string]any) bool {
	return previous != nil && previous.Info != nil && previous.Info.Status == release.StatusDeployed &&
		sameJSON(previous.Chart, desired) && sameJSON(previous.Config, values)
}

// hooklessUpgrade tells whether an upgrade from the baseline revision previous
// skips the hooks of the chart: for an identical plan, or for a change of only
// the pull bindings (pullOnly). It does so only from a deployed baseline that is
// also the latest revision. A later revision, such as an upgrade that failed
// after its pre-upgrade hook replaced the StatefulSet, and a failed baseline,
// which the caller reads when no revision was ever deployed, such as a resize
// that failed before it changed the StatefulSet, can leave a StatefulSet that
// the values do not describe. Its patch then changes an immutable field, which
// only the pre-upgrade hook handles. Whether the running Pod is kept is decided
// apart from this, by pullOnly alone: running the hooks does not roll a Pod that
// only the pull bindings separate from the baseline.
func hooklessUpgrade(previous, last *release.Release, desired *chart.Chart, values map[string]any, pullOnly bool) bool {
	if previous == nil || previous.Info == nil || previous.Info.Status != release.StatusDeployed ||
		last == nil || last.Version != previous.Version {
		return false
	}
	return pullOnly || nativeNoopUpgrade(previous, desired, values)
}

// Same runtime inputs, different pull references: update future Pods without
// rolling the healthy writer. A later image/config upgrade restores the chart's
// normal update strategy. Secret content is never present in either values map.
func registryBindingOnly(previous *release.Release, chrt *chart.Chart, next map[string]any) bool {
	if previous == nil || !sameJSON(previous.Chart, chrt) {
		return false
	}
	withoutPull := func(values map[string]any) (map[string]any, string) {
		raw, err := json.Marshal(values)
		if err != nil {
			return nil, ""
		}
		var copy map[string]any
		if json.Unmarshal(raw, &copy) != nil {
			return nil, ""
		}
		runtime := object(copy["runtime"])
		pull, _ := json.Marshal(runtime["imagePullSecrets"])
		delete(runtime, "imagePullSecrets")
		delete(runtime, "preserveRunningPod")
		return copy, string(pull)
	}
	old, oldPull := withoutPull(previous.Config)
	desired, newPull := withoutPull(next)
	return old != nil && desired != nil &&
		(oldPull != newPull || object(previous.Config["runtime"])["preserveRunningPod"] == true) && sameJSON(old, desired)
}
