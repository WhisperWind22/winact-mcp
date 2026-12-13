"""Pure thread-safe TTL control lease state."""

from __future__ import annotations

import secrets
import threading
import time
from contextlib import contextmanager
from collections.abc import Callable
from collections.abc import Iterator
from typing import Any


class ControlLeaseExpiredError(RuntimeError):
    """Input operation crossed its lease lifetime; releases remain permitted."""


class ControlLeaseManager:
    """Manage one token-authorized, single-owner control lease."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._token_factory = token_factory or (lambda: secrets.token_hex(16))
        self._lease: dict[str, Any] | None = None
        self._cleanup: Callable[[tuple[str, ...]], bool] | None = None
        self._input_owners: set[str] = set()
        self._timer: threading.Timer | None = None
        self._cleaned = True
        self._closed = False

    def configure_cleanup(self, cleanup: Callable[[tuple[str, ...]], bool]) -> None:
        """Attach runtime cleanup once; pure state-only users create no threads."""
        with self._lock:
            if self._cleanup is None:
                self._cleanup = cleanup
                if self._lease is not None:
                    self._cleaned = False
                    self._schedule()

    @contextmanager
    def operation(self) -> Iterator[None]:
        """Serialize input delivery with expiry cleanup and lease handoff."""
        with self._lock:
            yield

    def track_owner(self, owner: str) -> bool:
        """Bind delivered input to the current lease; refuse expired delivery."""
        with self._lock:
            if self._closed:
                return False
            if self._lease is None:
                return True
            if not self._active(self._lease, self._clock()):
                return False
            self._input_owners.add(owner)
            self._cleaned = False
            if self._timer is None:
                self._schedule()
            return True

    def check_expiry(self) -> None:
        """Cooperate with the expiry monitor while an operation owns the lock."""
        with self._lock:
            if self._lease is not None and not self._active(self._lease, self._clock()):
                self._release_input()
                raise ControlLeaseExpiredError("control_lease_expired")

    def _release_input(self) -> bool:
        if self._cleaned or self._cleanup is None:
            return True
        try:
            self._cleaned = bool(self._cleanup(tuple(self._input_owners)))
        except Exception:
            self._cleaned = False
        return self._cleaned

    def _schedule(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._closed or self._lease is None or self._cleanup is None or self._cleaned:
            return
        delay = max(0.05, min(1.0, float(self._lease["expires_at"]) - self._clock()))
        self._timer = threading.Timer(delay, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._lease is not None and not self._active(self._lease, self._clock()):
                self._release_input()
            # Failed releases retain ownership and retry without client traffic.
            self._schedule()

    def close(self) -> None:
        """Cancel idle monitoring and attempt one final input release."""
        with self._lock:
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._release_input()

    def _now(self, now: float | None) -> float:
        return self._clock() if now is None else float(now)

    @staticmethod
    def _active(lease: dict[str, Any] | None, now: float) -> bool:
        return lease is not None and float(lease["expires_at"]) > now

    def status(self, *, now: float | None = None) -> dict[str, Any]:
        """Return private lease status for trusted internal policy code."""
        current = self._now(now)
        with self._lock:
            lease = dict(self._lease) if self._lease else None
        active = self._active(lease, current)
        return {
            "active": active,
            "expired": bool(lease) and not active,
            "lease": lease,
            "now": current,
        }

    @staticmethod
    def public_lease(lease: dict[str, Any] | None) -> dict[str, Any] | None:
        """Return a lease view that never exposes the authorization token."""
        if lease is None:
            return None
        public = {str(key): value for key, value in lease.items() if str(key) != "token"}
        public["token_present"] = bool(lease.get("token"))
        return public

    @classmethod
    def public_status(cls, status: dict[str, Any]) -> dict[str, Any]:
        """Redact the nested lease token from any status/result mapping."""
        public = dict(status)
        public["lease"] = cls.public_lease(public.get("lease"))
        return public

    def acquire(
        self,
        *,
        owner: str,
        ttl_ms: int,
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Acquire or force-replace the current lease."""
        current = self._now(now)
        ttl = max(1, int(ttl_ms))
        owner_name = str(owner or "agent").strip() or "agent"
        with self._lock:
            if self._closed:
                return {"acquired": False, "reason": "closed", "now": current}
            if self._active(self._lease, current) and not force:
                return {
                    "acquired": False,
                    "reason": "busy",
                    "lease": dict(self._lease or {}),
                    "now": current,
                }
            if not self._release_input():
                return {"acquired": False, "reason": "cleanup_incomplete",
                        "lease": dict(self._lease or {}), "now": current}
            self._lease = {
                "owner": owner_name,
                "input_owner": secrets.token_hex(16),
                "token": self._token_factory(),
                "ttl_ms": ttl,
                "created_at": current,
                "expires_at": current + ttl / 1000.0,
            }
            self._input_owners = {str(self._lease["input_owner"])}
            self._cleaned = False
            self._schedule()
            return {
                "acquired": True,
                "reason": None,
                "lease": dict(self._lease),
                "now": current,
            }

    def release(
        self,
        *,
        token: str | None = None,
        owner: str | None = None,
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Release the lease using its token, or an explicit trusted force path."""
        del owner
        current = self._now(now)
        with self._lock:
            if self._lease is None:
                return {"released": False, "reason": "no_active_lease", "now": current}
            lease = dict(self._lease)
            token_ok = token is not None and secrets.compare_digest(
                str(token), str(lease.get("token") or "")
            )
            if not force and not token_ok:
                return {
                    "released": False,
                    "reason": "not_owner",
                    "lease": lease,
                    "now": current,
                }
            if not self._release_input():
                return {"released": False, "reason": "cleanup_incomplete",
                        "lease": lease, "now": current}
            self._lease = None
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            return {"released": True, "reason": None, "lease": lease, "now": current}

    def validate(
        self,
        *,
        token: str | None = None,
        owner: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Validate token ownership and expiry without mutating lease state."""
        del owner
        current = self._now(now)
        with self._lock:
            lease = dict(self._lease) if self._lease else None
        if lease is None:
            return {"ok": False, "reason": "missing", "lease": None, "now": current}
        if not self._active(lease, current):
            return {"ok": False, "reason": "expired", "lease": lease, "now": current}
        token_ok = token is not None and secrets.compare_digest(
            str(token), str(lease.get("token") or "")
        )
        if not token_ok:
            return {"ok": False, "reason": "not_owner", "lease": lease, "now": current}
        return {"ok": True, "reason": None, "lease": lease, "now": current}


__all__ = ["ControlLeaseManager"]
