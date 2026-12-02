// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package instanceauth

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"net"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

type redisStub struct {
	listener net.Listener
	mu       sync.Mutex
	values   map[string]string
	counts   map[string]int64
	expires  map[string]time.Time
	lastTTL  time.Duration
	setErr   bool
	delErr   bool
	evalErr  bool
}

func newRedisStub(t *testing.T, setErr, delErr bool) *redisStub {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	s := &redisStub{listener: l, values: map[string]string{}, counts: map[string]int64{}, expires: map[string]time.Time{}, setErr: setErr, delErr: delErr}
	go s.serve()
	t.Cleanup(func() { l.Close() })
	return s
}

func (s *redisStub) serve() {
	for {
		conn, err := s.listener.Accept()
		if err != nil {
			return
		}
		go s.connection(conn)
	}
}

func readRedisCommand(r *bufio.Reader) ([]string, error) {
	line, err := r.ReadString('\n')
	if err != nil {
		return nil, err
	}
	if !strings.HasPrefix(line, "*") {
		return nil, fmt.Errorf("unexpected redis request %q", line)
	}
	n, err := strconv.Atoi(strings.TrimSpace(line[1:]))
	if err != nil {
		return nil, err
	}
	args := make([]string, n)
	for i := range args {
		line, err = r.ReadString('\n')
		if err != nil {
			return nil, err
		}
		if !strings.HasPrefix(line, "$") {
			return nil, fmt.Errorf("unexpected redis bulk %q", line)
		}
		sz, _ := strconv.Atoi(strings.TrimSpace(line[1:]))
		b := make([]byte, sz+2)
		if _, err := io.ReadFull(r, b); err != nil {
			return nil, err
		}
		args[i] = string(b[:sz])
	}
	return args, nil
}

func (s *redisStub) connection(conn net.Conn) {
	defer conn.Close()
	r := bufio.NewReader(conn)
	inMulti := false
	var queued [][]string
	for {
		args, err := readRedisCommand(r)
		if err != nil {
			return
		}
		if len(args) == 0 {
			continue
		}
		cmd := strings.ToUpper(args[0])
		var response string
		if inMulti && cmd != "EXEC" {
			queued = append(queued, args)
			_, _ = conn.Write([]byte("+QUEUED\r\n"))
			continue
		}
		s.mu.Lock()
		s.expireValues()
		switch cmd {
		case "AUTH", "CLIENT":
			response = "+OK\r\n"
		case "HELLO":
			response = "%0\r\n"
		case "MULTI":
			inMulti = true
			queued = nil
			response = "+OK\r\n"
		case "EXEC":
			parts := make([]string, 0, len(queued))
			for _, q := range queued {
				switch strings.ToUpper(q[0]) {
				case "INCR":
					if s.setErr {
						parts = append(parts, "-ERR writes disabled\r\n")
					} else {
						s.counts[q[1]]++
						parts = append(parts, fmt.Sprintf(":%d\r\n", s.counts[q[1]]))
					}
				case "EXPIRE":
					parts = append(parts, ":1\r\n")
				}
			}
			response = fmt.Sprintf("*%d\r\n%s", len(parts), strings.Join(parts, ""))
			inMulti = false
			queued = nil
		case "PING":
			response = "+PONG\r\n"
		case "EVAL":
			// The production limiter uses one Lua EVAL for atomic first
			// expiry. Emulate its return value and expiry semantics.
			if s.setErr || s.evalErr {
				response = "-ERR writes disabled\r\n"
			} else if len(args) >= 6 {
				key := args[3]
				s.counts[key]++
				if s.counts[key] == 1 {
					seconds, _ := strconv.Atoi(args[4])
					s.expires[key] = time.Now().Add(time.Duration(seconds) * time.Second)
				}
				limit, _ := strconv.ParseInt(args[5], 10, 64)
				if s.counts[key] <= limit {
					response = ":1\r\n"
				} else {
					response = ":0\r\n"
				}
			} else {
				response = "-ERR bad EVAL\r\n"
			}
		case "SET":
			if s.setErr {
				response = "-ERR writes disabled\r\n"
			} else if len(args) >= 3 {
				_, exists := s.values[args[1]]
				isNX := false
				for _, arg := range args[3:] {
					isNX = isNX || strings.EqualFold(arg, "NX")
				}
				if isNX && exists {
					response = "$-1\r\n"
				} else {
					s.values[args[1]] = args[2]
					for i := 3; i+1 < len(args); i++ {
						if strings.EqualFold(args[i], "PX") {
							ms, err := strconv.Atoi(args[i+1])
							if err == nil {
								s.lastTTL = time.Duration(ms) * time.Millisecond
							} else if duration, parseErr := time.ParseDuration(args[i+1]); parseErr == nil {
								s.lastTTL = duration
							}
							s.expires[args[1]] = time.Now().Add(time.Duration(ms) * time.Millisecond)
						} else if strings.EqualFold(args[i], "EX") {
							seconds, _ := strconv.Atoi(args[i+1])
							s.lastTTL = time.Duration(seconds) * time.Second
							s.expires[args[1]] = time.Now().Add(time.Duration(seconds) * time.Second)
						}
					}
					response = "+OK\r\n"
				}
			} else {
				response = "-ERR bad SET\r\n"
			}
		case "GET":
			if value, ok := s.values[args[1]]; ok {
				response = fmt.Sprintf("$%d\r\n%s\r\n", len(value), value)
			} else {
				response = "$-1\r\n"
			}
		case "GETDEL":
			if s.delErr {
				response = "-ERR deletes disabled\r\n"
			} else if value, ok := s.values[args[1]]; ok {
				delete(s.values, args[1])
				delete(s.expires, args[1])
				response = fmt.Sprintf("$%d\r\n%s\r\n", len(value), value)
			} else {
				response = "$-1\r\n"
			}
		case "DEL":
			if s.delErr {
				response = "-ERR deletes disabled\r\n"
			} else {
				delete(s.values, args[1])
				delete(s.expires, args[1])
				response = ":1\r\n"
			}
		case "SETNX":
			if _, exists := s.values[args[1]]; exists {
				response = ":0\r\n"
			} else {
				s.values[args[1]] = args[2]
				response = ":1\r\n"
			}
		case "INCR":
			if s.setErr {
				response = "-ERR writes disabled\r\n"
			} else {
				s.counts[args[1]]++
				response = fmt.Sprintf(":%d\r\n", s.counts[args[1]])
			}
		case "EXPIRE":
			response = ":1\r\n"
		case "DBSIZE":
			response = fmt.Sprintf(":%d\r\n", len(s.values))
		default:
			response = "-ERR unsupported\r\n"
		}
		s.mu.Unlock()
		_, _ = conn.Write([]byte(response))
	}
}

func (s *redisStub) expireValues() {
	now := time.Now()
	for key, expiry := range s.expires {
		if !expiry.After(now) {
			delete(s.expires, key)
			delete(s.values, key)
			delete(s.counts, key)
		}
	}
}

func (s *redisStub) store(t *testing.T) *RedisStore {
	t.Helper()
	store, err := NewRedisStore("redis://"+s.listener.Addr().String(), "", "synthetic-password")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	return store
}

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

func TestRedisStorePingWriteFailure(t *testing.T) {
	s := newRedisStub(t, true, false)
	if err := s.store(t).Ping(context.Background()); err == nil {
		t.Fatal("write failure reported healthy")
	}
}

func TestRedisStorePingDeleteFailure(t *testing.T) {
	s := newRedisStub(t, false, true)
	if err := s.store(t).Ping(context.Background()); err == nil {
		t.Fatal("delete failure reported healthy")
	}
}

func TestRedisStorePingEvalFailure(t *testing.T) {
	s := newRedisStub(t, false, false)
	s.evalErr = true
	if err := s.store(t).Ping(context.Background()); err == nil {
		t.Fatal("EVAL failure reported healthy")
	}
}

func TestRedisStorePingProbeCleanupAndClaim(t *testing.T) {
	s := newRedisStub(t, false, false)
	store := s.store(t)
	if err := store.Ping(context.Background()); err != nil {
		t.Fatal(err)
	}
	s.mu.Lock()
	if len(s.values) != 0 {
		t.Fatalf("probe key was not cleaned up: %d keys", len(s.values))
	}
	if s.lastTTL < 4*time.Second || s.lastTTL > 6*time.Second {
		t.Fatalf("probe TTL = %s", s.lastTTL)
	}
	s.mu.Unlock()
	ok, err := store.Claim(context.Background(), "claim", time.Second)
	if err != nil || !ok {
		t.Fatalf("first claim = %v, %v", ok, err)
	}
	ok, err = store.Claim(context.Background(), "claim", time.Second)
	if err != nil || ok {
		t.Fatalf("duplicate claim = %v, %v", ok, err)
	}
}

func TestRedisStoreAllowWindow(t *testing.T) {
	s := newRedisStub(t, false, false)
	store := s.store(t)
	for i := int64(1); i <= 2; i++ {
		ok, err := store.Allow(context.Background(), "family", 2, time.Second)
		if err != nil || !ok {
			t.Fatalf("allow %d = %v, %v", i, ok, err)
		}
	}
	ok, err := store.Allow(context.Background(), "family", 2, time.Second)
	if err != nil || ok {
		t.Fatalf("limit = %v, %v", ok, err)
	}
	time.Sleep(1100 * time.Millisecond)
	if ok, err := store.Allow(context.Background(), "family", 2, time.Second); err != nil || !ok {
		t.Fatalf("window did not reset: %v, %v", ok, err)
	}
}

func TestRedisStoreAllowFailure(t *testing.T) {
	s := newRedisStub(t, true, false)
	if ok, err := s.store(t).Allow(context.Background(), "family", 1, time.Minute); err == nil || ok {
		t.Fatalf("allow write failure = %v, %v", ok, err)
	}
}
