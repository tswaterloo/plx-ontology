"""The door's durable state: budget counters, freezes, the global stop, grants and the JWKS
keys' first-seen times. Small items under one string key each.

``debit`` is the one write that matters for safety: in ONE atomic step it checks that every
guard item is absent (the principal is not frozen, the stop is not on) and that every counter
stays within its limit after adding ``n``, and only then adds; otherwise it changes nothing
and says which guard or counter refused. DynamoDB does this with ``TransactWriteItems``
(a ``ConditionCheck`` per guard, an ``Update ... ADD`` with a condition per counter); SQLite
with one ``BEGIN IMMEDIATE`` transaction. So two Lambda instances (or two threads) can never
both slip under a limit.

Counter keys carry their window's bucket (``budget#<who>#10m#<bucket>``), so a new window is a
new item; old ones expire (DynamoDB TTL on ``expires``; SQLite deletes them on read).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from operating.crypto.errors import ProviderError


@dataclass(frozen=True)
class Counter:
    key: str
    n: int
    limit: int
    expires: float


@dataclass(frozen=True)
class Debit:
    ok: bool
    guard: Optional[str] = None      # the guard item that exists (frozen, stopped)
    counter: Optional[str] = None    # the counter that would pass its limit


class StateStore(Protocol):
    def debit(self, counters: Sequence[Counter], guards: Sequence[str]) -> Debit: ...
    def get(self, key: str) -> Optional[dict]: ...
    def put(self, key: str, item: Mapping[str, Any], if_absent: bool = False) -> bool: ...
    def delete(self, keys: Sequence[str]) -> None: ...
    def prefixed(self, prefix: str) -> list[tuple[str, dict]]: ...


class SqliteState:
    """The local state (the box until the Crypto account exists): one SQLite file, 0600."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path, self.clock = Path(path), clock
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.Lock()
        fresh = not self.path.exists()
        self._conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False,
                                     isolation_level=None)
        self._conn.execute("CREATE TABLE IF NOT EXISTS items (k TEXT PRIMARY KEY, "
                           "item TEXT NOT NULL DEFAULT '{}', n INTEGER NOT NULL DEFAULT 0, "
                           "expires REAL)")
        if fresh:
            self.path.chmod(0o600)

    def _live(self, key: str) -> Optional[tuple]:
        row = self._conn.execute("SELECT item, n, expires FROM items WHERE k = ?",
                                 (key,)).fetchone()
        if row is not None and row[2] is not None and row[2] <= self.clock():
            self._conn.execute("DELETE FROM items WHERE k = ?", (key,))
            return None
        return row

    def debit(self, counters: Sequence[Counter], guards: Sequence[str]) -> Debit:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for guard in guards:
                    if self._live(guard) is not None:
                        self._conn.execute("ROLLBACK")
                        return Debit(False, guard=guard)
                for c in counters:
                    row = self._live(c.key)
                    if (row[1] if row else 0) + c.n > c.limit:
                        self._conn.execute("ROLLBACK")
                        return Debit(False, counter=c.key)
                for c in counters:
                    self._conn.execute(
                        "INSERT INTO items (k, n, expires) VALUES (?, ?, ?) ON CONFLICT(k) DO "
                        "UPDATE SET n = n + excluded.n, expires = excluded.expires",
                        (c.key, c.n, c.expires))
                self._conn.execute("COMMIT")
                return Debit(True)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def get(self, key: str) -> Optional[dict]:
        with self._lock:
            row = self._live(key)
        if row is None:
            return None
        return {**json.loads(row[0]), "n": row[1]}

    def put(self, key: str, item: Mapping[str, Any], if_absent: bool = False) -> bool:
        body = json.dumps(dict(item), separators=(",", ":"), sort_keys=True)
        expires = item.get("expires") if isinstance(item.get("expires"), (int, float)) else None
        with self._lock:
            if if_absent:
                self._live(key)   # an expired item is gone first
                cur = self._conn.execute(
                    "INSERT INTO items (k, item, expires) VALUES (?, ?, ?) ON CONFLICT(k) "
                    "DO NOTHING", (key, body, expires))
                return cur.rowcount == 1
            self._conn.execute("INSERT INTO items (k, item, expires) VALUES (?, ?, ?) "
                               "ON CONFLICT(k) DO UPDATE SET item = excluded.item, "
                               "expires = excluded.expires", (key, body, expires))
            return True

    def delete(self, keys: Sequence[str]) -> None:
        with self._lock:
            self._conn.executemany("DELETE FROM items WHERE k = ?", [(k,) for k in keys])

    def prefixed(self, prefix: str) -> list[tuple[str, dict]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT k, item, n, expires FROM items WHERE k >= ? AND k < ? ORDER BY k",
                (prefix, prefix + "￿")).fetchall()
        now = self.clock()
        return [(k, {**json.loads(item), "n": n}) for k, item, n, expires in rows
                if expires is None or expires > now]


class DynamoState:
    """The Crypto account's DynamoDB table (``k`` string hash key; ``item`` the JSON body,
    ``n`` the counter, ``expires`` the TTL attribute). Every read is consistent."""

    def __init__(self, table: str, db: Any, clock: Callable[[], float] = time.time):
        self.table, self.db, self.clock = table, db, clock

    def _ok(self, op: str, payload: Mapping[str, Any]) -> dict:
        status, answer = self.db.call(op, payload)
        if status != 200:
            from operating.record_door.aws import error_type
            raise ProviderError(error_type(answer) or f"HTTP{status}", f"DynamoDB {op} failed")
        return answer

    def debit(self, counters: Sequence[Counter], guards: Sequence[str]) -> Debit:
        for c in counters:
            if c.n > c.limit:
                return Debit(False, counter=c.key)
        items: list[dict] = []
        for guard in guards:
            items.append({"ConditionCheck": {
                "TableName": self.table, "Key": {"k": {"S": guard}},
                "ConditionExpression": "attribute_not_exists(k) OR expires < :now",
                "ExpressionAttributeValues": {":now": {"N": repr(self.clock())}}}})
        for c in counters:
            items.append({"Update": {
                "TableName": self.table, "Key": {"k": {"S": c.key}},
                "UpdateExpression": "ADD n :n SET expires = :e",
                "ConditionExpression": "attribute_not_exists(n) OR n <= :max",
                "ExpressionAttributeValues": {":n": {"N": str(c.n)},
                                              ":max": {"N": str(c.limit - c.n)},
                                              ":e": {"N": str(int(c.expires))}}}})
        status, answer = self.db.call("TransactWriteItems", {"TransactItems": items})
        if status == 200:
            return Debit(True)
        from operating.record_door.aws import error_type
        if error_type(answer) != "TransactionCanceledException":
            raise ProviderError(error_type(answer) or f"HTTP{status}",
                                "DynamoDB TransactWriteItems failed")
        reasons = answer.get("CancellationReasons") or []
        for i, reason in enumerate(reasons):
            if (reason or {}).get("Code") == "ConditionalCheckFailed":
                if i < len(guards):
                    return Debit(False, guard=guards[i])
                return Debit(False, counter=counters[i - len(guards)].key)
        # cancelled for another reason (a conflict between two writers): nothing was written
        raise ProviderError("TransactionConflict", "the debit raced another writer; retry")

    def get(self, key: str) -> Optional[dict]:
        answer = self._ok("GetItem", {"TableName": self.table, "Key": {"k": {"S": key}},
                                      "ConsistentRead": True})
        item = answer.get("Item")
        if not item:
            return None
        expires = float(item.get("expires", {}).get("N", "inf"))
        if expires <= self.clock():
            return None
        body = json.loads(item.get("item", {}).get("S", "{}"))
        return {**body, "n": int(item.get("n", {}).get("N", "0"))}

    def put(self, key: str, item: Mapping[str, Any], if_absent: bool = False) -> bool:
        attrs = {"k": {"S": key},
                 "item": {"S": json.dumps(dict(item), separators=(",", ":"), sort_keys=True)}}
        if isinstance(item.get("expires"), (int, float)):
            attrs["expires"] = {"N": str(int(item["expires"]))}
        payload: dict[str, Any] = {"TableName": self.table, "Item": attrs}
        if if_absent:
            payload["ConditionExpression"] = "attribute_not_exists(k)"
        status, answer = self.db.call("PutItem", payload)
        if status == 200:
            return True
        from operating.record_door.aws import error_type
        if if_absent and error_type(answer) == "ConditionalCheckFailedException":
            return False
        raise ProviderError(error_type(answer) or f"HTTP{status}", "DynamoDB PutItem failed")

    def delete(self, keys: Sequence[str]) -> None:
        for key in keys:
            self._ok("DeleteItem", {"TableName": self.table, "Key": {"k": {"S": key}}})

    def prefixed(self, prefix: str) -> list[tuple[str, dict]]:
        out: list[tuple[str, dict]] = []
        start = None
        now = self.clock()
        while True:
            payload: dict[str, Any] = {
                "TableName": self.table, "ConsistentRead": True,
                "FilterExpression": "begins_with(k, :p)",
                "ExpressionAttributeValues": {":p": {"S": prefix}}}
            if start:
                payload["ExclusiveStartKey"] = start
            answer = self._ok("Scan", payload)
            for item in answer.get("Items") or []:
                if float(item.get("expires", {}).get("N", "inf")) <= now:
                    continue
                body = json.loads(item.get("item", {}).get("S", "{}"))
                out.append((item["k"]["S"], {**body, "n": int(item.get("n", {}).get("N", "0"))}))
            start = answer.get("LastEvaluatedKey")
            if not start:
                return sorted(out)
