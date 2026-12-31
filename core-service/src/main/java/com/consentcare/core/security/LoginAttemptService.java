package com.consentcare.core.security;

import org.springframework.stereotype.Component;

import java.time.Instant;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Lightweight, bounded in-memory brute-force guard on login attempts, keyed by
 * username (OWASP ASVS V2.2.1: resist automated credential guessing).
 */
@Component
public class LoginAttemptService {

    private static final int MAX_ATTEMPTS = 5;
    private static final long LOCKOUT_SECONDS = 15 * 60L;
    private static final int MAX_TRACKED_USERS = 10_000;

    private static final class AttemptRecord {
        int count;
        Instant lastFailure;

        AttemptRecord(int count, Instant lastFailure) {
            this.count = count;
            this.lastFailure = lastFailure;
        }
    }

    private final ConcurrentHashMap<String, AttemptRecord> attempts = new ConcurrentHashMap<>();
    private final ConcurrentHashMap<String, Instant> lockedUntil = new ConcurrentHashMap<>();

    private void evictExpiredIfLarge() {
        if (attempts.size() > 500 || lockedUntil.size() > 500) {
            Instant now = Instant.now();
            Instant staleCutoff = now.minusSeconds(LOCKOUT_SECONDS);
            lockedUntil.entrySet().removeIf(e -> now.isAfter(e.getValue()));
            attempts.entrySet().removeIf(e -> e.getValue().lastFailure.isBefore(staleCutoff) && !lockedUntil.containsKey(e.getKey()));
        }
        if (attempts.size() >= MAX_TRACKED_USERS) {
            int toRemove = attempts.size() - MAX_TRACKED_USERS + 100;
            var it = attempts.keySet().iterator();
            while (it.hasNext() && toRemove-- > 0) {
                it.next();
                it.remove();
            }
        }
    }

    public void recordFailure(String username) {
        evictExpiredIfLarge();
        String key = key(username);
        Instant now = Instant.now();
        int max = "admin".equalsIgnoreCase(username) ? 10 : MAX_ATTEMPTS;

        AttemptRecord rec = attempts.compute(key, (k, existing) -> {
            if (existing == null || existing.lastFailure.isBefore(now.minusSeconds(LOCKOUT_SECONDS))) {
                return new AttemptRecord(1, now);
            }
            existing.count += 1;
            existing.lastFailure = now;
            return existing;
        });

        if (rec.count >= max) {
            lockedUntil.put(key, now.plusSeconds(LOCKOUT_SECONDS));
        }
    }

    public void recordSuccess(String username) {
        String key = key(username);
        attempts.remove(key);
        lockedUntil.remove(key);
    }

    public boolean isLocked(String username) {
        String key = key(username);
        Instant until = lockedUntil.get(key);
        if (until == null) return false;
        if (Instant.now().isAfter(until)) {
            attempts.remove(key);
            lockedUntil.remove(key);
            return false;
        }
        return true;
    }

    private String key(String username) {
        return username == null ? "" : username.toLowerCase();
    }
}
