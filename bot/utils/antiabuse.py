"""附加用户编号门槛、限速工具与可验证开奖工具。"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field


# --------------------------------------------------------------- account age
def account_age_gate(user_id: int, min_user_id: int) -> bool:
    """附加的用户编号下限；不将其解释为可靠的账号注册年龄。"""
    if min_user_id <= 0:
        return True
    return int(user_id) >= int(min_user_id)


# ------------------------------------------------------------------ rate limit
@dataclass
class IpRateLimiter:
    """Sliding-window budget per client address (in-process, reset on restart).

    Good enough to stop a script hammering the verification page; a multi-worker
    deployment would need a shared store instead.
    """

    per_minute: int = 10
    _hits: OrderedDict[str, list[float]] = field(default_factory=OrderedDict)

    def allow(self, ip: str, now: float | None = None) -> bool:
        if self.per_minute <= 0:
            return True
        now = time.monotonic() if now is None else now
        # Entries are ordered by their last accepted request. Expire idle
        # addresses without scanning or discarding anyone's active budget.
        while self._hits and next(iter(self._hits.values()))[-1] <= now - 60:
            self._hits.popitem(last=False)
        if ip not in self._hits and len(self._hits) >= 4096:
            return False
        window = [t for t in self._hits.get(ip, []) if now - t < 60.0]
        if len(window) >= self.per_minute:
            self._hits[ip] = window
            return False
        window.append(now)
        self._hits[ip] = window
        self._hits.move_to_end(ip)
        return True


# --------------------------------------------------------------- commit-reveal
def make_commit() -> tuple[str, str]:
    """Return (seed, sha256(seed)): publish the hash, keep the seed secret."""
    seed = secrets.token_hex(32)
    return seed, hashlib.sha256(seed.encode()).hexdigest()


def reveal_ok(seed: str, commit: str) -> bool:
    """Check that a revealed seed matches the previously published commit."""
    return hmac.compare_digest(hashlib.sha256(seed.encode()).hexdigest(), commit)


def _keystream(seed: str, counter: int) -> bytes:
    return hashlib.sha256(f"{seed}:{counter}".encode()).digest()


def draw_indices(seed: str, n: int, k: int) -> list[int]:
    """Pick k distinct indices out of n, deterministically.

    Same seed and n always produce the same result, which is what makes a draw
    auditable: publish the seed afterwards and anybody can recompute it.
    """
    if n <= 0 or k <= 0:
        return []
    count = min(k, n)
    # Both representations replay the same partial Fisher-Yates shuffle.
    # With few prizes only positions touched by previous swaps need storage.
    positions = list(range(n)) if count * 4 >= n else None
    swaps: dict[int, int] = {}
    picked = []
    for i in range(count):
        r = int.from_bytes(_keystream(seed, i + 1), "big")
        j = i + r % (n - i)
        if positions is not None:
            positions[i], positions[j] = positions[j], positions[i]
        else:
            value = swaps.get(j, j)
            replacement = swaps.pop(i, i)
            if i != j:
                swaps[j] = replacement
            picked.append(value)
    return positions[:count] if positions is not None else picked
