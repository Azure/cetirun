// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package browserorigin

import "testing"

func TestOrigin(t *testing.T) {
	got, err := Origin("alice-work", "01234567-89ab-cdef-0123-456789abcdef", "apps.example.com")
	if err != nil {
		t.Fatal(err)
	}
	want := "https://alice-work-01234567-89ab-cdef-0123-456789abcdef.apps.example.com"
	if got != want {
		t.Fatalf("Origin() = %q, want %q", got, want)
	}
}

func TestHostRejectsInvalidInputs(t *testing.T) {
	for _, tc := range [][3]string{{"", "01234567-89ab-cdef-0123-456789abcdef", "apps.example.com"}, {"a", "bad", "apps.example.com"}, {"a", "01234567-89ab-cdef-0123-456789abcdef", "localhost"}, {"a", "01234567-89ab-cdef-0123-456789abcdef", "Apps.example.com"}} {
		if _, err := Host(tc[0], tc[1], tc[2]); err == nil {
			t.Errorf("Host(%q, %q, %q) accepted invalid input", tc[0], tc[1], tc[2])
		}
	}
}

func TestHostTruncatesName(t *testing.T) {
	got, err := Host("abcdefghijklmnopqrstuvwxyz-long", "01234567-89ab-cdef-0123-456789abcdef", "apps.example.com")
	if err != nil {
		t.Fatal(err)
	}
	if got[:26] != "abcdefghijklmnopqrstuvwxyz" {
		t.Fatalf("Host() prefix = %q", got[:26])
	}
}
