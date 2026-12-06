"""Shared state for a service: idempotency records and session locks.

The session log itself already has one store — the append-only JSONL
file — and this module does not replace it. What a multi-instance
deployment still needs is two small pieces of coordination state that
the log cannot provide on its own: an idempotency record (so a client
retry does not become a second answer) and a per-session lock (so two
concurrent requests cannot interleave writes into one session's file).

Both live behind one backend interface with two adapters. The file
adapter is the default and keeps a single-host deployment dependency
free; the Redis adapter exists because two hosts cannot share a lock
directory. The interface is deliberately three methods — `get`,
`put_if_absent` and `lock` — small enough that both adapters are
obviously implementing the same contract.

Locks are advisory and expiring. An owner that dies mid-hold must not
deadlock its successors, so a lock carries a TTL and a waiting request
takes over a stale one; the same honesty means a lock is not a
correctness proof, it is a race reducer. Correctness still comes from
the append-only log.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol
from typing import cast as t_cast


class StateError(RuntimeError):
    """The coordination backend refused or failed.

    `kind` separates a configuration problem (redis missing) from a
    contention outcome (timeout), because the caller's reaction differs:
    one is a deployment fix, the other is a retry.
    """

    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.hint = hint


class StateBackend(Protocol):
    """The four operations coordination state needs."""

    def get(self, key: str) -> str | None: ...

    def put_if_absent(self, key: str, value: str, *, ttl_s: float) -> bool: ...

    def store(self, key: str, value: str, *, ttl_s: float) -> None: ...

    def lock(self, name: str, *, ttl_s: float, wait_s: float) -> Iterator[bool]: ...


class FileStateBackend:
    """One JSON file per key, one lock directory per lock.

    `put_if_absent` uses `O_CREAT | O_EXCL`, the atomic create the
    filesystem gives us; a TTL is written inside the record and honoured
    by readers, so an expired record is treated as absent by the next
    writer too (the stale file is replaced, not appended to). Locks are
    directories created the same way; a holder writes its token inside,
    and a waiter that finds a token older than the TTL takes the lock
    over. Both mechanisms are single-host — that is their documented
    scope.
    """

    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def _key_path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return self._root / "keys" / f"{digest}.json"

    def get(self, key: str) -> str | None:
        path = self._key_path(key)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if float(raw.get("expires_at", 0.0)) <= time.time():
            return None
        return str(raw.get("value", ""))

    def put_if_absent(self, key: str, value: str, *, ttl_s: float) -> bool:
        path = self._key_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = json.dumps(
            {"value": value, "expires_at": time.time() + ttl_s},
            ensure_ascii=False,
        )
        try:
            handle: IO[str] = open(path, "x", encoding="utf-8")
        except FileExistsError:
            if self.get(key) is None:
                # The record expired between the open and this read; the
                # replacement must be atomic or two writers could splice
                # half a JSON each, so write a sibling and rename over.
                tmp = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
                tmp.write_text(record, encoding="utf-8")
                os.replace(tmp, path)
                return True
            return False
        with handle:
            handle.write(record)
        return True

    def store(self, key: str, value: str, *, ttl_s: float) -> None:
        path = self._key_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = json.dumps(
            {"value": value, "expires_at": time.time() + ttl_s},
            ensure_ascii=False,
        )
        tmp = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(record, encoding="utf-8")
        os.replace(tmp, path)

    @contextmanager
    def lock(self, name: str, *, ttl_s: float, wait_s: float) -> Iterator[bool]:
        lock_dir = (
            self._root / "locks" / hashlib.sha256(name.encode("utf-8")).hexdigest()[:32]
        )
        lock_dir.parent.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        deadline = time.monotonic() + wait_s
        acquired = False
        while True:
            try:
                lock_dir.mkdir()
                (lock_dir / "token").write_text(token, encoding="utf-8")
                acquired = True
                break
            except FileExistsError:
                token_path = lock_dir / "token"
                try:
                    age = time.time() - token_path.stat().st_mtime
                except OSError:
                    age = ttl_s + 1.0
                if age > ttl_s:
                    # Stale takeover: an owner that died mid-hold. The
                    # previous directory is renamed aside rather than
                    # removed, so a late writer from the old owner fails
                    # its token check instead of corrupting the new one.
                    side = lock_dir.with_suffix(f".stale-{uuid.uuid4().hex[:8]}")
                    try:
                        os.rename(lock_dir, side)
                    except OSError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    current = (lock_dir / "token").read_text(encoding="utf-8")
                except OSError:
                    current = ""
                if hmac.compare_digest(current, token):
                    shutil.rmtree(lock_dir, ignore_errors=True)


class RedisStateBackend:
    """The same three operations over Redis, for hosts that do not share
    a filesystem. The client is injected; importing `redis` is the
    deployment's choice, not a hidden hard dependency."""

    def __init__(self, client: object, prefix: str = "agentdatum") -> None:
        self._client = client
        self._prefix = prefix

    def _key(self, key: str) -> str:
        return f"{self._prefix}:{key}"

    def get(self, key: str) -> str | None:
        raw = t_cast("bytes | None", self._client.get(self._key(key)))  # type: ignore[attr-defined]
        return raw.decode("utf-8") if raw is not None else None

    def put_if_absent(self, key: str, value: str, *, ttl_s: float) -> bool:
        return bool(
            self._client.set(  # type: ignore[attr-defined]
                self._key(key), value, nx=True, px=max(1, int(ttl_s * 1000))
            )
        )

    def store(self, key: str, value: str, *, ttl_s: float) -> None:
        self._client.set(  # type: ignore[attr-defined]
            self._key(key), value, px=max(1, int(ttl_s * 1000))
        )

    @contextmanager
    def lock(self, name: str, *, ttl_s: float, wait_s: float) -> Iterator[bool]:
        key = self._key(f"lock:{name}")
        token = uuid.uuid4().hex
        deadline = time.monotonic() + wait_s
        acquired = False
        while True:
            if self._client.set(  # type: ignore[attr-defined]
                key, token, nx=True, px=max(1, int(ttl_s * 1000))
            ):
                acquired = True
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        try:
            yield acquired
        finally:
            if acquired:
                # Compare-and-delete: a script because GET and DEL as two
                # calls could delete a successor's lock after our own
                # expired underneath us.
                script = (
                    "if redis.call('get', KEYS[1]) == ARGV[1] "
                    "then return redis.call('del', KEYS[1]) else return 0 end"
                )
                self._client.eval(script, 1, key, token)  # type: ignore[attr-defined]


def build_backend(spec: str, root: Path) -> StateBackend:
    """`file:<path>` or `redis:<url>`. The url form fails at construction
    with a deployment hint rather than at the first request."""
    kind, _, rest = spec.partition(":")
    if kind == "file":
        return FileStateBackend(Path(rest) if rest else root)
    if kind == "redis":
        try:
            import redis  # type: ignore[import-untyped]
        except ImportError as exc:
            raise StateError(
                "redis_unavailable",
                f"redis 适配器需要 redis 客户端库（{rest}）",
                "uv add redis，或改用 file: 后端（单实例部署）",
            ) from exc
        return RedisStateBackend(redis.Redis.from_url(rest))
    raise StateError(
        "unknown_backend",
        f"未登记的状态后端 {kind!r}",
        "state spec 形如 file:/path 或 redis:redis://host:6379/0",
    )


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

# "fresh"    — no record; the caller executes and completes the key
# "replay"   — same fingerprint recorded; return the stored response
# "conflict" — the key was used for a different fingerprint (or the
#              first attempt is still in flight); the stored record is
#              returned so the caller sees what the key actually bought,
#              instead of paying twice
FRESH = "fresh"
REPLAY = "replay"
CONFLICT = "conflict"


@dataclass(frozen=True)
class IdempotencyRecord:
    """What one idempotency key bought. The stored response is the final
    frame of the answered request, so a replay returns the answer the
    first caller saw — not a re-execution that might differ."""

    fingerprint: str
    response: str

    def encode(self) -> str:
        return json.dumps(
            {"fingerprint": self.fingerprint, "response": self.response},
            ensure_ascii=False,
        )

    @classmethod
    def decode(cls, raw: str) -> IdempotencyRecord:
        record = json.loads(raw)
        return cls(str(record["fingerprint"]), str(record["response"]))


class IdempotencyStore:
    """Keyed by principal + client key; compared by request fingerprint.

    A client retry carries the same key and the same body, and must get
    the same answer without re-executing. The same key with a different
    body is a conflict: the caller is told, and shown the original
    response, because silently answering the new body under an old key
    would make the key mean nothing.
    """

    def __init__(self, backend: StateBackend, *, ttl_s: float = 24 * 3600.0) -> None:
        self._backend = backend
        self._ttl_s = ttl_s

    def begin(
        self, principal: str, key: str, fingerprint: str
    ) -> tuple[str, IdempotencyRecord | None]:
        record_key = f"idem:{principal}:{key}"
        raw = self._backend.get(record_key)
        if raw is None:
            self._backend.put_if_absent(
                record_key,
                IdempotencyRecord(fingerprint, "").encode(),
                ttl_s=self._ttl_s,
            )
            return FRESH, None
        record = IdempotencyRecord.decode(raw)
        if record.fingerprint == fingerprint:
            if record.response == "":
                # The first attempt is still in flight (or died); the
                # honest answer for a retry is "not finished yet", which
                # the caller reports as a conflict with no response.
                return CONFLICT, record
            return REPLAY, record
        return CONFLICT, record

    def complete(
        self, principal: str, key: str, fingerprint: str, response: str
    ) -> None:
        record_key = f"idem:{principal}:{key}"
        # Overwrite the in-flight placeholder with the finished record;
        # both adapters write whole records, so a reader never observes
        # half of one.
        self._backend.store(
            record_key,
            IdempotencyRecord(fingerprint, response).encode(),
            ttl_s=self._ttl_s,
        )


def request_fingerprint(*parts: str) -> str:
    """A stable digest of the request body's semantic content."""
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\x1f")
    return digest.hexdigest()[:32]


__all__ = [
    "CONFLICT",
    "FRESH",
    "FileStateBackend",
    "IdempotencyRecord",
    "IdempotencyStore",
    "REPLAY",
    "RedisStateBackend",
    "StateBackend",
    "StateError",
    "build_backend",
    "request_fingerprint",
]
