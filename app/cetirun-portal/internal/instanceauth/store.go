// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package instanceauth

import (
	"context"
	"errors"
	"time"

	"github.com/redis/go-redis/v9"
)

// Store is shared by every Portal replica. Take must atomically consume a value.
// Only hashes of browser credentials are used as keys. Values never hold OIDC tokens.
type Store interface {
	Put(context.Context, string, []byte, time.Duration) error
	PutIfAbsent(context.Context, string, []byte, time.Duration) error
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
	return s.client.Ping(ctx).Err()
}

func (s *RedisStore) Put(ctx context.Context, key string, value []byte, ttl time.Duration) error {
	return s.client.Set(ctx, "cetirun:instanceauth:"+key, value, ttl).Err()
}

func (s *RedisStore) PutIfAbsent(ctx context.Context, key string, value []byte, ttl time.Duration) error {
	return s.client.SetNX(ctx, "cetirun:instanceauth:"+key, value, ttl).Err()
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
