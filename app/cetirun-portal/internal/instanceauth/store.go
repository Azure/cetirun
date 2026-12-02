// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package instanceauth

import (
	"context"
	"errors"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"
)

// Store is shared by every Portal replica. Take must atomically consume a value.
// Only hashes of browser credentials are used as keys. Values never hold OIDC tokens.
type Store interface {
	Put(context.Context, string, []byte, time.Duration) error
	PutIfAbsent(context.Context, string, []byte, time.Duration) error
	// Claim atomically reserves a short-lived key. A false result means the
	// key was already claimed and must never be reused.
	Claim(context.Context, string, time.Duration) (bool, error)
	Allow(context.Context, string, int64, time.Duration) (bool, error)
	Get(context.Context, string) ([]byte, error)
	Take(context.Context, string) ([]byte, error)
	Delete(context.Context, string) error
}

var ErrMissing = errors.New("instance session record is unavailable")

type RedisStore struct{ client *redis.Client }

// NewRedisStore deliberately does not share OAuth2 Proxy's session encoding or keys.
// Password is supplied separately so configuration URLs need not contain secrets.
func NewRedisStore(address, username, password string) (*RedisStore, error) {
	options, err := redis.ParseURL(address)
	if err != nil || password == "" {
		return nil, errors.New("instance session store requires a Redis URL and password")
	}
	if options.Password != "" || options.Username != "" {
		return nil, errors.New("instance session credentials must be configured separately")
	}
	options.Username, options.Password = username, password
	options.DialTimeout, options.ReadTimeout, options.WriteTimeout = 2*time.Second, 2*time.Second, 2*time.Second
	// Do not retry writes with uncertain outcomes, especially GETDEL.
	options.MaxRetries = -1
	options.ContextTimeoutEnabled = true
	return &RedisStore{client: redis.NewClient(options)}, nil
}

func (s *RedisStore) Close() error { return s.client.Close() }

func (s *RedisStore) Ping(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	if err := s.client.Ping(ctx).Err(); err != nil {
		return err
	}
	// PING only proves that a connection can issue reads. Readiness must also
	// detect noeviction/read-only/ACL failures that would break session writes.
	key := "health:" + strconv.FormatInt(time.Now().UnixNano(), 10)
	if err := s.client.Set(ctx, "cetirun:instanceauth:"+key, "1", 5*time.Second).Err(); err != nil {
		return err
	}
	if value, err := s.Get(ctx, key); err != nil || string(value) != "1" {
		if err != nil {
			return err
		}
		return errors.New("session store probe returned an unexpected value")
	}
	value, err := s.Take(ctx, key)
	if err != nil || string(value) != "1" {
		if err != nil {
			return err
		}
		return errors.New("session store probe could not consume its value")
	}
	claimKey := "health-claim:" + strconv.FormatInt(time.Now().UnixNano(), 10)
	claimed, err := s.Claim(ctx, claimKey, 5*time.Second)
	if err != nil || !claimed {
		if err != nil {
			return err
		}
		return errors.New("session store probe could not claim its value")
	}
	if err := s.Delete(ctx, claimKey); err != nil {
		return err
	}
	limitKey := "health-limit:" + strconv.FormatInt(time.Now().UnixNano(), 10)
	allowed, err := s.Allow(ctx, limitKey, 1, 5*time.Second)
	if err != nil || !allowed {
		if err != nil {
			return err
		}
		return errors.New("session store probe limiter failed")
	}
	return s.Delete(ctx, "limit:"+limitKey)
}

func (s *RedisStore) Put(ctx context.Context, key string, value []byte, ttl time.Duration) error {
	return s.client.Set(ctx, "cetirun:instanceauth:"+key, value, ttl).Err()
}

func (s *RedisStore) PutIfAbsent(ctx context.Context, key string, value []byte, ttl time.Duration) error {
	return s.client.SetNX(ctx, "cetirun:instanceauth:"+key, value, ttl).Err()
}

func (s *RedisStore) Claim(ctx context.Context, key string, ttl time.Duration) (bool, error) {
	return s.client.SetNX(ctx, "cetirun:instanceauth:"+key, "1", ttl).Result()
}

// Allow applies a fixed-window limit using an atomic Redis Lua script.
func (s *RedisStore) Allow(ctx context.Context, key string, limit int64, window time.Duration) (bool, error) {
	// Set the expiry before incrementing. Redis does not roll back commands
	// already executed when a later Lua command fails (for example an ACL
	// denial), so INCR followed by EXPIRE could leave an unbounded key.
	const script = `redis.call('SET', KEYS[1], 0, 'EX', ARGV[1], 'NX'); local count = redis.call('INCR', KEYS[1]); if count <= tonumber(ARGV[2]) then return 1 else return 0 end`
	result, err := s.client.Eval(ctx, script, []string{"cetirun:instanceauth:limit:" + key}, int64(window/time.Second), limit).Int64()
	if err != nil {
		return false, err
	}
	return result == 1, nil
}

func redisValue(value []byte, err error) ([]byte, error) {
	if errors.Is(err, redis.Nil) {
		return nil, ErrMissing
	}
	return value, err
}

func (s *RedisStore) Get(ctx context.Context, key string) ([]byte, error) {
	return redisValue(s.client.Get(ctx, "cetirun:instanceauth:"+key).Bytes())
}

func (s *RedisStore) Take(ctx context.Context, key string) ([]byte, error) {
	return redisValue(s.client.GetDel(ctx, "cetirun:instanceauth:"+key).Bytes())
}

func (s *RedisStore) Delete(ctx context.Context, key string) error {
	return s.client.Del(ctx, "cetirun:instanceauth:"+key).Err()
}
