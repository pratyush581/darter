//! Kernel primitives: sharded token-bucket rate limiter, bounded
//! idempotency store, bounded LRU cache store, single-flight claims.
//!
//! All stores are **per-process**: with `workers=N` each worker owns its
//! own buckets/entries, so effective limits multiply by N and an
//! idempotency key replayed to a different worker re-executes. A hard
//! global guarantee needs a shared store (Redis/DB) behind the same
//! interface; these types are the in-process implementation.
//!
//! Time is passed in as monotonic seconds (`now`) so behaviour is
//! deterministic under test; callers supply `Instant`-elapsed seconds.
//! Every store is bounded: key churn (spoofed IPs / API keys /
//! idempotency keys) evicts instead of growing without limit.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;

/// FNV-1a: cheap, deterministic shard selection (not a security hash;
/// keys that are secrets should be hashed by the caller first).
fn shard_of(key: &str, shards: usize) -> usize {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for byte in key.as_bytes() {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    (hash % shards as u64) as usize
}

// ---------------------------------------------------------------------------
// Token bucket
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Decision {
    pub allowed: bool,
    /// Whole tokens left after this decision.
    pub remaining: u64,
    /// Seconds until at least `cost` tokens are available (0 if allowed).
    pub retry_after: f64,
    /// Seconds until the bucket is full again.
    pub reset_after: f64,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct RateLimitMetrics {
    pub allowed: u64,
    pub rejected: u64,
    pub evicted: u64,
    pub keys: usize,
}

struct Bucket {
    tokens: f64,
    seen: f64,
}

/// Sharded token buckets: `capacity` is the burst size, tokens refill
/// continuously at `refill_per_sec`. Sharding keeps lock contention off
/// the hot path when many handler threads check different keys.
pub struct TokenBucketLimiter {
    capacity: f64,
    refill_per_sec: f64,
    max_keys_per_shard: usize,
    shards: Vec<Mutex<HashMap<String, Bucket>>>,
    allowed: AtomicU64,
    rejected: AtomicU64,
    evicted: AtomicU64,
}

impl TokenBucketLimiter {
    pub fn new(capacity: f64, refill_per_sec: f64, max_keys: usize, shards: usize) -> Self {
        assert!(capacity >= 1.0, "capacity must be >= 1");
        assert!(refill_per_sec > 0.0, "refill_per_sec must be > 0");
        let shards = shards.max(1);
        TokenBucketLimiter {
            capacity,
            refill_per_sec,
            max_keys_per_shard: max_keys.max(shards).div_ceil(shards),
            shards: (0..shards).map(|_| Mutex::new(HashMap::new())).collect(),
            allowed: AtomicU64::new(0),
            rejected: AtomicU64::new(0),
            evicted: AtomicU64::new(0),
        }
    }

    pub fn capacity(&self) -> f64 {
        self.capacity
    }

    pub fn refill_per_sec(&self) -> f64 {
        self.refill_per_sec
    }

    fn refilled(&self, bucket: &Bucket, now: f64) -> f64 {
        (bucket.tokens + (now - bucket.seen).max(0.0) * self.refill_per_sec).min(self.capacity)
    }

    /// Try to spend `cost` tokens for `key` at monotonic time `now`.
    /// A cost above capacity can never be satisfied: it is rejected
    /// with `retry_after` for a full bucket (callers should not do this).
    pub fn try_acquire_at(&self, key: &str, cost: f64, now: f64) -> Decision {
        let cost = cost.max(0.0);
        let shard = &self.shards[shard_of(key, self.shards.len())];
        let mut map = shard.lock().unwrap();
        if !map.contains_key(key) && map.len() >= self.max_keys_per_shard {
            self.evict_one(&mut map, now);
        }
        let bucket = map.entry(key.to_string()).or_insert(Bucket {
            tokens: self.capacity,
            seen: now,
        });
        let tokens = self.refilled(bucket, now);
        bucket.seen = now;
        if tokens >= cost {
            bucket.tokens = tokens - cost;
            self.allowed.fetch_add(1, Ordering::Relaxed);
            Decision {
                allowed: true,
                remaining: bucket.tokens.floor() as u64,
                retry_after: 0.0,
                reset_after: (self.capacity - bucket.tokens) / self.refill_per_sec,
            }
        } else {
            bucket.tokens = tokens;
            self.rejected.fetch_add(1, Ordering::Relaxed);
            Decision {
                allowed: false,
                remaining: tokens.floor() as u64,
                retry_after: (cost.min(self.capacity) - tokens) / self.refill_per_sec,
                reset_after: (self.capacity - tokens) / self.refill_per_sec,
            }
        }
    }

    /// Evict one entry to make room: a full (idle-refilled) bucket is
    /// free to drop — recreating it later is indistinguishable — else
    /// the least-recently-seen bucket goes.
    fn evict_one(&self, map: &mut HashMap<String, Bucket>, now: f64) {
        let victim = map
            .iter()
            .find(|(_, bucket)| self.refilled(bucket, now) >= self.capacity)
            .map(|(key, _)| key.clone())
            .or_else(|| {
                map.iter()
                    .min_by(|a, b| a.1.seen.partial_cmp(&b.1.seen).unwrap())
                    .map(|(key, _)| key.clone())
            });
        if let Some(victim) = victim {
            map.remove(&victim);
            self.evicted.fetch_add(1, Ordering::Relaxed);
        }
    }

    pub fn metrics(&self) -> RateLimitMetrics {
        RateLimitMetrics {
            allowed: self.allowed.load(Ordering::Relaxed),
            rejected: self.rejected.load(Ordering::Relaxed),
            evicted: self.evicted.load(Ordering::Relaxed),
            keys: self.shards.iter().map(|s| s.lock().unwrap().len()).sum(),
        }
    }

    pub fn len(&self) -> usize {
        self.metrics().keys
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

// ---------------------------------------------------------------------------
// Idempotency store
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StoredResponse {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BeginOutcome {
    /// Caller owns the key and must execute, then complete/abort.
    Leader,
    /// A previous execution finished; replay this response.
    Replay(StoredResponse),
    /// Another execution with the same fingerprint is in flight.
    InFlight,
    /// Key was already used with a different request fingerprint.
    Mismatch,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct IdempotencyMetrics {
    pub leader: u64,
    pub replayed: u64,
    pub in_flight: u64,
    pub mismatch: u64,
    pub stored: u64,
    pub not_stored: u64,
    pub expired: u64,
    pub evicted: u64,
    pub entries: usize,
}

enum IdemState {
    InFlight { since: f64 },
    Complete { response: StoredResponse, expires: f64 },
}

struct IdemEntry {
    fingerprint: String,
    state: IdemState,
    /// Insertion order, for oldest-first eviction.
    seq: u64,
}

/// Bounded idempotency store. Completed responses expire after `ttl`
/// seconds; in-flight claims expire after `in_flight_ttl` (a crashed
/// leader must not wedge the key forever). At capacity, expired then
/// oldest completed entries are evicted; in-flight entries are never
/// evicted early — if the store is full of them, `begin` still admits
/// the new leader (bounded by concurrent requests, not by key churn,
/// because each leader must finish or expire).
pub struct IdempotencyStore {
    ttl: f64,
    in_flight_ttl: f64,
    max_entries: usize,
    max_body_bytes: usize,
    inner: Mutex<HashMap<String, IdemEntry>>,
    seq: AtomicU64,
    leader: AtomicU64,
    replayed: AtomicU64,
    in_flight: AtomicU64,
    mismatch: AtomicU64,
    stored: AtomicU64,
    not_stored: AtomicU64,
    expired: AtomicU64,
    evicted: AtomicU64,
}

impl IdempotencyStore {
    pub fn new(ttl: f64, in_flight_ttl: f64, max_entries: usize, max_body_bytes: usize) -> Self {
        assert!(ttl > 0.0 && in_flight_ttl > 0.0 && max_entries >= 1);
        IdempotencyStore {
            ttl,
            in_flight_ttl,
            max_entries,
            max_body_bytes,
            inner: Mutex::new(HashMap::new()),
            seq: AtomicU64::new(0),
            leader: AtomicU64::new(0),
            replayed: AtomicU64::new(0),
            in_flight: AtomicU64::new(0),
            mismatch: AtomicU64::new(0),
            stored: AtomicU64::new(0),
            not_stored: AtomicU64::new(0),
            expired: AtomicU64::new(0),
            evicted: AtomicU64::new(0),
        }
    }

    fn is_expired(&self, entry: &IdemEntry, now: f64) -> bool {
        match entry.state {
            IdemState::InFlight { since } => now - since >= self.in_flight_ttl,
            IdemState::Complete { expires, .. } => now >= expires,
        }
    }

    pub fn begin_at(&self, key: &str, fingerprint: &str, now: f64) -> BeginOutcome {
        let mut map = self.inner.lock().unwrap();
        if let Some(entry) = map.get(key) {
            if self.is_expired(entry, now) {
                map.remove(key);
                self.expired.fetch_add(1, Ordering::Relaxed);
            } else if entry.fingerprint != fingerprint {
                self.mismatch.fetch_add(1, Ordering::Relaxed);
                return BeginOutcome::Mismatch;
            } else {
                return match &entry.state {
                    IdemState::InFlight { .. } => {
                        self.in_flight.fetch_add(1, Ordering::Relaxed);
                        BeginOutcome::InFlight
                    }
                    IdemState::Complete { response, .. } => {
                        self.replayed.fetch_add(1, Ordering::Relaxed);
                        BeginOutcome::Replay(response.clone())
                    }
                };
            }
        }
        if map.len() >= self.max_entries {
            self.make_room(&mut map, now);
        }
        let seq = self.seq.fetch_add(1, Ordering::Relaxed);
        map.insert(
            key.to_string(),
            IdemEntry {
                fingerprint: fingerprint.to_string(),
                state: IdemState::InFlight { since: now },
                seq,
            },
        );
        self.leader.fetch_add(1, Ordering::Relaxed);
        BeginOutcome::Leader
    }

    fn make_room(&self, map: &mut HashMap<String, IdemEntry>, now: f64) {
        let expired: Vec<String> = map
            .iter()
            .filter(|(_, entry)| self.is_expired(entry, now))
            .map(|(key, _)| key.clone())
            .collect();
        for key in expired {
            map.remove(&key);
            self.expired.fetch_add(1, Ordering::Relaxed);
        }
        while map.len() >= self.max_entries {
            let victim = map
                .iter()
                .filter(|(_, entry)| matches!(entry.state, IdemState::Complete { .. }))
                .min_by_key(|(_, entry)| entry.seq)
                .map(|(key, _)| key.clone());
            match victim {
                Some(key) => {
                    map.remove(&key);
                    self.evicted.fetch_add(1, Ordering::Relaxed);
                }
                // All in-flight: admit anyway (see type docs).
                None => break,
            }
        }
    }

    /// Store the leader's response for replay. Returns false (and
    /// drops the claim, so a retry re-executes) when the body exceeds
    /// the bound or the claim is no longer ours.
    pub fn complete_at(
        &self,
        key: &str,
        fingerprint: &str,
        response: StoredResponse,
        now: f64,
    ) -> bool {
        let mut map = self.inner.lock().unwrap();
        let ours = matches!(
            map.get(key),
            Some(entry) if entry.fingerprint == fingerprint
                && matches!(entry.state, IdemState::InFlight { .. })
        );
        if !ours || response.body.len() > self.max_body_bytes {
            if ours {
                map.remove(key);
            }
            self.not_stored.fetch_add(1, Ordering::Relaxed);
            return false;
        }
        let seq = self.seq.fetch_add(1, Ordering::Relaxed);
        map.insert(
            key.to_string(),
            IdemEntry {
                fingerprint: fingerprint.to_string(),
                state: IdemState::Complete {
                    response,
                    expires: now + self.ttl,
                },
                seq,
            },
        );
        self.stored.fetch_add(1, Ordering::Relaxed);
        true
    }

    /// Release an in-flight claim without storing (handler raised, or
    /// response was streaming/5xx): a retry may execute again.
    pub fn abort(&self, key: &str, fingerprint: &str) {
        let mut map = self.inner.lock().unwrap();
        let ours = matches!(
            map.get(key),
            Some(entry) if entry.fingerprint == fingerprint
                && matches!(entry.state, IdemState::InFlight { .. })
        );
        if ours {
            map.remove(key);
        }
    }

    pub fn metrics(&self) -> IdempotencyMetrics {
        IdempotencyMetrics {
            leader: self.leader.load(Ordering::Relaxed),
            replayed: self.replayed.load(Ordering::Relaxed),
            in_flight: self.in_flight.load(Ordering::Relaxed),
            mismatch: self.mismatch.load(Ordering::Relaxed),
            stored: self.stored.load(Ordering::Relaxed),
            not_stored: self.not_stored.load(Ordering::Relaxed),
            expired: self.expired.load(Ordering::Relaxed),
            evicted: self.evicted.load(Ordering::Relaxed),
            entries: self.inner.lock().unwrap().len(),
        }
    }
}

// ---------------------------------------------------------------------------
// LRU cache store + single-flight claims
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq)]
pub enum CacheLookup<V> {
    Fresh { value: V, age: f64, remaining: f64 },
    /// Past TTL but inside the stale-while-revalidate window.
    Stale { value: V, age: f64 },
    Miss,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct CacheMetrics {
    pub hits: u64,
    pub stale_hits: u64,
    pub misses: u64,
    pub puts: u64,
    pub evicted: u64,
    pub expired: u64,
    pub entries: usize,
}

struct CacheEntry<V> {
    value: V,
    stored_at: f64,
    ttl: f64,
    swr: f64,
    last_access: u64,
}

/// Bounded LRU with per-entry TTL and stale-while-revalidate window.
/// Eviction scans for the least-recently-accessed entry: O(n) on put
/// at capacity only, which keeps the hit path a single hash lookup.
pub struct LruCache<V> {
    max_entries: usize,
    inner: Mutex<HashMap<String, CacheEntry<V>>>,
    seq: AtomicU64,
    hits: AtomicU64,
    stale_hits: AtomicU64,
    misses: AtomicU64,
    puts: AtomicU64,
    evicted: AtomicU64,
    expired: AtomicU64,
}

impl<V: Clone> LruCache<V> {
    pub fn new(max_entries: usize) -> Self {
        assert!(max_entries >= 1);
        LruCache {
            max_entries,
            inner: Mutex::new(HashMap::new()),
            seq: AtomicU64::new(0),
            hits: AtomicU64::new(0),
            stale_hits: AtomicU64::new(0),
            misses: AtomicU64::new(0),
            puts: AtomicU64::new(0),
            evicted: AtomicU64::new(0),
            expired: AtomicU64::new(0),
        }
    }

    pub fn get_at(&self, key: &str, now: f64) -> CacheLookup<V> {
        let mut map = self.inner.lock().unwrap();
        let Some(entry) = map.get_mut(key) else {
            self.misses.fetch_add(1, Ordering::Relaxed);
            return CacheLookup::Miss;
        };
        let age = (now - entry.stored_at).max(0.0);
        if age < entry.ttl {
            entry.last_access = self.seq.fetch_add(1, Ordering::Relaxed);
            self.hits.fetch_add(1, Ordering::Relaxed);
            CacheLookup::Fresh {
                value: entry.value.clone(),
                age,
                remaining: entry.ttl - age,
            }
        } else if age < entry.ttl + entry.swr {
            entry.last_access = self.seq.fetch_add(1, Ordering::Relaxed);
            self.stale_hits.fetch_add(1, Ordering::Relaxed);
            CacheLookup::Stale {
                value: entry.value.clone(),
                age,
            }
        } else {
            map.remove(key);
            self.expired.fetch_add(1, Ordering::Relaxed);
            self.misses.fetch_add(1, Ordering::Relaxed);
            CacheLookup::Miss
        }
    }

    pub fn put_at(&self, key: &str, value: V, ttl: f64, swr: f64, now: f64) {
        let mut map = self.inner.lock().unwrap();
        if !map.contains_key(key) && map.len() >= self.max_entries {
            if let Some(victim) = map
                .iter()
                .min_by_key(|(_, entry)| entry.last_access)
                .map(|(key, _)| key.clone())
            {
                map.remove(&victim);
                self.evicted.fetch_add(1, Ordering::Relaxed);
            }
        }
        let access = self.seq.fetch_add(1, Ordering::Relaxed);
        map.insert(
            key.to_string(),
            CacheEntry {
                value,
                stored_at: now,
                ttl,
                swr,
                last_access: access,
            },
        );
        self.puts.fetch_add(1, Ordering::Relaxed);
    }

    pub fn invalidate(&self, key: &str) -> bool {
        self.inner.lock().unwrap().remove(key).is_some()
    }

    pub fn clear(&self) {
        self.inner.lock().unwrap().clear();
    }

    pub fn metrics(&self) -> CacheMetrics {
        CacheMetrics {
            hits: self.hits.load(Ordering::Relaxed),
            stale_hits: self.stale_hits.load(Ordering::Relaxed),
            misses: self.misses.load(Ordering::Relaxed),
            puts: self.puts.load(Ordering::Relaxed),
            evicted: self.evicted.load(Ordering::Relaxed),
            expired: self.expired.load(Ordering::Relaxed),
            entries: self.inner.lock().unwrap().len(),
        }
    }
}

/// Single-flight claim registry: exactly one leader per key executes;
/// followers wait (coordination of the wait itself is the caller's,
/// e.g. an asyncio Event per key in Python).
#[derive(Default)]
pub struct FlightRegistry {
    inner: Mutex<std::collections::HashSet<String>>,
}

impl FlightRegistry {
    pub fn new() -> Self {
        FlightRegistry::default()
    }

    /// True if the caller became the leader for `key`.
    pub fn try_claim(&self, key: &str) -> bool {
        self.inner.lock().unwrap().insert(key.to_string())
    }

    pub fn release(&self, key: &str) {
        self.inner.lock().unwrap().remove(key);
    }

    pub fn in_flight(&self) -> usize {
        self.inner.lock().unwrap().len()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    #[test]
    fn bucket_burst_refill_and_retry_after() {
        let limiter = TokenBucketLimiter::new(3.0, 1.0, 100, 4);
        for remaining in [2, 1, 0] {
            let d = limiter.try_acquire_at("k", 1.0, 0.0);
            assert!(d.allowed && d.remaining == remaining);
        }
        let d = limiter.try_acquire_at("k", 1.0, 0.0);
        assert!(!d.allowed && (d.retry_after - 1.0).abs() < 1e-9);
        // Half a token is not a token.
        assert!(!limiter.try_acquire_at("k", 1.0, 0.5).allowed);
        assert!(limiter.try_acquire_at("k", 1.0, 1.0).allowed);
        // Refill caps at capacity (burst), never above.
        let d = limiter.try_acquire_at("k", 3.0, 100.0);
        assert!(d.allowed && d.remaining == 0);
        assert_eq!(limiter.metrics().allowed, 5);
        assert_eq!(limiter.metrics().rejected, 2);
    }

    #[test]
    fn bucket_keys_are_independent_and_bounded() {
        let limiter = TokenBucketLimiter::new(1.0, 0.001, 16, 4);
        assert!(limiter.try_acquire_at("a", 1.0, 0.0).allowed);
        assert!(limiter.try_acquire_at("b", 1.0, 0.0).allowed);
        for i in 0..1000 {
            limiter.try_acquire_at(&format!("churn-{i}"), 1.0, 0.0);
        }
        assert!(limiter.len() <= 16, "len={}", limiter.len());
        assert!(limiter.metrics().evicted > 0);
    }

    #[test]
    fn bucket_concurrent_spend_never_overshoots() {
        let limiter = Arc::new(TokenBucketLimiter::new(100.0, 0.0001, 100, 16));
        let mut handles = Vec::new();
        for _ in 0..10 {
            let limiter = Arc::clone(&limiter);
            handles.push(std::thread::spawn(move || {
                (0..50)
                    .filter(|_| limiter.try_acquire_at("hot", 1.0, 0.0).allowed)
                    .count()
            }));
        }
        let total: usize = handles.into_iter().map(|h| h.join().unwrap()).sum();
        assert_eq!(total, 100);
    }

    fn stored(body: &[u8]) -> StoredResponse {
        StoredResponse {
            status: 201,
            headers: vec![("content-type".into(), "application/json".into())],
            body: body.to_vec(),
        }
    }

    #[test]
    fn idempotency_lifecycle() {
        let store = IdempotencyStore::new(60.0, 10.0, 100, 1024);
        assert_eq!(store.begin_at("k", "fp1", 0.0), BeginOutcome::Leader);
        assert_eq!(store.begin_at("k", "fp1", 1.0), BeginOutcome::InFlight);
        assert_eq!(store.begin_at("k", "fp2", 1.0), BeginOutcome::Mismatch);
        assert!(store.complete_at("k", "fp1", stored(b"{}"), 2.0));
        assert_eq!(
            store.begin_at("k", "fp1", 3.0),
            BeginOutcome::Replay(stored(b"{}"))
        );
        assert_eq!(store.begin_at("k", "fp2", 3.0), BeginOutcome::Mismatch);
        // After TTL the key is reusable, even with a new fingerprint.
        assert_eq!(store.begin_at("k", "fp2", 100.0), BeginOutcome::Leader);
        store.abort("k", "fp2");
        assert_eq!(store.begin_at("k", "fp3", 101.0), BeginOutcome::Leader);
    }

    #[test]
    fn idempotency_bounds_and_oversize() {
        let store = IdempotencyStore::new(60.0, 10.0, 2, 4);
        assert_eq!(store.begin_at("a", "f", 0.0), BeginOutcome::Leader);
        // Oversize body: not stored, claim dropped, retry re-executes.
        assert!(!store.complete_at("a", "f", stored(b"12345"), 0.0));
        assert_eq!(store.begin_at("a", "f", 0.0), BeginOutcome::Leader);
        assert!(store.complete_at("a", "f", stored(b"ok"), 0.0));
        assert_eq!(store.begin_at("b", "f", 0.0), BeginOutcome::Leader);
        assert!(store.complete_at("b", "f", stored(b"ok"), 0.0));
        // Third key evicts the oldest completed entry.
        assert_eq!(store.begin_at("c", "f", 0.0), BeginOutcome::Leader);
        assert_eq!(store.begin_at("a", "f", 0.0), BeginOutcome::Leader);
        assert!(store.metrics().evicted >= 1);
        // Stale in-flight claim expires instead of wedging the key.
        let store = IdempotencyStore::new(60.0, 10.0, 100, 1024);
        assert_eq!(store.begin_at("x", "f", 0.0), BeginOutcome::Leader);
        assert_eq!(store.begin_at("x", "f", 11.0), BeginOutcome::Leader);
    }

    #[test]
    fn cache_fresh_stale_expired_and_lru() {
        let cache: LruCache<Vec<u8>> = LruCache::new(2);
        assert_eq!(cache.get_at("k", 0.0), CacheLookup::Miss);
        cache.put_at("k", b"v".to_vec(), 10.0, 5.0, 0.0);
        assert!(matches!(
            cache.get_at("k", 5.0),
            CacheLookup::Fresh { remaining, .. } if (remaining - 5.0).abs() < 1e-9
        ));
        assert!(matches!(cache.get_at("k", 12.0), CacheLookup::Stale { .. }));
        assert_eq!(cache.get_at("k", 16.0), CacheLookup::Miss);
        cache.put_at("a", b"1".to_vec(), 100.0, 0.0, 20.0);
        cache.put_at("b", b"2".to_vec(), 100.0, 0.0, 20.0);
        let _ = cache.get_at("a", 21.0); // a is now most-recently used
        cache.put_at("c", b"3".to_vec(), 100.0, 0.0, 21.0);
        assert_eq!(cache.get_at("b", 22.0), CacheLookup::Miss);
        assert!(matches!(cache.get_at("a", 22.0), CacheLookup::Fresh { .. }));
        assert_eq!(cache.metrics().entries, 2);
    }

    #[test]
    fn flights_single_leader() {
        let flights = FlightRegistry::new();
        assert!(flights.try_claim("k"));
        assert!(!flights.try_claim("k"));
        flights.release("k");
        assert!(flights.try_claim("k"));
        assert_eq!(flights.in_flight(), 1);
    }
}
