"""The data-protection library (operating/crypto) at its boundaries: what a database thief can
and cannot get from the stored bytes, what each key opens, and that readers get everything
back (batch reads, rotation, the vault, the operator door) without per-row key calls."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from operating.crypto import (AccessDenied, AuditError, BlindIndexer, DataClass, DecryptError,
                              DekCache, Envelope, Field, FormatError, KeyNotFound, KeyRing,
                              KeyStateError, MemoryKeyStore, NormalisationError,
                              ProviderDisabled, ProviderError, Unreadable)
from operating.crypto import kms_sender, rotation
from operating.crypto.blind_index import NANP, normalise
from operating.crypto.envelope import HEADER_BYTES, OVERHEAD_BYTES
from operating.crypto.kms import AwsKmsProvider, Credentials, ImdsCredentials, sigv4_headers
from operating.crypto.local import LocalDevProvider
from operating.crypto.operator_door import FileAuditSink, OperatorDoor
from operating.crypto.vault import MemoryVaultStore, TokenNotFound, TokenVault
from operating.tests.crypto_fake_aws import REGION, TEST_CREDS, FakeAws

KEKS = {c: f"{c.value}-kek" for c in DataClass}
MAIL = Field(DataClass.COMMS, "biz.emails", "body", "mbx-0001")
DEV = {"PLX_CRYPTO_LOCAL_DEV": "1"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Counting:
    """A provider wrapper that counts unwraps (each would be one KMS request)."""

    def __init__(self, inner):
        self.inner, self.decrypts = inner, 0

    def generate_data_key(self, kek, ctx):
        return self.inner.generate_data_key(kek, ctx)

    def decrypt(self, kek, wrapped, ctx):
        self.decrypts += 1
        return self.inner.decrypt(kek, wrapped, ctx)

    def reencrypt(self, src, wrapped, ctx, dest):
        return self.inner.reencrypt(src, wrapped, ctx, dest)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, DEV)
        patcher.start()
        self.addCleanup(patcher.stop)
        path = Path(self.tmp.name) / "dev-keys.json"
        LocalDevProvider.create_key_file(path, [*KEKS.values(), "comms-kek-2"])
        self.provider = Counting(LocalDevProvider(path))
        self.clock = Clock()
        self.store = MemoryKeyStore()
        self.ring = self.make_ring()
        self.env = Envelope(self.ring)

    def make_ring(self, **kw):
        return KeyRing(self.store, self.provider, dict(KEKS),
                       DekCache(ttl_seconds=60, max_entries=kw.pop("max_entries", 1000),
                                clock=self.clock), **kw)


class EnvelopeTests(Base):
    def test_round_trip_and_format(self):
        for data in (b"", "Héllo – quoted reply", os.urandom(100_000)):
            blob = self.env.seal(MAIL, "msg-1", data, "2026-11")
            want = data.encode() if isinstance(data, str) else data
            self.assertEqual(self.env.open(MAIL, "msg-1", blob), want)
            self.assertEqual(len(blob), len(want) + OVERHEAD_BYTES)
            if want:
                self.assertNotIn(want[:16], blob)
        self.assertEqual(blob[0], 1)
        self.assertEqual(blob[1], DataClass.COMMS.code)

    def test_open_rows_is_open_many_with_the_same_refusals(self):
        """The batch opener used by the sealed index: same values as open_many for N = 1, 10,
        60, and every case open refuses (other row, field, class, tampered, short) raises."""
        from operating.crypto.envelope import open_rows
        for n in (1, 10, 60):
            keys = [f"idx/vec/{i}" for i in range(n)]
            data = [os.urandom(64) for _ in range(n)]
            blobs = [self.env.seal(MAIL, k, d, "2026-11") for k, d in zip(keys, data)]
            self.assertEqual(open_rows(self.ring, MAIL, keys, blobs), data)
            self.assertEqual(open_rows(self.ring, MAIL, keys, blobs),
                             self.env.open_many(MAIL, zip(keys, blobs)))
        blob = blobs[0]
        bad = bytearray(blob)
        bad[HEADER_BYTES + 3] ^= 1
        refused = [
            (MAIL, ["idx/vec/1"], [blob]),                                        # other row
            (Field(DataClass.COMMS, "biz.emails", "subject", "mbx-0001"), keys[:1], [blob]),
            (Field(DataClass.COMMS, "biz.emails", "body", "mbx-0002"), keys[:1], [blob]),
            (Field(DataClass.IDENTITY, "biz.emails", "body", "mbx-0001"), keys[:1], [blob]),
            (MAIL, keys[:1], [bytes(bad)]),
            (MAIL, keys[:1], [blob[:OVERHEAD_BYTES - 1]]),
            (MAIL, keys[:2], [blob]),
            (MAIL, keys[:2], [blobs[1], blobs[0]]),                               # swapped
        ]
        for fld, ks, bs in refused:
            with self.subTest(fld=fld, ks=ks), self.assertRaises((DecryptError, FormatError)):
                open_rows(self.ring, fld, ks, bs)

    def test_native_batch_opens_what_envelope_opens_and_refuses_the_rest(self):
        """operating.crypto.batch (the sealed index's re-rank rows): every value equals
        open_rows, N = 1/10/60; a tampered, moved or other-key row, another column's or row
        prefix's associated data are refused (the row's index, so the caller raises through
        envelope); another scope's key raises; without the helper it says so (-2)."""
        import numpy as np
        from operating.crypto import batch
        from operating.crypto.envelope import open_rows, parse_header
        if batch.lib() is None:
            self.skipTest("no C compiler or libcrypto 3 here (logged by batch.lib)")
        for n in (1, 10, 60):
            keys = [f"idx/vec/{i}" for i in range(n)]
            data = [os.urandom(64) for _ in range(n)]
            blobs = [self.env.seal(MAIL, k, d, "2026-11") for k, d in zip(keys, data)]
            stride = len(blobs[0])
            path = Path(self.tmp.name) / f"rows{n}"
            path.write_bytes(b"\x00" * 7 + b"".join(blobs))
            fd = os.open(path, os.O_RDONLY)
            self.addCleanup(os.close, fd)
            key = self.ring.read_key(parse_header(blobs[0]).dek_id)
            order = np.array(list(range(n))[::-1], dtype=np.int64)
            offs = 7 + order * stride
            got, bad = batch.open_file_rows(key, MAIL, fd, offs, order, stride, "idx/vec/")
            self.assertEqual(bad, -1)
            self.assertEqual([bytes(r) for r in got],
                             open_rows(self.ring, MAIL, [keys[i] for i in order],
                                       [blobs[i] for i in order]))
        rows = np.arange(n, dtype=np.int64)
        offs = 7 + rows * stride
        self.assertEqual(batch.open_file_rows(key, MAIL, fd, offs, rows, stride, "idx/vex/")[1], 0)
        other_col = Field(DataClass.COMMS, "biz.emails", "subject", "mbx-0001")
        self.assertEqual(batch.open_file_rows(key, other_col, fd, offs, rows, stride,
                                              "idx/vec/")[1], 0)
        swapped = rows.copy()
        swapped[[3, 4]] = swapped[[4, 3]]        # row 3's record read as row 4: refused
        self.assertEqual(batch.open_file_rows(key, MAIL, fd, 7 + swapped * stride, rows, stride,
                                              "idx/vec/")[1], 3)
        raw = bytearray(path.read_bytes())
        raw[7 + 5 * stride + HEADER_BYTES + 2] ^= 1
        other = self.env.seal(Field(DataClass.COMMS, "biz.emails", "body", "mbx-0002"),
                              "idx/vec/9", data[9], "2026-11")
        raw[7 + 9 * stride:7 + 10 * stride] = other
        path.write_bytes(bytes(raw))
        self.assertEqual(batch.open_file_rows(key, MAIL, fd, offs, rows, stride, "idx/vec/")[1], 5)
        self.assertEqual(batch.open_file_rows(key, MAIL, fd, offs[6:], rows[6:], stride,
                                              "idx/vec/")[1], 3)   # row 9: another key
        scoped = self.ring.read_key(parse_header(other).dek_id)
        with self.assertRaises(DecryptError):
            batch.open_file_rows(scoped, MAIL, fd, offs, rows, stride, "idx/vec/")
        with mock.patch.object(batch, "lib", return_value=None):
            self.assertEqual(batch.open_file_rows(key, MAIL, fd, offs, rows, stride,
                                                  "idx/vec/"), (None, -2))

    def test_value_moved_anywhere_else_does_not_open(self):
        blob = self.env.seal(MAIL, "msg-1", b"secret text", "2026-11")
        elsewhere = [
            (MAIL, "msg-2"),                                                      # other row
            (Field(DataClass.COMMS, "biz.emails", "subject", "mbx-0001"), "msg-1"),  # column
            (Field(DataClass.COMMS, "biz.teams", "body", "mbx-0001"), "msg-1"),   # table
            (Field(DataClass.COMMS, "biz.emails", "body", "mbx-0002"), "msg-1"),  # scope
            (Field(DataClass.IDENTITY, "biz.emails", "body", "mbx-0001"), "msg-1"),  # class
        ]
        for fld, row in elsewhere:
            with self.subTest(fld=fld, row=row), self.assertRaises(DecryptError):
                self.env.open(fld, row, blob)

    def test_tampering_fails_closed(self):
        blob = self.env.seal(MAIL, "msg-1", b"x" * 64, "2026-11")
        cases = {0: FormatError, 1: (FormatError, DecryptError), 2: KeyNotFound,
                 HEADER_BYTES - 1: DecryptError, HEADER_BYTES + 3: DecryptError,
                 len(blob) - 1: DecryptError}
        for pos, err in cases.items():
            bad = bytearray(blob)
            bad[pos] ^= 0x01
            with self.subTest(pos=pos), self.assertRaises(err):
                self.env.open(MAIL, "msg-1", bytes(bad))
        for bad in (blob[:OVERHEAD_BYTES - 1], blob + b"\x00", b"", b"plain text"):
            with self.assertRaises((FormatError, DecryptError)):
                self.env.open(MAIL, "msg-1", bad)
        # Swapping in another scope's key id is a key reference change: refused.
        other = self.env.seal(Field(DataClass.COMMS, "biz.emails", "body", "mbx-0002"), "msg-1",
                              b"y", "2026-11")
        swapped = blob[:2] + other[2:18] + blob[18:]
        with self.assertRaises(DecryptError):
            self.env.open(MAIL, "msg-1", swapped)

    def test_access_label_binding(self):
        """v2 binds the row's access label (the door's access_class and handle): any other
        label, or none, does not open; v1 opens only where no label is checked; a header
        flipped between versions, an unknown version and a malformed label are refused."""
        from operating.crypto.envelope import (ENVELOPE_V1, ENVELOPE_V2, AccessLabel, open_rows,
                                               parse_header)
        from operating.crypto.errors import LabelError
        lab = AccessLabel(4, "h-1")
        v2 = self.env.seal(MAIL, "r", "hello", "2026-11", lab)
        v1 = self.env.seal(MAIL, "r", "hello", "2026-11")
        self.assertEqual((v2[0], v1[0], len(v2), len(v1)), (ENVELOPE_V2, ENVELOPE_V1, len(v1), len(v1)))
        self.assertEqual(self.env.open(MAIL, "r", v2, AccessLabel(4, "h-1")), b"hello")
        self.assertEqual(open_rows(self.ring, MAIL, ["r"], [v2], [lab]), [b"hello"])
        self.assertEqual(self.env.open(MAIL, "r", v1), b"hello")
        for other in (AccessLabel(5, "h-1"), AccessLabel(4, "h-2"), AccessLabel(None, "h-1"),
                      AccessLabel(4, None), AccessLabel(None, None), AccessLabel(4, ""),
                      AccessLabel(-4, "h-1")):
            with self.subTest(label=other):
                with self.assertRaises(DecryptError):
                    self.env.open(MAIL, "r", v2, other)
                with self.assertRaises(DecryptError):
                    open_rows(self.ring, MAIL, ["r"], [v2], [other])
        # NULL and "" are different labels; so are a None class and none at all
        nul = self.env.seal(MAIL, "r", "x", "2026-11", AccessLabel(None, None))
        with self.assertRaises(DecryptError):
            self.env.open(MAIL, "r", nul, AccessLabel(None, ""))
        self.assertEqual(self.env.open(MAIL, "r", nul, AccessLabel(None, None)), b"x")
        with self.assertRaises(LabelError):
            self.env.open(MAIL, "r", v2)                         # v2 without its label
        with self.assertRaises(LabelError):
            open_rows(self.ring, MAIL, ["r"], [v2])
        with self.assertRaises(LabelError):
            self.env.open(MAIL, "r", v1, lab)                    # v1 where a label is checked
        with self.assertRaises(LabelError):
            open_rows(self.ring, MAIL, ["r"], [v1], [lab])
        got = self.env.open_many(MAIL, [("r", v1), ("r", v2)], strict=False, labels=[lab, lab])
        self.assertIsInstance(got[0], Unreadable)
        self.assertIsInstance(got[0].error, LabelError)
        self.assertEqual(got[1], b"hello")
        for flip, label in ((bytes([ENVELOPE_V1]) + v2[1:], None),
                            (bytes([ENVELOPE_V2]) + v1[1:], lab)):
            with self.assertRaises(DecryptError):            # a downgrade or upgrade
                self.env.open(MAIL, "r", flip, label)
        with self.assertRaises(FormatError):
            parse_header(bytes([3]) + v2[1:])
        for bad in (AccessLabel(True, "h"), AccessLabel("4", "h"), AccessLabel(4.0, "h"),
                    AccessLabel(4, b"h"), (4, "h")):
            with self.subTest(bad=bad), self.assertRaises(FormatError):
                self.env.seal(MAIL, "r", "x", "2026-11", bad)
        with self.assertRaises(FormatError):
            open_rows(self.ring, MAIL, ["r"], [v2], [AccessLabel("4", "h-1")])
        with self.assertRaises(FormatError):
            open_rows(self.ring, MAIL, ["r", "s"], [v2, v2], [lab])

    def test_nonces_never_repeat(self):
        blobs = [self.env.seal(MAIL, "r", b"same", "2026-11") for _ in range(20_000)]
        nonces = {b[18:30] for b in blobs}
        self.assertEqual(len(nonces), 20_000)
        self.assertEqual(len(set(blobs)), 20_000)

    def test_key_budget_is_enforced(self):
        ring = self.make_ring(budget=3)
        env = Envelope(ring)
        for _ in range(3):
            env.seal(MAIL, "r", b"v", "2026-12")
        with self.assertRaises(KeyStateError):
            env.seal(MAIL, "r", b"v", "2026-12")

    def test_one_key_per_class_scope_period(self):
        a = self.env.seal(MAIL, "r", b"v", "2026-11")
        b = self.env.seal(MAIL, "r", b"v", "2026-12")
        c = self.env.seal(Field(DataClass.COMMS, "biz.emails", "body", "mbx-0002"), "r", b"v", "2026-11")
        d = self.env.seal(MAIL, "r2", b"v", "2026-11")
        self.assertEqual(len({a[2:18], b[2:18], c[2:18]}), 3)
        self.assertEqual(a[2:18], d[2:18])
        for rec in self.store.records():
            self.assertEqual(len(rec.wrapped), 12 + 32 + 16)  # only the wrapped form is stored


class BatchReadTests(Base):
    """A page or an Ask read costs one unwrap per distinct key, never per row."""

    def rows(self, n, scopes=3):
        out = []
        for i in range(n):
            fld = Field(DataClass.COMMS, "biz.emails", "body", f"mbx-{i % scopes}")
            out.append((fld, f"m{i}", self.env.seal(fld, f"m{i}", f"body {i}", f"2026-{i % 2 + 10}")))
        return out

    def test_batch_cardinality_and_unwraps(self):
        for n in (1, 10, 60):
            self.store = MemoryKeyStore()
            self.ring = self.make_ring()
            self.env = Envelope(self.ring)
            rows = self.rows(n)
            self.ring.cache.clear()
            self.provider.decrypts = 0
            got = []
            by_scope: dict[str, list] = {}
            for fld, key, blob in rows:
                by_scope.setdefault(fld.scope, []).append((fld, key, blob))
            for scope_rows in by_scope.values():
                opened = self.env.open_many(scope_rows[0][0], [(k, b) for _, k, b in scope_rows])
                got += list(zip([k for _, k, _ in scope_rows], opened))
            self.assertEqual(sorted(got), sorted((f"m{i}", f"body {i}".encode()) for i in range(n)))
            distinct = len({(f.scope, int(k[1:]) % 2) for f, k, _ in rows})
            self.assertEqual(self.provider.decrypts, distinct, n)
            before = self.ring.cache.stats.hits
            for scope_rows in by_scope.values():
                self.env.open_many(scope_rows[0][0], [(k, b) for _, k, b in scope_rows])
            self.assertEqual(self.provider.decrypts, distinct)  # warm: no unwraps at all
            self.assertEqual(self.ring.cache.stats.hits - before, distinct)

    def test_warm_loads_every_key_so_reads_never_wait(self):
        rows = self.rows(60)
        self.ring.cache.clear()
        self.provider.decrypts = 0
        self.assertEqual(self.ring.warm(DataClass.COMMS), 6)
        self.assertEqual(self.provider.decrypts, 6)
        for fld, key, blob in rows:
            self.env.open(fld, key, blob)
        self.assertEqual(self.provider.decrypts, 6)
        pack = self.ring.session_key_pack([b[2:18] for _, _, b in rows])
        self.assertEqual(len(pack), 6 * 48)

    def test_unreadable_row_is_marked_not_dropped(self):
        rows = [(k, b) for f, k, b in self.rows(10, scopes=1)]
        bad = bytearray(rows[4][1])
        bad[-1] ^= 1
        rows[4] = (rows[4][0], bytes(bad))
        rows[7] = (rows[7][0], b"short")
        out = self.env.open_many(Field(DataClass.COMMS, "biz.emails", "body", "mbx-0"), rows,
                                 strict=False)
        self.assertEqual(len(out), 10)
        self.assertIsInstance(out[4], Unreadable)
        self.assertIsInstance(out[4].error, DecryptError)
        self.assertIsInstance(out[7].error, FormatError)
        self.assertEqual(out[5], b"body 5")
        with self.assertRaises(DecryptError):
            self.env.open_many(Field(DataClass.COMMS, "biz.emails", "body", "mbx-0"), rows[:5])

    def test_cache_ttl_and_size(self):
        blob = self.env.seal(MAIL, "r", b"v", "2026-11")
        self.ring.cache.clear()
        self.provider.decrypts = 0
        self.env.open(MAIL, "r", blob)
        self.env.open(MAIL, "r", blob)
        self.assertEqual(self.provider.decrypts, 1)
        self.clock.now += 61
        self.env.open(MAIL, "r", blob)
        self.assertEqual(self.provider.decrypts, 2)
        self.assertEqual(self.ring.cache.stats.expired, 1)
        small = self.make_ring(max_entries=2)
        env = Envelope(small)
        for i in range(5):
            env.seal(Field(DataClass.COMMS, "t", "c", f"s{i}"), "r", b"v", "p")
        self.assertLessEqual(len(small.cache), 2)
        self.assertGreater(small.cache.stats.evicted, 0)
        with self.assertRaises(TypeError):
            import pickle
            pickle.dumps(small.read_key(blob[2:18]))


class RotationTests(Base):
    def test_rewrap_keeps_data_and_moves_kek(self):
        blobs = [(f"m{i}", self.env.seal(MAIL, f"m{i}", f"t{i}", f"2026-{i % 3 + 1:02d}"))
                 for i in range(12)]
        batches = list(rotation.rewrap_deks(self.ring, DataClass.COMMS, "comms-kek-2", batch_size=2))
        moved = [d for b in batches for d in b.rewrapped]
        self.assertEqual(len(moved), 3)
        self.assertTrue(all(r.kek_id == "comms-kek-2" for r in self.store.records(DataClass.COMMS)))
        again = list(rotation.rewrap_deks(self.ring, DataClass.COMMS, "comms-kek-2"))
        self.assertEqual(sum(b.already_current for b in again), 3)
        self.ring.cache.clear()
        self.provider.inner._keks.pop("comms-kek")  # the old KMS key is gone
        self.assertEqual([self.env.open(MAIL, k, b) for k, b in blobs],
                         [f"t{i}".encode() for i in range(12)])

    def test_reencrypt_then_destroy_old_key(self):
        rows = [(f"m{i}", self.env.seal(MAIL, f"m{i}", f"t{i}", "2026-11"), "2026-11")
                for i in range(60)]
        old = rows[0][1][2:18]
        new_key = self.ring.rotate(DataClass.COMMS, "mbx-0001", "2026-11")
        self.assertNotEqual(new_key.dek_id, old)
        self.assertEqual(self.env.open(MAIL, "m0", rows[0][1]), b"t0")  # decrypt-only still opens
        batches = list(rotation.reencrypt(self.env, MAIL, rows, batch_size=25))
        self.assertEqual([len(b.rows) for b in batches], [25, 25, 10])
        new = dict(r for b in batches for r in b.rows)
        self.assertEqual(sorted(new), sorted(k for k, _, _ in rows))
        self.ring.destroy(old)
        with self.assertRaises(KeyStateError):
            self.env.open(MAIL, "m0", rows[0][1])
        self.assertEqual(self.env.open(MAIL, "m59", new["m59"]), b"t59")
        again = list(rotation.reencrypt(self.env, MAIL, [(k, b, "2026-11") for k, b in new.items()]))
        self.assertEqual(sum(b.already_current for b in again), 60)
        # a label-bound value keeps its binding (sealed again with the row's label); one
        # given without its label is refused, never re-sealed unbound
        from operating.crypto.envelope import AccessLabel
        from operating.crypto.errors import LabelError
        lab = AccessLabel(2, "h")
        bound = self.env.seal(MAIL, "b", "kept", "2026-11", lab)
        self.ring.rotate(DataClass.COMMS, "mbx-0001", "2026-11")
        with self.assertRaises(LabelError):
            list(rotation.reencrypt(self.env, MAIL, [("b", bound, "2026-11")]))
        moved = [r for b in rotation.reencrypt(self.env, MAIL, [("b", bound, "2026-11", lab)])
                 for r in b.rows]
        self.assertEqual(moved[0][1][0], 2)
        self.assertEqual(self.env.open(MAIL, "b", moved[0][1], lab), b"kept")


class BlindIndexTests(Base):
    def setUp(self):
        super().setUp()
        self.idx = BlindIndexer(self.ring.index_root, phone_plan=NANP)

    def test_normalisation(self):
        same = {
            "email": ["Jane.Doe@Example.COM", " <jane.doe@example.com> ", "mailto:JANE.DOE@example.com."],
            "phone": ["+1 (519) 555-0123", "519.555.0123", "1-519-555-0123", "0015195550123"],
            "person_name": ["José  O'Neil", "jose o'neil", "JOSE O'NEIL."],
            "doc_number": ["PO-100 109", "po100109", "PO/100109"],
        }
        for kind, values in same.items():
            self.assertEqual(len({normalise(kind, v, NANP) for v in values}), 1, kind)
        self.assertEqual(normalise("phone", "519-555-0123 ext. 42", NANP), "+15195550123;ext=42")
        self.assertNotEqual(normalise("email", "jane+x@example.com"), normalise("email", "jane@example.com"))
        self.assertNotEqual(normalise("person_name", "Smith John"), normalise("person_name", "John Smith"))
        bad = [("email", "jane"), ("email", "a@b@c.com"), ("email", "a b@c.com"), ("phone", "call me"),
               ("phone", "555-0123"), ("phone", "+12"), ("person_name", " .. "), ("doc_number", "-"),
               ("doc_number", "PO#1;DROP"), ("ssn", "123"), ("email", None)]
        for kind, value in bad:
            with self.subTest(kind=kind, value=value), self.assertRaises(NormalisationError):
                normalise(kind, value, NANP)
        with self.assertRaises(NormalisationError):
            normalise("phone", "519-555-0123", None)  # no plan: never a guessed country

    def test_tokens_are_per_scope_and_kind(self):
        t = self.idx.token
        a = t(DataClass.IDENTITY, "mbx-1", "email", "Jane@Example.com")
        self.assertEqual(a, t(DataClass.IDENTITY, "mbx-1", "email", "jane@example.com"))
        self.assertEqual(len(a), 33)
        self.assertNotEqual(a, t(DataClass.IDENTITY, "mbx-2", "email", "jane@example.com"))
        self.assertNotEqual(a, t(DataClass.COMMS, "mbx-1", "email", "jane@example.com"))
        self.assertNotIn(b"jane", a)
        # The root key is a separate search-class key; another indexer over the same key table
        # gives the same tokens (searchable after restart), a fresh key table does not.
        self.assertEqual(BlindIndexer(self.ring.index_root).token(DataClass.IDENTITY, "mbx-1", "email", "jane@example.com"), a)
        roots = [r for r in self.store.records(DataClass.SEARCH)]
        self.assertEqual([r.kek_id for r in roots], [KEKS[DataClass.SEARCH]])
        other = KeyRing(MemoryKeyStore(), self.provider, dict(KEKS))
        self.assertNotEqual(BlindIndexer(other.index_root).token(DataClass.IDENTITY, "mbx-1", "email", "jane@example.com"), a)


class Reader:
    def __init__(self, reader_id, scopes):
        self.reader_id, self.scopes = reader_id, tuple(scopes)


class VaultTests(Base):
    def setUp(self):
        super().setUp()
        self.vstore = MemoryVaultStore()
        self.vault = TokenVault(self.env, BlindIndexer(self.ring.index_root, NANP), self.vstore,
                                clock=lambda: 1_764_000_000.0)

    def test_round_trip_stable_tokens_and_reader_rule(self):
        tok = self.vault.tokenize("email", "Jane.Doe@Example.com", "org")
        self.assertTrue(tok.startswith("tk_"))
        self.assertNotIn("jane", tok.lower())
        self.assertEqual(self.vault.tokenize("email", "Jane.Doe@Example.com", "org"), tok)
        # one token per written form (a revealed value is exactly what was stored); every
        # form of one address is found through its normal form
        other_form = self.vault.tokenize("email", "jane.doe@example.com ", "org")
        self.assertNotEqual(other_form, tok)
        self.assertEqual(self.vault.lookup("email", "JANE.DOE@example.com", "org"),
                         sorted([tok, other_form]))
        self.assertEqual(self.vault.lookup("email", "nobody@example.com", "org"), [])
        self.assertNotEqual(self.vault.tokenize("email", "Jane.Doe@Example.com", "other"), tok)
        app = Reader("app:vince", {"org"})
        self.assertEqual(self.vault.detokenize(tok, app), "Jane.Doe@Example.com")  # as written
        with self.assertRaises(AccessDenied):
            self.vault.detokenize(tok, Reader("staff:x", {"other"}))
        self.assertEqual([(r, ok) for _, r, ok, _ in self.vstore.access_log],
                         [("app:vince", True), ("staff:x", False)])
        with self.assertRaises(TokenNotFound):
            self.vault.detokenize("tk_unknown", app)
        entry = self.vstore.entries[tok]
        for value in (b"Jane", b"jane", b"Doe"):
            self.assertNotIn(value, entry.sealed + entry.blind)

    def test_batch_cardinality_and_moved_ciphertext(self):
        for n in (1, 10, 60):
            toks = [self.vault.tokenize("phone", f"519-555-{i:04d}", "org") for i in range(n)]
            out = self.vault.detokenize_many(toks, Reader("app", {"org"}))
            self.assertEqual(out, [f"519-555-{i:04d}" for i in range(n)])
        a, b = toks[0], toks[1]
        self.vault.values.clear()   # values opened above are cached; this checks the opening
        self.vstore.entries[b] = replace(self.vstore.entries[b], sealed=self.vstore.entries[a].sealed)
        out = self.vault.detokenize_many([a, b], Reader("app", {"org"}), strict=False)
        self.assertEqual(out[0], "519-555-0000")
        self.assertIsInstance(out[1], Unreadable)

    def test_audit_failure_reveals_nothing(self):
        tok = self.vault.tokenize("person_name", "Jane Doe", "org")
        with mock.patch.object(self.vstore, "record_access", side_effect=OSError("disk full")):
            with self.assertRaises(AuditError):
                self.vault.detokenize(tok, Reader("app", {"org"}))


class ProviderTests(unittest.TestCase):
    def test_sigv4_matches_aws_test_vector(self):
        # aws-sig-v4-test-suite "get-vanilla".
        h = sigv4_headers("GET", "example.amazonaws.com", "/", "", {}, b"",
                          Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"),
                          "us-east-1", "service", "20150830T123600Z")
        self.assertTrue(h["Authorization"].endswith(
            "Signature=5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"))
        self.assertNotIn("EXAMPLEKEY", repr(Credentials("a", "EXAMPLEKEY")))

    def test_sender_refuses_everything_unlisted(self):
        ok = [("POST", "https://kms.ca-central-1.amazonaws.com/"),
              ("PUT", "http://169.254.169.254/latest/api/token"),
              ("GET", "http://169.254.169.254/latest/meta-data/iam/security-credentials/"),
              ("GET", "http://169.254.169.254/latest/meta-data/iam/security-credentials/role")]
        bad = [("GET", "https://kms.ca-central-1.amazonaws.com/"),
               ("POST", "http://kms.ca-central-1.amazonaws.com/"),
               ("POST", "https://kms.ca-central-1.amazonaws.com.evil.com/"),
               ("POST", "https://kms.ca-central-1.amazonaws.com/x"),
               ("POST", "https://kms.ca-central-1.amazonaws.com/?a=1"),
               ("POST", "https://kms.evil/.amazonaws.com/"),
               ("GET", "http://169.254.169.254/latest/user-data"),
               ("GET", "http://169.254.169.254/latest/meta-data/iam/security-credentials/a/b"),
               ("POST", "http://169.254.169.254/latest/api/token"),
               ("POST", "https://graph.microsoft.com/v1.0/users/"),
               ("POST", "http://127.0.0.1:8780/api/ask")]
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(kms_sender.FAKE_AWS_FLAG, None)
            self.assertTrue(all(kms_sender.allowed(m, u) for m, u in ok))
            for m, u in bad:
                self.assertFalse(kms_sender.allowed(m, u), (m, u))
                with self.assertRaises(kms_sender.SenderRefused):
                    kms_sender.send_aws(m, u, {}, None, 1)

    def test_local_dev_provider_needs_its_flag_and_a_private_file(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, DEV):
            path = LocalDevProvider.create_key_file(Path(tmp) / "k.json", ["a"])
            os.environ.pop("PLX_CRYPTO_LOCAL_DEV")
            with self.assertRaises(ProviderDisabled):
                LocalDevProvider(path)
            os.environ["PLX_CRYPTO_LOCAL_DEV"] = "1"
            os.chmod(path, 0o644)
            with self.assertRaises(ProviderDisabled):
                LocalDevProvider(path)

    def test_kms_provider_against_fake_kms_and_imdsv2(self):
        with FakeAws(KEKS.values()) as fake, \
                mock.patch.dict(os.environ, {kms_sender.FAKE_AWS_FLAG: "1"}):
            creds = ImdsCredentials(base_url=fake.base + "latest/")
            provider = AwsKmsProvider(REGION, creds, endpoint=fake.base)
            ring = KeyRing(MemoryKeyStore(), provider, dict(KEKS))
            env = Envelope(ring)
            blobs = [(f"m{i}", env.seal(MAIL, f"m{i}", f"text {i}", "2026-11")) for i in range(10)]
            ring.cache.clear()
            self.assertEqual(env.open_many(MAIL, blobs), [f"text {i}".encode() for i in range(10)])
            self.assertEqual(fake.calls, {"GenerateDataKey": 1, "Decrypt": 1})
            self.assertEqual(fake.imds_puts, 1)  # credentials cached
            rec = next(ring.store.records(DataClass.COMMS))
            with self.assertRaises(ProviderError) as ctx:  # the wrapped DEK under another scope
                provider.decrypt(rec.kek_id, rec.wrapped, {**rec.context, "plx:scope": "mbx-9"})
            self.assertEqual(ctx.exception.code, "InvalidCiphertextException")
            with self.assertRaises(ProviderError) as ctx:  # under another class's key
                provider.decrypt(KEKS[DataClass.IDENTITY], rec.wrapped, rec.context)
            self.assertEqual(ctx.exception.code, "IncorrectKeyException")
            rotated = list(rotation.rewrap_deks(ring, DataClass.COMMS, KEKS[DataClass.BACKUP]))
            self.assertEqual(len(rotated[0].rewrapped), 1)
            ring.cache.clear()
            self.assertEqual(env.open(MAIL, "m3", blobs[3][1]), b"text 3")
            fake.revoked.add(KEKS[DataClass.BACKUP])  # principal removed from the key policy
            ring.cache.clear()
            with self.assertRaises(ProviderError) as ctx:
                env.open(MAIL, "m3", blobs[3][1])
            self.assertEqual(ctx.exception.code, "AccessDeniedException")
            wrong = AwsKmsProvider(REGION, mock.Mock(credentials=lambda: Credentials(
                TEST_CREDS.access_key_id, "wrong-secret", TEST_CREDS.session_token)),
                endpoint=fake.base)
            with self.assertRaises(ProviderError) as ctx:
                wrong.generate_data_key(KEKS[DataClass.COMMS], {"a": "b"})
            self.assertEqual(ctx.exception.code, "InvalidSignatureException")


class OperatorDoorTests(Base):
    def setUp(self):
        super().setUp()
        self.policy = Path(self.tmp.name) / "door.json"
        self.log = Path(self.tmp.name) / "door-audit.jsonl"
        vault = TokenVault(self.env, BlindIndexer(self.ring.index_root), MemoryVaultStore())
        self.tok = vault.tokenize("email", "jane@example.com", "org")
        self.door = OperatorDoor(self.env, self.policy, FileAuditSink(self.log), vault)
        self.rows = [(f"m{i}", self.env.seal(MAIL, f"m{i}", f"private body {i}", "2026-11"))
                     for i in range(3)]

    def test_door_reads_everything_logs_and_revokes_with_one_switch(self):
        with self.assertRaises(AccessDenied):  # off until a policy file turns it on
            self.door.read("claude-code", "debug", MAIL, self.rows)
        self.policy.write_text(json.dumps({"enabled": True, "principals": ["claude-code"]}))
        self.assertEqual(self.door.read("claude-code", "debug ask trace", MAIL, self.rows),
                         [f"private body {i}".encode() for i in range(3)])
        self.assertEqual(self.door.detokenize("claude-code", "check vault", [self.tok]),
                         ["jane@example.com"])
        with self.assertRaises(AccessDenied):
            self.door.read("someone-else", "x", MAIL, self.rows)
        with self.assertRaises(AccessDenied):
            self.door.read("claude-code", " ", MAIL, self.rows)
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([(e["principal"], e["action"], e["n"]) for e in events],
                         [("claude-code", "read", 3), ("claude-code", "detokenize", 1)])
        self.assertEqual(events[0]["rows"], ["m0", "m1", "m2"])
        self.assertNotIn("private", self.log.read_text())
        self.assertNotIn("jane", self.log.read_text())
        self.assertEqual(oct(self.log.stat().st_mode & 0o777), "0o600")
        self.policy.write_text(json.dumps({"enabled": False, "principals": ["claude-code"]}))
        with self.assertRaises(AccessDenied):
            self.door.read("claude-code", "debug", MAIL, self.rows)

    def test_door_audit_failure_reads_nothing(self):
        self.policy.write_text(json.dumps({"enabled": True, "principals": ["claude-code"]}))
        door = OperatorDoor(self.env, self.policy, FileAuditSink(Path(self.tmp.name) / "no" / "x"))
        with self.assertRaises(AuditError):
            door.read("claude-code", "debug", MAIL, self.rows)


if __name__ == "__main__":
    unittest.main()
