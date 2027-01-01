"""Pure thread-safe TTL control lease state."""

from __future__ import annotations

import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from collections.abc import Callable
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from winact_mcp.state.recovery_journal import RecoveryEntry, RecoveryJournal

_MAX_LEASE_TTL_MS = 300_000
_MAX_QUEUE_DEPTH = 64
# One checked point can include bounded clipboard waits and native OCR.
_ACTIVITY_SLICE_SECONDS = 30.0
_ACTIVITY_RENEW_BELOW_SECONDS = 24.0
_ACTIVITY_WARNING_MS = 5000


@dataclass(frozen=True, slots=True)
class LeaseActivity:
    """Binds one checked operation to one acquisition, not just its token."""

    input_owner: str
    deadline: float


@dataclass(frozen=True, slots=True)
class _LeaseRequest:
    owner: str
    ttl_ms: int
    target: tuple[int, int]
    expires_at: float


@dataclass(slots=True)
class _PendingRecovery:
    credential: bytes
    operation_id: str
    target: tuple[int, int]
    owner: str
    proof: object | None = None
    prior_credential: bytes | None = None
    durable: RecoveryEntry | None = None
    restored: bool = False


class RecoveryPersistenceError(RuntimeError):
    """The durable barrier could not be updated; do not send input."""


class ControlLeaseExpiredError(RuntimeError):
    """Input operation crossed its lease lifetime; releases remain permitted."""


class ControlLeaseManager:
    """Manage one token-authorized, single-owner control lease."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        token_factory: Callable[[], str] | None = None,
        journal: RecoveryJournal | None = None,
    ) -> None:
        self._lock = threading.RLock()
        # Queue operations do not wait behind an input gesture. When both
        # locks are needed the operation lock always comes first.
        self._queue_lock = threading.Lock()
        self._queue: dict[str, _LeaseRequest] = {}
        self._frame_cutoff = 0.0
        self._legacy_operations = 0
        self._recovery: _PendingRecovery | None = None
        self._clock = clock
        self._token_factory = token_factory or (lambda: secrets.token_hex(16))
        self._lease: dict[str, Any] | None = None
        self._cleanup: Callable[[tuple[str, ...]], bool] | None = None
        self._input_owners: set[str] = set()
        self._timer: threading.Timer | None = None
        self._cleaned = True
        self._closed = False
        self._journal = journal
        if journal is not None:
            entry = journal.load()
            if entry is not None:
                self._recovery = _PendingRecovery(
                    bytes.fromhex(entry.credential), entry.operation_id, entry.target, entry.owner,
                    proof=entry, prior_credential=bytes.fromhex(entry.prior_credential) if entry.prior_credential else None,
                    durable=entry, restored=True,
                )

    def configure_cleanup(self, cleanup: Callable[[tuple[str, ...]], bool]) -> None:
        """Attach runtime cleanup once; pure state-only users create no threads."""
        if self._cleanup is not None:
            return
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

    @contextmanager
    def legacy_operation(self) -> Iterator[bool]:
        """Reserve legacy access across an await without holding a thread lock."""
        with self._lock:
            allowed = self.target() is None
            if allowed:
                self._legacy_operations += 1
        try:
            yield allowed
        finally:
            if allowed:
                with self._lock:
                    self._legacy_operations -= 1

    def target(self) -> tuple[int, int] | None:
        with self._lock:
            if self._lease is not None and (
                self._active(self._lease, self._clock()) or not self._cleaned
            ):
                if target := self._lease.get("target"):
                    return target
            return self._recovery.target if self._recovery is not None else None

    def recovery_pending(self) -> bool:
        with self._lock:
            return self._recovery is not None

    def restored_recovery(self) -> bool:
        with self._lock:
            return self._recovery is not None and self._recovery.restored

    def stage_recovery(self, token: str, operation_id: str, target: tuple[int, int],
                       *, confirmation: str | None = None) -> None:
        """Flush the pickup barrier, or arm destination confirmation before a press."""
        with self._lock:
            if self._journal is None:
                return
            pending = self._recovery
            if pending is None:
                if confirmation is not None or self._lease is None or self._token_error(token, self._clock()):
                    raise RecoveryPersistenceError("recovery_storage_owner_mismatch")
                pending = _PendingRecovery(sha256(token.encode("ascii")).digest(), operation_id,
                                           target, self._lease["owner"])
            elif (pending.restored or not self.recovery_matches(token, operation_id) or target != pending.target
                  or pending.durable is None):
                raise RecoveryPersistenceError("recovery_storage_owner_mismatch")
            from winact_mcp.state.recovery_journal import RecoveryEntry

            entry = pending.durable or RecoveryEntry(
                operation_id=operation_id, target=target, owner=pending.owner, credential=pending.credential.hex(),
                expires_at=self._clock() + 1800,
            )
            if self._clock() >= entry.expires_at:
                raise RecoveryPersistenceError("recovery_storage_expired")
            entry = entry.model_copy(update={"equipment_confirmation": confirmation})
            self._save_recovery(entry)
            pending.durable = entry
            self._recovery = pending

    def recovery_journal_enabled(self) -> bool:
        return self._journal is not None

    def _save_recovery(self, entry: RecoveryEntry) -> None:
        assert self._journal is not None
        try:
            self._journal.save(entry)
        except Exception as exc:
            raise RecoveryPersistenceError("recovery_storage_unavailable") from exc

    def _clear_recovery(self) -> None:
        pending = self._recovery
        if self._journal is not None and pending is not None and pending.durable is not None:
            try:
                self._journal.clear()
            except OSError as exc:
                raise RecoveryPersistenceError("recovery_storage_unavailable") from exc
        self._recovery = None

    def note_pickup(self, token: str, operation_id: str, target: tuple[int, int]) -> None:
        """Remember possible application-level cursor state across lease expiry."""
        with self._lock:
            if (self._recovery is None and self._lease is not None
                    and self._token_matches(self._lease, token)):
                self._recovery = _PendingRecovery(sha256(token.encode("ascii")).digest(),
                                                  operation_id, target, self._lease["owner"])

    def recovery_matches(self, token: str | None, operation_id: str | None) -> bool:
        with self._lock:
            return (self._recovery is not None and self._recovery.operation_id == operation_id
                    and self._recovery_owner(token))

    def transfer_recovery(self, token: str, operation_id: str, *, save: object | None = None) -> object | None:
        with self._lock:
            pending = self._recovery
            if (pending is None or not self.recovery_matches(token, operation_id)
                    or pending.restored and pending.durable is not None and self._clock() >= pending.durable.expires_at):
                return None
            if not self._confirm_rotated_credential(token):
                return None
            if save is not None:
                pending.proof = save
            return pending.proof

    def reacquire_recovery(self, token: str, ttl_ms: int,
                           allowed: Callable[[str, int, tuple[int, int]], bool],
                           idle: Callable[[], bool]) -> dict[str, Any]:
        with self._lock:
            pending = self._recovery
            if (self._closed or pending is None or pending.proof is None or not token.isascii()
                    or pending.durable is not None and self._clock() >= pending.durable.expires_at):
                return {"status": "busy", "reason": "equipment_recovery_unavailable"}
            credential = sha256(token.encode("ascii")).digest()
            active = self._lease
            now = self._clock()
            previous = (pending.prior_credential is not None
                        and secrets.compare_digest(credential, pending.prior_credential))
            if not previous and not self._recovery_owner(token):
                return {"status": "busy", "reason": "equipment_recovery_unavailable"}
            if (active is not None and self._active(active, now) and self._recovery_owner(active["token"])):
                if not allowed(pending.owner, ttl_ms, pending.target):
                    return {"status": "policy_denied", "reason": "policy_denied"}
                if not previous and not self._confirm_rotated_credential(token):
                    return {"status": "busy", "reason": "recovery_storage_unavailable"}
                return {"status": "acquired", "owner": pending.owner, "lease": dict(active),
                        "recovery_operation_id": pending.operation_id}
            if self._active(active, now) or self._legacy_operations:
                return {"status": "busy", "reason": "busy"}
            if not allowed(pending.owner, ttl_ms, pending.target):
                return {"status": "policy_denied", "reason": "policy_denied"}
            if not self._release_input() or not idle():
                return {"status": "busy", "reason": "held_input"}
            token_next = self._token_factory()
            credential_next = sha256(token_next.encode("ascii")).digest()
            previous_next = pending.prior_credential if previous else pending.credential
            if pending.durable is not None:
                durable = pending.durable.model_copy(update={
                    "credential": credential_next.hex(),
                    "prior_credential": previous_next.hex() if previous_next is not None else None,
                })
                try:
                    self._save_recovery(durable)
                except RecoveryPersistenceError:
                    return {"status": "busy", "reason": "recovery_storage_unavailable"}
                pending.durable = durable
            lease = self._grant(pending.owner, ttl_ms, self._clock(), target=pending.target, token=token_next)
            pending.prior_credential = previous_next
            pending.credential = credential_next
            return {"status": "acquired", "owner": pending.owner, "lease": lease,
                    "recovery_operation_id": pending.operation_id}

    def _confirm_rotated_credential(self, token: str | None) -> bool:
        """Retire the reply-retry credential before accepting use of its successor."""
        pending = self._recovery
        if (pending is None or pending.durable is None or pending.prior_credential is None
                or not self._recovery_owner(token)):
            return True
        entry = pending.durable.model_copy(update={"prior_credential": None})
        try:
            self._save_recovery(entry)
        except RecoveryPersistenceError:
            return False
        pending.prior_credential = None
        pending.durable = entry
        return True

    def _recovery_owner(self, token: str | None) -> bool:
        return (self._recovery is not None and isinstance(token, str) and token.isascii()
                and secrets.compare_digest(sha256(token.encode("ascii")).digest(), self._recovery.credential))

    def resolve_pickup(self, token: str, operation_id: str) -> None:
        """Remove the barrier only after a verified placement with empty cursor."""
        with self._lock:
            if self.recovery_matches(token, operation_id):
                pending = self._recovery
                if (pending is not None and pending.restored and pending.durable is not None
                        and self._clock() >= pending.durable.expires_at):
                    raise RecoveryPersistenceError("recovery_storage_expired")
                self._clear_recovery()

    def acknowledge_manual_recovery(self, token: str | None, *, operation_id: str | None = None) -> bool:
        """Record the owner's explicit attestation; never infer an empty cursor."""
        with self._lock:
            pending = self._recovery
            if self._closed or pending is None or operation_id is not None and operation_id != pending.operation_id:
                return False
            now = self._clock()
            prior_attestation = (
                operation_id is not None and pending.durable is not None and now >= pending.durable.expires_at
                and pending.prior_credential is not None and isinstance(token, str) and token.isascii()
                and secrets.compare_digest(sha256(token.encode("ascii")).digest(), pending.prior_credential)
            )
            if not prior_attestation and not self._recovery_owner(token):
                return False
            if pending.restored or prior_attestation:
                if (operation_id is None or self._active(self._lease, now)
                        or self._lease is not None and not self._cleaned):
                    return False
                self._lease = None
            try:
                self._clear_recovery()
            except RecoveryPersistenceError:
                return False
            self.invalidate_frames()
            return True

    def invalidate_frames(self) -> None:
        with self._lock:
            self._frame_cutoff = time.monotonic()

    def frame_error(self, hwnd: int, pid: int, captured_at: float) -> str | None:
        with self._lock:
            target = self.target()
            # A new HWND in the same process needs a new acquisition, not just a fresh frame.
            if target is not None and target != (hwnd, pid):
                return "target_mismatch"
            return "stale_frame" if captured_at <= self._frame_cutoff else None

    def _prune_queue(self, now: float) -> None:
        for token, entry in tuple(self._queue.items()):
            if entry.expires_at <= now:
                del self._queue[token]

    def queue_depth(self) -> int:
        with self._queue_lock:
            self._prune_queue(self._clock())
            return len(self._queue)

    def enqueue(self, *, owner: str, ttl_ms: int, target: tuple[int, int],
                queue_ttl_ms: int) -> dict[str, Any]:
        with self._queue_lock:
            now = self._clock()
            self._prune_queue(now)
            if self._closed:
                return {"status": "busy", "reason": "closed"}
            if len(self._queue) >= _MAX_QUEUE_DEPTH:
                return {"status": "busy", "reason": "queue_full"}
            token = secrets.token_hex(16)
            expiry = now + queue_ttl_ms / 1000
            self._queue[token] = _LeaseRequest(owner, ttl_ms, target, expiry)
            return {"status": "queued", "queue": {"token": token, "expires_at": expiry,
                                                   "position": len(self._queue)}}

    def cancel_request(self, token: str) -> dict[str, Any]:
        with self._queue_lock:
            now = self._clock()
            entry = self._queue.pop(token, None)
            self._prune_queue(now)
            if entry is None or entry.expires_at <= now:
                return {"status": "busy", "reason": "queue_ticket_unavailable"}
            return {"status": "cancelled"}

    def claim_request(self, token: str, allowed: Callable[[str, int, tuple[int, int]], bool],
                      idle: Callable[[], bool]) -> dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            return {"status": "busy", "reason": "busy"}
        try:
            with self._queue_lock:
                now = self._clock()
                self._prune_queue(now)
                entry = self._queue.get(token)
                if entry is None or self._closed:
                    return {"status": "busy", "reason": "queue_ticket_unavailable"}
                if self._recovery is not None:
                    return {"status": "busy", "reason": "manual_recovery_required"}
                if (token != next(iter(self._queue)) or self._active(self._lease, now)
                        or self._legacy_operations):
                    return {"status": "busy", "reason": "busy"}
            if not allowed(entry.owner, entry.ttl_ms, entry.target):
                return {"status": "policy_denied", "reason": "policy_denied"}
            # Leave the ticket cancellable while cleanup runs; commit only
            # if still first. Unleased legacy holds are not ours to release.
            if not self._release_input():
                return {"status": "busy", "reason": "cleanup_incomplete"}
            if not idle():
                return {"status": "busy", "reason": "held_input"}
            with self._queue_lock:
                now = self._clock()
                self._prune_queue(now)
                if self._queue.get(token) is not entry:
                    return {"status": "busy", "reason": "queue_ticket_unavailable"}
                del self._queue[token]
                lease = self._grant(entry.owner, entry.ttl_ms, now, target=entry.target)
                return {"status": "acquired", "owner": entry.owner, "lease": lease}
        finally:
            self._lock.release()

    def _grant(self, owner: str, ttl_ms: int, now: float, *,
               target: tuple[int, int] | None = None, token: str | None = None) -> dict[str, Any]:
        ttl = min(_MAX_LEASE_TTL_MS, max(1, int(ttl_ms)))
        if target is not None or self._lease is not None and "target" in self._lease:
            self.invalidate_frames()
        self._lease = {
            "owner": str(owner or "agent").strip() or "agent",
            "input_owner": secrets.token_hex(16),
            "token": token if token is not None else self._token_factory(),
            "ttl_ms": ttl,
            "created_at": now,
            "expires_at": now + ttl / 1000,
        }
        if target is not None:
            self._lease["target"] = target
        self._input_owners = {self._lease["input_owner"]}
        self._cleaned = False
        self._schedule()
        return dict(self._lease)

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

    def begin_activity(self, token: str) -> LeaseActivity:
        with self._lock:
            now = self._clock()
            if self._closed or self._lease is None or self._token_error(token, now) is not None:
                raise ControlLeaseExpiredError("control_lease_expired")
            return LeaseActivity(self._lease["input_owner"], now + _MAX_LEASE_TTL_MS / 1000)

    def pulse_activity(self, activity: LeaseActivity) -> dict[str, Any]:
        """Only a revalidated operation can renew; never resurrect expired input."""
        with self._lock:
            now = self._clock()
            lease = self._lease
            if (self._closed or lease is None or lease["input_owner"] != activity.input_owner
                    or not self._active(lease, now) or now >= activity.deadline):
                self.check_expiry()
                raise ControlLeaseExpiredError("control_lease_expired")
            before = min(lease["expires_at"], activity.deadline)
            if before - now <= _ACTIVITY_RENEW_BELOW_SECONDS:
                lease["expires_at"] = max(lease["expires_at"], min(now + _ACTIVITY_SLICE_SECONDS, activity.deadline))
            return {"lease_ms": max(0, round((min(lease["expires_at"], activity.deadline) - now) * 1000)),
                    "lease_warning": before - now <= _ACTIVITY_WARNING_MS / 1000}

    def finish_activity(self, activity: LeaseActivity) -> dict[str, Any]:
        """Release our acquisition after success, refusal or cancellation."""
        with self._lock:
            if self._lease is None or self._lease["input_owner"] != activity.input_owner:
                return {"lease_released": False, "lease_release_reason": "lease_changed"}
            outcome = self.release(token=self._lease["token"])
            data = {"lease_released": outcome["released"]}
            return {**data, "lease_release_reason": outcome["reason"]} if outcome["reason"] else data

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
            with self._queue_lock:
                self._closed = True
                self._queue.clear()
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._release_input()
            close = getattr(self._journal, "close", None)
            if callable(close):
                close()

    def _now(self, now: float | None) -> float:
        return self._clock() if now is None else float(now)

    @staticmethod
    def _active(lease: dict[str, Any] | None, now: float) -> bool:
        return lease is not None and float(lease["expires_at"]) > now

    @staticmethod
    def _token_matches(lease: dict[str, Any], token: str | None) -> bool:
        return isinstance(token, str) and token.isascii() and secrets.compare_digest(token, lease["token"])

    def _token_error(self, token: str | None, current: float) -> str | None:
        """Check the current lease while holding the operation lock."""
        if self._lease is None:
            return "missing"
        if not self._active(self._lease, current):
            return "expired"
        return None if self._token_matches(self._lease, token) else "not_owner"

    def current_owner(self) -> str | None:
        """Provide the stored label to policy without copying credentials."""
        with self._lock:
            return self._lease["owner"] if self._lease is not None else None

    def active_generation(self, token: str | None = None) -> str | None:
        """Return the identity of an unexpired lease, optionally authenticating the token."""
        with self._lock:
            lease = self._lease
            if self._closed or lease is None or not self._active(lease, self._clock()):
                return None
            if token is not None and not self._token_matches(lease, token):
                return None
            return str(lease["input_owner"])

    def operation_generation(self) -> str | None:
        """Read one lease identity without waiting behind the operation lock."""
        lease = self._lease
        return str(lease["input_owner"]) if lease is not None and not self._closed else None

    def release_generation(self, *, token: str | None = None, force: bool = False) -> str | None:
        """Advisory identity for cooperative cancellation; release still takes the lock."""
        lease = self._lease
        if self._closed or lease is None:
            return None
        if (force and "target" not in lease) or self._token_matches(lease, token):
            return str(lease["input_owner"])
        return None

    def remaining_ms(self) -> int:
        """Advisory only: never block a reply behind another thread's input operation."""
        lease = self._lease
        if lease is None or self._closed:
            return 0
        remaining = lease["expires_at"] - self._clock()
        return max(1, round(remaining * 1000)) if remaining > 0 else 0

    def status(self, *, now: float | None = None) -> dict[str, Any]:
        """Return private lease status for trusted internal policy code."""
        with self._lock:
            current = self._now(now)
            lease = dict(self._lease) if self._lease else None
            active = not self._closed and self._active(lease, current)
            recovery_pending = self._recovery is not None
        return {
            "active": active,
            "expired": bool(lease) and not active,
            "lease": lease,
            "now": current,
            "recovery_pending": recovery_pending,
        }

    @staticmethod
    def public_lease(lease: dict[str, Any] | None) -> dict[str, Any] | None:
        """Return a lease view that never exposes the authorization token."""
        if lease is None:
            return None
        public = {str(key): value for key, value in lease.items() if str(key) != "token"}
        if target := public.pop("target", None):
            public.update(target_hwnd=target[0], target_pid=target[1])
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
        renew_token: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Acquire, explicitly replace, or renew without transferring ownership."""
        ttl = min(_MAX_LEASE_TTL_MS, max(1, int(ttl_ms)))
        with self._lock:
            current = self._now(now)
            if self._closed:
                return {"acquired": False, "reason": "closed", "now": current}
            if renew_token is not None:
                if force:
                    return {"acquired": False, "reason": "renew_force_conflict", "now": current}
                reason = self._token_error(renew_token, current)
                if reason is None and not self._confirm_rotated_credential(renew_token):
                    reason = "recovery_storage_unavailable"
                if reason is not None:
                    return {"acquired": False, "reason": reason, "now": current}
                # The idle monitor rechecks this deadline under the same lock.
                # Keep the token, held inputs, cleanup state and original creation time.
                assert self._lease is not None
                deadline = current + ttl / 1000.0
                if deadline > self._lease["expires_at"]:
                    self._lease.update(ttl_ms=ttl, expires_at=deadline)
                return {"acquired": False, "renewed": True, "reason": None,
                        "lease": self.public_lease(self._lease), "now": current}
            if self._recovery is not None:
                return {"acquired": False, "reason": "manual_recovery_required", "now": current}
            queue_depth = self.queue_depth()
            if queue_depth or (self._active(self._lease, current) and (
                not force or self.target() is not None
            )):
                return {
                    "acquired": False,
                    "reason": "busy",
                    "lease": dict(self._lease or {}),
                    "queue_depth": queue_depth,
                    "now": current,
                }
            if not self._release_input():
                return {"acquired": False, "reason": "cleanup_incomplete",
                        "lease": dict(self._lease or {}), "now": current}
            # An enqueue overlapping this acquisition joins after the
            # admission check above. Never reject after cleaning up input.
            return {"acquired": True, "reason": None,
                    "lease": self._grant(owner, ttl, current), "now": current}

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
            if (not force or "target" in lease) and not self._token_matches(lease, token):
                return {
                    "released": False,
                    "reason": "not_owner",
                    "lease": lease,
                    "now": current,
                }
            if not self._confirm_rotated_credential(token):
                return {"released": False, "reason": "recovery_storage_unavailable", "lease": lease, "now": current}
            if not self._release_input():
                return {"released": False, "reason": "cleanup_incomplete",
                        "lease": lease, "now": current}
            if "target" in lease:
                self.invalidate_frames()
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
        """Validate the lease; proving receipt of a durable token retires its predecessor."""
        del owner
        with self._lock:
            current = self._now(now)
            if self._closed:
                return {"ok": False, "reason": "closed", "lease": None, "now": current}
            reason = self._token_error(token, current)
            if reason is None and not self._confirm_rotated_credential(token):
                reason = "recovery_storage_unavailable"
            lease = dict(self._lease) if self._lease else None
            return {"ok": reason is None, "reason": reason, "lease": lease, "now": current}


__all__ = ["ControlLeaseManager"]
