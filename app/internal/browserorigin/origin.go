// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// Package browserorigin derives the stable, instance-specific HTTPS origin
// used by the public gateway.
package browserorigin

import (
	"fmt"
	"net/url"
	"regexp"
	"strings"
)

var uuidPattern = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)
var suffixPattern = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$`)
var namePattern = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$`)

// ValidateSuffix validates a DNS suffix containing at least one dot.
func ValidateSuffix(suffix string) error {
	if suffix != strings.ToLower(suffix) || !suffixPattern.MatchString(suffix) || len(suffix) > 189 {
		return fmt.Errorf("invalid instance domain suffix")
	}
	return nil
}

// Host derives an instance hostname. The UID prevents a deleted instance's
// browser origin from being reused by a replacement with the same name.
func Host(name, uid, suffix string) (string, error) {
	if !namePattern.MatchString(name) || name == "" {
		return "", fmt.Errorf("invalid instance name")
	}
	if !uuidPattern.MatchString(uid) {
		return "", fmt.Errorf("invalid instance uid")
	}
	if err := ValidateSuffix(suffix); err != nil {
		return "", err
	}
	prefix := name
	if len(prefix) > 26 {
		prefix = prefix[:26]
	}
	prefix = strings.TrimRight(prefix, "-")
	host := prefix + "-" + strings.ToLower(uid) + "." + strings.ToLower(suffix)
	if len(host) > 253 {
		return "", fmt.Errorf("instance hostname is too long")
	}
	return host, nil
}

// Origin returns the canonical HTTPS origin for an instance.
func Origin(name, uid, suffix string) (string, error) {
	host, err := Host(name, uid, suffix)
	if err != nil {
		return "", err
	}
	u := url.URL{Scheme: "https", Host: host}
	return u.String(), nil
}
