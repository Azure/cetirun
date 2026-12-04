// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import "testing"

func TestSandboxAccessAllowsLegacyRouteNamesWithUIDHosts(t *testing.T) {
	for _, name := range []string{"api", "ui", "ordinary"} {
		if !sandboxAccessNameAllowed(name) {
			t.Errorf("instance name %q was rejected despite UID-qualified routing", name)
		}
	}
}
