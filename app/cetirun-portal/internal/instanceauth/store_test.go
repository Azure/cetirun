// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package instanceauth

import (
	"context"
	"net"
	"testing"
	"time"
)

func TestRedisStoreRejectsMissingOrEmbeddedCredentials(t *testing.T) {
	for _, cfg := range [][2]string{{"redis://localhost:6379", ""}, {"redis://user:secret@localhost:6379", "separate"}, {"https://localhost", "separate"}} {
		if s, err := NewRedisStore(cfg[0], "", cfg[1]); err == nil {
			s.Close()
			t.Fatal("invalid Redis credentials accepted")
		}
	}
}

func TestRedisStoreFailsOnAuthenticationError(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	done := make(chan struct{})
	go func() {
		defer close(done)
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		conn.SetDeadline(time.Now().Add(3 * time.Second))
		var request [4096]byte
		if _, err := conn.Read(request[:]); err == nil {
			conn.Write([]byte("-WRONGPASS invalid username-password pair\r\n"))
		}
	}()
	store, err := NewRedisStore("redis://"+listener.Addr().String(), "", "synthetic-password")
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.Ping(context.Background()); err == nil {
		t.Fatal("unusable store reported healthy")
	}
	<-done
}
