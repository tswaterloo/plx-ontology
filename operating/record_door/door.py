"""The record door's operations (security plan v4 section 2.4, "Record door").

A request is JSON; an answer is ``{"ok": true, ...}`` or ``{"ok": false, "error": <code>,
"message": ...}``: a refusal is never an empty list. ``caller`` is who called, as the transport
verified it: in AWS the IAM role of the function-URL call (AWS fills it in; nobody can claim
it), locally the configured identity of the process. Person ops come only from a caller the
policy lists in ``api_callers`` and carry the person's Entra token for the door's audience.

Ops
* ``open``: ``token`` (a person) or nothing (a job: the caller is the job), ``items`` (each
  ``{"ref", "table", "column", "row", "label": {"class", "handle"}, "blob"}``: the stored
  ciphertext and the row's label as stored), ``keys`` (the wrapped data-key records the items'
  headers name, from the key table: ``{dek hex: {"kek", "class", "scope", "period",
  "wrapped"}}``), ``purpose``, ``why``. For every item: its column must be one the policy lists
  with the same data class as the envelope and the key record; the policy decides whether the
  person (from the token's roles) or the job may open it; then the budget is debited for the
  permitted count BEFORE any key is unwrapped (frozen or stopped: nothing opens); each value
  opens only bound to the label the caller sent (envelope v2 associated data), so a label the
  caller changed fails (``unreadable``), never opens. Restricted columns refuse here.
* ``open_restricted``: as ``open`` for Restricted (K2) columns only, plus ``grant`` (an id a
  named issuer granted this person, inside its time box). With KMS the data keys are unwrapped
  as the Restricted role assumed for this grant (``grant_id`` session tag) and never cached.
* ``issue_grant`` / ``revoke_grant``: a named issuer's token, ``grantee`` (directory id),
  ``hours`` (at most the policy's), ``reason``.
* ``lift`` (``who``), ``stop`` / ``resume``, ``status``: a lifter's token. Nobody lifts their
  own freeze.

Every op that opens or refuses writes one audit line: who, the op, the table/column counts,
the purpose and ``why`` as a SHA-256 only, never a value.
"""
from __future__ import annotations

import base64
import binascii
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import secrets
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from operating.crypto.classes import DataClass
from operating.crypto.envelope import AccessLabel, Field, open_rows, parse_header
from operating.crypto.errors import CryptoError, ProviderError
from operating.crypto.keys import DataKey, KeyRecord
from operating.crypto_service.audit import why_digest
from operating.crypto_service.tokens import TokenRefused, Validator
from operating.record_door.budgets import Budgets, Refusal
from operating.record_door.policy import Policy
from operating.record_door.state import StateStore

MAX_ITEMS = 100_000           # one request is one page or one Ask read; never a value limit
KEY_TTL_SECONDS = 300.0


@dataclass(frozen=True)
class Actor:
    who: str          # a person's directory id, or a job's name
    kind: str         # "person" or "job"
    name: str
    roles: frozenset = frozenset()
    classes: frozenset = frozenset()   # a job's data classes


class KeyCache:
    """Unwrapped data keys for ``ttl`` seconds, keyed by (key id, the wrapped blob's digest,
    the KEK): a caller that sends another key's wrapped blob under a key id gets that blob's
    own entry, never poisons the real one."""

    def __init__(self, ttl: float = KEY_TTL_SECONDS, clock: Callable[[], float] = time.monotonic):
        self.ttl, self.clock = ttl, clock
        self._keys: dict[tuple, tuple[float, DataKey]] = {}
        self._lock = threading.Lock()
        self.unwraps = 0
        self.hits = 0

    def get(self, slot: tuple) -> Optional[DataKey]:
        with self._lock:
            got = self._keys.get(slot)
            if got is None or got[0] <= self.clock():
                self._keys.pop(slot, None)
                return None
            self.hits += 1
            return got[1]

    def put(self, slot: tuple, key: DataKey) -> None:
        with self._lock:
            if len(self._keys) > 10_000:
                self._keys.clear()
            self._keys[slot] = (self.clock() + self.ttl, key)


class _Resolved:
    """What ``envelope.open_rows`` asks of a key ring: the data key of an id."""

    def __init__(self, keys: Mapping[bytes, DataKey]):
        self._keys = keys

    def read_key(self, dek_id: bytes) -> DataKey:
        key = self._keys.get(dek_id)
        if key is None:
            raise CryptoError("no data key for this envelope")
        return key


class Door:
    def __init__(self, *, policy: Policy, validator: Optional[Validator], provider: Any,
                 state: StateStore, budgets: Budgets, audit: Callable[[Mapping[str, Any]], None],
                 restricted_provider: Optional[Callable[[Mapping[str, Any]], Any]] = None,
                 clock: Callable[[], float] = time.time, cache: Optional[KeyCache] = None,
                 trust_sessions: bool = False, keks: Optional[Sequence[str]] = None):
        self.policy, self.validator, self.provider = policy, validator, provider
        # LOCAL MODE ONLY (until the door's Entra app exists; never in Lambda: ``handler``
        # builds the door with False): the API's verified session {oid, roles} is taken from
        # an ``api_callers`` caller in place of a token. Residual, stated: locally the API
        # process decides who the person is (as the v2 service's ``session_identity``).
        self.trust_sessions = bool(trust_sessions)
        # the KEKs a key record may name (the door's own K1/K2 or interim keys); a record
        # naming any other key is ``foreign_key``, never sent to KMS. None: the provider's own
        # check only (the tests' fakes)
        self.keks = None if keks is None else frozenset(keks)
        self.state, self.budgets, self.audit = state, budgets, audit
        self.restricted_provider = restricted_provider
        self.clock = clock
        self.cache = cache or KeyCache()

    # -- who -------------------------------------------------------------------------------
    def _person(self, req: Mapping[str, Any], caller: str) -> Actor:
        if caller not in self.policy.api_callers:
            raise Refusal("not_allowed", "person reads come only from the Workbench API")
        if req.get("token") is None and self.trust_sessions:
            session = req.get("session")
            oid = session.get("oid") if isinstance(session, Mapping) else None
            roles = session.get("roles") if isinstance(session, Mapping) else None
            if not isinstance(oid, str) or not oid.strip() or not isinstance(roles, list) \
                    or not all(isinstance(r, str) for r in roles):
                self.audit({"event": "refused", "caller": caller, "reason": "session:shape"})
                raise Refusal("token_refused", "no token and no well-formed session")
            return Actor(oid, "person", str(session.get("name") or ""), frozenset(roles))
        if self.validator is None:
            raise Refusal("not_configured", "no Entra configuration: person reads are off")
        try:
            p = self.validator.validate(req.get("token"))
        except TokenRefused as error:
            self.audit({"event": "refused", "caller": caller, "reason": f"token:{error.reason}"})
            raise Refusal("token_refused", error.reason) from None
        return Actor(p.oid, "person", p.name, frozenset(getattr(p, "roles", ())))

    def _actor(self, req: Mapping[str, Any], caller: str) -> Actor:
        if req.get("token") is not None or (self.trust_sessions and "session" in req):
            return self._person(req, caller)
        job = self.policy.jobs.get(caller)
        if job is None:
            raise Refusal("not_allowed", "not a person's call and not a named job")
        return Actor(job.name, "job", job.name, classes=job.classes)

    def _lifter(self, req: Mapping[str, Any], caller: str) -> Actor:
        actor = self._person(req, caller)
        if actor.who not in self.policy.lifters:
            raise Refusal("not_a_lifter", "only a named lifter may do this")
        return actor

    def _may(self, actor: Actor, label: AccessLabel, data_class: DataClass) -> bool:
        if actor.kind == "job":
            return data_class.value in actor.classes
        return self.policy.person_may_open(actor.who, actor.roles, label)

    # -- parsing ---------------------------------------------------------------------------
    @staticmethod
    def _b64(text: Any, what: str) -> bytes:
        try:
            return base64.b64decode(str(text), validate=True)
        except (binascii.Error, ValueError):
            raise Refusal("bad_request", f"{what} is not base64") from None

    def _records(self, req: Mapping[str, Any]) -> dict[bytes, KeyRecord]:
        raw = req.get("keys")
        if not isinstance(raw, Mapping):
            raise Refusal("bad_request", "keys is an object of key records")
        out: dict[bytes, KeyRecord] = {}
        for dek_hex, rec in raw.items():
            try:
                dek_id = bytes.fromhex(str(dek_hex))
                out[dek_id] = KeyRecord(dek_id, DataClass(rec["class"]), str(rec["scope"]),
                                        str(rec["period"]), str(rec["kek"]),
                                        self._b64(rec["wrapped"], "a wrapped key"))
            except (KeyError, TypeError, ValueError):
                raise Refusal("bad_request", "a key record is not {kek, class, scope, period, "
                                             "wrapped}") from None
        return out

    @staticmethod
    def _label(raw: Any) -> AccessLabel:
        if not isinstance(raw, Mapping):
            raise Refusal("bad_request", "an item's label is {class, handle}")
        ac, handle = raw.get("class"), raw.get("handle")
        if ac is not None and (isinstance(ac, bool) or not isinstance(ac, int)):
            raise Refusal("bad_request", "a label's class is an integer or null")
        if handle is not None and not isinstance(handle, str):
            raise Refusal("bad_request", "a label's handle is text or null")
        return AccessLabel(ac, handle)

    # -- opening ---------------------------------------------------------------------------
    def _unwrap(self, records: Sequence[KeyRecord], provider: Any, cache: bool
                ) -> tuple[dict[bytes, DataKey], dict[bytes, str]]:
        keys: dict[bytes, DataKey] = {}
        failed: dict[bytes, str] = {}
        for rec in records:
            slot = (rec.dek_id, hashlib.sha256(rec.wrapped).digest(), rec.kek_id)
            got = self.cache.get(slot) if cache else None
            if got is None:
                try:
                    plaintext = provider.decrypt(rec.kek_id, rec.wrapped, rec.context)
                except (CryptoError, ProviderError) as error:
                    failed[rec.dek_id] = type(error).__name__
                    continue
                got = DataKey(rec, plaintext)
                self.cache.unwraps += 1
                if cache:
                    self.cache.put(slot, got)
            keys[rec.dek_id] = got
        return keys, failed

    def _open(self, req: Mapping[str, Any], caller: str, restricted: bool) -> dict[str, Any]:
        actor = self._actor(req, caller)
        items = req.get("items")
        if not isinstance(items, list) or not items:
            raise Refusal("bad_request", "items is a non-empty list")
        if len(items) > MAX_ITEMS:
            raise Refusal("bad_request", f"split a read of more than {MAX_ITEMS} values into "
                                         "several requests")
        grant = None
        if restricted:
            if actor.kind != "person":
                raise Refusal("not_allowed", "Restricted values open only for a person")
            grant = self._grant(req.get("grant"), actor)
        records = self._records(req)
        unreadable: dict[str, str] = {}
        withheld: list[str] = []
        allowed: list[tuple] = []   # (ref, table, column, row, label, blob, class, record)
        seen_refs: set = set()
        for raw in items:
            if not isinstance(raw, Mapping):
                raise Refusal("bad_request", "an item is an object")
            ref = str(raw.get("ref") or "")
            if not ref or ref in seen_refs:
                raise Refusal("bad_request", "every item has its own ref")
            seen_refs.add(ref)
            table, column, row = (str(raw.get(k) or "") for k in ("table", "column", "row"))
            label = self._label(raw.get("label"))
            data_class = self.policy.column_class(table, column)
            if data_class is None:
                unreadable[ref] = "unknown_column"
                continue
            if (data_class == DataClass.RESTRICTED) != restricted:
                unreadable[ref] = "restricted_needs_grant" if not restricted else "not_restricted"
                continue
            blob = self._b64(raw.get("blob"), "a blob")
            try:
                header = parse_header(blob)
            except CryptoError as error:
                unreadable[ref] = type(error).__name__
                continue
            record = records.get(header.dek_id)
            if header.data_class != data_class:
                unreadable[ref] = "class_mismatch"
            elif record is None:
                unreadable[ref] = "no_key_record"
            elif record.data_class != data_class:
                unreadable[ref] = "class_mismatch"
            elif self.keks is not None and record.kek_id not in self.keks:
                unreadable[ref] = "foreign_key"
            elif not self._may(actor, label, data_class):
                withheld.append(ref)
            else:
                allowed.append((ref, table, column, row, label, blob, data_class, record))
        budget = self.budgets.spend(actor.who, actor.kind, len(allowed))
        provider = self.provider if grant is None else self._restricted(grant)
        needed = {a[7].dek_id: a[7] for a in allowed}
        keys, failed_keys = self._unwrap(list(needed.values()), provider, cache=grant is None)
        values: dict[str, str] = {}
        groups: dict[tuple, list[tuple]] = defaultdict(list)
        for a in allowed:
            if a[7].dek_id in failed_keys:
                unreadable[a[0]] = failed_keys[a[7].dek_id]
                continue
            groups[(a[1], a[2], a[6], a[7].scope)].append(a)
        ring = _Resolved(keys)
        for (table, column, data_class, scope), group in groups.items():
            field = Field(data_class, table, column, scope)
            for a in group:
                try:
                    plain = open_rows(ring, field, [a[3]], [a[5]], [a[4]])[0]
                except CryptoError as error:
                    unreadable[a[0]] = type(error).__name__
                    continue
                values[a[0]] = base64.b64encode(plain).decode("ascii")
        counts: dict[str, int] = defaultdict(int)
        for a in allowed:
            if a[0] in values:
                counts[f"{a[1]}.{a[2]}"] += 1
        self.audit({"event": "open_restricted" if restricted else "open", "caller": caller,
                    "who": actor.who, "name": actor.name, "kind": actor.kind,
                    "opened": dict(counts), "withheld": len(withheld),
                    "unreadable": len(unreadable), "purpose": str(req.get("purpose") or ""),
                    "why_sha256": why_digest(req.get("why")),
                    **({"grant": grant["grant_id"]} if grant else {})})
        return {"ok": True, "values": values, "withheld": withheld, "unreadable": unreadable,
                "budget": budget}

    def _grant(self, grant_id: Any, actor: Actor) -> dict[str, Any]:
        if not isinstance(grant_id, str) or not grant_id.startswith("g_"):
            raise Refusal("no_grant", "Restricted values need a grant")
        grant = self.state.get(f"grant#{grant_id}")
        now = self.clock()
        if grant is None:
            raise Refusal("no_grant", "no such grant, or revoked or expired")
        if grant.get("grantee") != actor.who:
            raise Refusal("no_grant", "the grant is another person's")
        if not float(grant.get("not_before", 0)) <= now < float(grant.get("expires", 0)):
            raise Refusal("no_grant", "the grant is outside its time box")
        return {**grant, "grant_id": grant_id}

    def _restricted(self, grant: Mapping[str, Any]) -> Any:
        if self.restricted_provider is None:
            raise Refusal("not_configured", "Restricted reads are not configured")
        return self.restricted_provider(grant)

    # -- ops -------------------------------------------------------------------------------
    def open(self, req: Mapping[str, Any], caller: str) -> dict[str, Any]:
        return self._open(req, caller, restricted=False)

    def open_restricted(self, req: Mapping[str, Any], caller: str) -> dict[str, Any]:
        return self._open(req, caller, restricted=True)

    def issue_grant(self, req: Mapping[str, Any], caller: str) -> dict[str, Any]:
        issuer = self._person(req, caller)
        if issuer.who not in self.policy.grant_issuers:
            raise Refusal("grant_refused", "only a named issuer may grant Restricted access")
        grantee = str(req.get("grantee") or "")
        reason = str(req.get("reason") or "")
        try:
            hours = float(req.get("hours") or 0)
        except (TypeError, ValueError):
            hours = 0.0
        if not grantee or not reason.strip():
            raise Refusal("grant_refused", "a grant needs a grantee and a reason")
        if not 0 < hours <= self.policy.grant_max_hours:
            raise Refusal("grant_refused", f"a grant lasts more than 0 and at most "
                                           f"{self.policy.grant_max_hours:g} h")
        now = self.clock()
        grant_id = "g_" + secrets.token_hex(12)
        item = {"grantee": grantee, "issuer": issuer.who,
                "issuer_name": self.policy.grant_issuers[issuer.who],
                "class": DataClass.RESTRICTED.value, "not_before": now,
                "expires": now + hours * 3600, "reason_sha256": why_digest(reason)}
        self.state.put(f"grant#{grant_id}", item, if_absent=True)
        self.audit({"event": "grant", "caller": caller, "who": issuer.who,
                    "grantee": grantee, "grant": grant_id, "hours": hours})
        return {"ok": True, "grant": grant_id, "expires": item["expires"]}

    def revoke_grant(self, req: Mapping[str, Any], caller: str) -> dict[str, Any]:
        issuer = self._person(req, caller)
        if issuer.who not in self.policy.grant_issuers:
            raise Refusal("grant_refused", "only a named issuer may revoke")
        grant_id = str(req.get("grant") or "")
        self.state.delete([f"grant#{grant_id}"])
        self.audit({"event": "revoke", "caller": caller, "who": issuer.who, "grant": grant_id})
        return {"ok": True}

    def lift(self, req: Mapping[str, Any], caller: str) -> dict[str, Any]:
        lifter = self._lifter(req, caller)
        got = self.budgets.lift(str(req.get("who") or ""), lifter.who,
                                self.policy.lifters[lifter.who], str(req.get("why") or ""))
        self.audit({"event": "lift", "caller": caller, "who": lifter.who,
                    "lifted": got["lifted"], "why_sha256": why_digest(req.get("why"))})
        return {"ok": True, **got}

    def stop(self, req: Mapping[str, Any], caller: str) -> dict[str, Any]:
        lifter = self._lifter(req, caller)
        changed = self.budgets.stop(self.policy.lifters[lifter.who], str(req.get("why") or ""))
        self.audit({"event": "stop", "caller": caller, "who": lifter.who, "changed": changed})
        return {"ok": True, "stopped": True}

    def resume(self, req: Mapping[str, Any], caller: str) -> dict[str, Any]:
        lifter = self._lifter(req, caller)
        changed = self.budgets.resume(self.policy.lifters[lifter.who])
        self.audit({"event": "resume", "caller": caller, "who": lifter.who, "changed": changed})
        return {"ok": True, "stopped": False}

    def status(self, req: Mapping[str, Any], caller: str) -> dict[str, Any]:
        self._lifter(req, caller)
        return {"ok": True, **self.budgets.status(),
                "keys": {"unwraps": self.cache.unwraps, "hits": self.cache.hits}}

    OPS = ("open", "open_restricted", "issue_grant", "revoke_grant", "lift", "stop", "resume",
           "status")

    def handle(self, req: Any, caller: str) -> dict[str, Any]:
        op = req.get("op") if isinstance(req, Mapping) else None
        if op not in self.OPS:
            return {"ok": False, "error": "unknown_op", "message": "not an op of the door"}
        try:
            return getattr(self, op)(req, caller)
        except Refusal as error:
            if error.code in ("frozen", "stopped", "no_budget"):
                self.audit({"event": "refused", "caller": caller, "op": op,
                            "reason": error.code})
            return {"ok": False, "error": error.code, "message": error.message}
        except (CryptoError, ProviderError) as error:
            self.audit({"event": "failed", "caller": caller, "op": op,
                        "error": type(error).__name__})
            return {"ok": False, "error": type(error).__name__,
                    "message": "the door could not answer (logged)"}
