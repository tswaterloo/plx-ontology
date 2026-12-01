"""The identity vault and tokenisation at their boundaries: the switch (off is byte for byte
today, an unknown value or an unready system fails closed), what a business-database row holds
when on, what a reader and the app's AI get back (exactly what was written, one vault round
trip per payload), what a reader outside the scope gets (nothing), the operator door CLI, and
the vault database's own rules (the app login cannot read sealed values or the log)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest import mock

from operating import card_text
from operating.crypto import identity
from operating.crypto.blind_index import NANP, BlindIndexer
from operating.crypto.classes import DataClass
from operating.crypto.envelope import Envelope
from operating.crypto.errors import AccessDenied, AuditError
from operating.crypto.keys import DekCache, KeyRing, MemoryKeyStore
from operating.crypto.local import LocalDevProvider
from operating.crypto.operator_door import FileAuditSink, OperatorDoor
from operating.crypto.vault import MemoryVaultStore, TokenNotFound, TokenVault

KEKS = {c: f"{c.value}-kek" for c in DataClass}
STAFF_NAMES = ["name", "email", "manager", "manager_email", "role", "handle"]


def staff_row(i: int) -> tuple:
    return (f"Person {i} O'Neil \"PJ\"", f"Person.{i}@Example.com", f"Boss {i % 3}",
            f"boss{i % 3}@example.com", "buyer", f"staff:{i}")


class VaultCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"PLX_CRYPTO_LOCAL_DEV": "1"})
        env.start()
        self.addCleanup(env.stop)
        for name in (identity.SWITCH, identity.DSN_ENV):
            os.environ.pop(name, None)
        keys = Path(self.tmp.name) / "dev-keys.json"
        LocalDevProvider.create_key_file(keys, KEKS.values())
        ring = KeyRing(MemoryKeyStore(), LocalDevProvider(keys), dict(KEKS), DekCache())
        self.store = MemoryVaultStore()
        self.vault = TokenVault(Envelope(ring), BlindIndexer(ring.index_root, NANP), self.store)
        identity.use_vault(self.vault)
        self.addCleanup(identity.use_vault, None)
        identity._REQUEST.set(None)
        identity._AUDIT.pending, identity._AUDIT.failing = [], None

    def switch_on(self):
        os.environ[identity.SWITCH] = "on"
        ready = mock.patch.object(identity, "PENDING_CONSUMERS", ())
        ready.start()
        self.addCleanup(ready.stop)


class SwitchTests(VaultCase):
    def test_off_changes_nothing_and_never_touches_the_vault(self):
        identity.use_vault(None)   # any vault use would now raise (no DSN, no KMS config)
        rows = [staff_row(i) for i in range(3)]
        payload = {"rows": [list(r) for r in rows], "tk_" + "a" * 26: "kept as a key"}
        for value in ("", "off", "0", " OFF "):
            os.environ[identity.SWITCH] = value
            self.assertFalse(identity.state())
            self.assertIs(identity.tokenise_rows("biz.staff", STAFF_NAMES, rows), rows)
            self.assertIs(identity.served(payload), payload)
            self.assertIsNone(identity.begin_request())
            self.assertEqual(card_text.mask_served_in(payload), card_text._masked_in(payload))
            self.assertEqual(card_text.mask_served("x tk_" + "b" * 26),
                             card_text._mask_remembered("x tk_" + "b" * 26))
        self.assertEqual(self.store.round_trips, 0)

    def test_unknown_value_or_unready_system_fails_closed(self):
        os.environ[identity.SWITCH] = "yes"
        for call in (identity.state, lambda: identity.served({"a": "tk_" + "c" * 26}),
                     identity.begin_request,   # every API request
                     lambda: card_text.mask_served("from tk_" + "d" * 26),
                     lambda: identity.tokenise_rows("biz.staff", STAFF_NAMES, [staff_row(1)])):
            with self.assertRaises(identity.IdentityConfigError):
                call()
        # on, but modules still read identity columns as plaintext: refused, said why
        os.environ[identity.SWITCH] = "on"
        self.assertTrue(identity.PENDING_CONSUMERS)
        with self.assertRaisesRegex(identity.IdentityConfigError, "still read"):
            identity.state()
        # on and ready, but no vault configuration: refused, naming what is missing
        with mock.patch.object(identity, "PENDING_CONSUMERS", ()):
            identity.use_vault(None)
            with self.assertRaisesRegex(identity.IdentityConfigError, identity.DSN_ENV):
                identity.tokenise_rows("biz.staff", STAFF_NAMES, [staff_row(1)])

    def test_every_declared_column_has_a_known_kind_and_shape(self):
        from operating.crypto.blind_index import KINDS
        for col in identity.COLUMNS:
            self.assertIn(col.kind, KINDS, col)
            self.assertIn(col.shape, ("text", "text[]", "json"), col)
            self.assertEqual(bool(col.keys), col.shape == "json", col)


class OnTests(VaultCase):
    def setUp(self):
        super().setUp()
        self.switch_on()

    def test_rows_hold_tokens_and_readers_get_exactly_what_was_written(self):
        for n in (1, 10, 60):
            rows = [staff_row(i) for i in range(n)]
            before = self.store.round_trips
            stored = identity.tokenise_rows("biz.staff", STAFF_NAMES, rows)
            self.assertEqual(len(stored), n)
            self.assertLessEqual(self.store.round_trips - before, 2 * 2)   # 2 kinds, find+insert
            dump = json.dumps(stored)
            for i in range(n):
                self.assertNotIn(f"Person.{i}@", dump)
                self.assertNotIn(f"Person {i} ", dump)
            self.assertIn("buyer", dump)              # not an identity column: as it was
            self.assertEqual([r[-1] for r in stored], [r[-1] for r in rows])
            # the page: rows as JSON plus a tool result's JSON text part; one round trip
            page = {"rows": [list(r) for r in stored],
                    "tool": {"content": [{"type": "text", "text": json.dumps(
                        {"rows": [list(r) for r in stored]})}]}}
            identity.begin_request()
            identity.note_reader("reader:vince")
            before = self.store.round_trips
            shown = card_text.mask_served_in(page)
            self.assertEqual(self.store.round_trips - before, 1)
            self.assertEqual(shown["rows"], [list(r) for r in rows])
            self.assertEqual(json.loads(shown["tool"]["content"][0]["text"])["rows"],
                             [list(r) for r in rows])   # quotes inside JSON text escaped
            # the same request again: answered from the request's cache
            card_text.mask_served_in(page)
            self.assertEqual(self.store.round_trips - before, 1)
            self.assertEqual(self.store.access_log[-1][1], "reader:vince")
            # a re-run over stored rows keeps their tokens (no second token per value)
            self.assertEqual(identity.tokenise_rows("biz.staff", STAFF_NAMES, stored), stored)

    def test_arrays_json_keys_and_mapping_keys(self):
        cols = (identity.Column("biz.t", "to", "email", "text[]"),
                identity.Column("biz.t", "ev", "email", "json", ("email",)),
                identity.Column("biz.t", "ev", "phone", "json", ("phone",)))
        with mock.patch.object(identity, "COLUMNS", cols):
            rows = [(["A@x.com", "b@y.com"], {"email": "A@x.com", "phone": "519-555-0101",
                                              "name": "acmefoods"})]
            stored = identity.tokenise_rows("biz.t", ["to", "ev"], rows)
        self.assertEqual(stored[0][1]["name"], "acmefoods")
        self.assertEqual(stored[0][0][0], stored[0][1]["email"])   # one token per written form
        self.assertNotIn("555", json.dumps(stored))
        keyed = {stored[0][0][1]: stored[0][1]}
        self.assertEqual(identity.served(keyed), {"b@y.com": rows[0][1]})

    def test_reader_outside_the_scope_gets_nothing_and_is_recorded(self):
        mine = self.vault.tokenize("email", "jane@example.com", identity.SCOPE)
        other = self.vault.tokenize("email", "partner@example.com", "partners")
        identity.begin_request()
        identity.note_reader("reader:staff")
        with self.assertRaises(AccessDenied):
            identity.served({"a": mine, "b": f"from {other}"})
        with self.assertRaises(AccessDenied):
            card_text.mask_served_in({"b": f"from {other}"})
        self.assertEqual(self.store.access_log[-1][1:3], ("reader:staff", False))
        self.assertEqual(identity.current().cache, {})   # nothing revealed, nothing kept
        with self.assertRaises(TokenNotFound):
            identity.served("tk_" + "z" * 26)
        with mock.patch.object(self.store, "record_access", side_effect=OSError("disk full")):
            with self.assertRaises(AuditError):
                identity.served([mine])
        self.assertEqual(identity.current().cache, {})

    def test_opened_values_are_reused_but_every_request_is_checked_and_recorded(self):
        mine = self.vault.tokenize("email", "jane@example.com", identity.SCOPE)
        other = self.vault.tokenize("email", "partner@example.com", "partners")
        identity.begin_request()
        identity.note_reader("reader:first")
        identity.served([mine])            # a reader opened it (cold, recorded)
        self.vault.values.clear()          # a new process: a start warms only what was read

        class Warm:
            reader_id, scopes = "service:warm", (identity.SCOPE,)
        self.assertEqual(self.vault.warm_values(Warm()), {"tokens": 1, "unreadable": 0})
        self.assertEqual(set(self.vault.values.get_many([mine, other])), {mine})
        for reader in ("reader:a", "reader:b"):
            identity.begin_request()
            identity.note_reader(reader)
            before = len(self.store.access_log)
            self.assertEqual(identity.served([mine]), ["jane@example.com"])
            self.assertEqual(self.store.access_log[before:][0][1:3], (reader, True))
        # a value this process opened for another reader is still refused outside the scope
        identity.begin_request()
        identity.note_reader("reader:c")
        with self.assertRaises(AccessDenied):
            identity.served([other])
        self.assertEqual(self.store.access_log[-1][1:3], ("reader:c", False))
        self.assertGreaterEqual(self.vault.values.hits, 2)

    def test_warm_names_cost_no_vault_call_and_are_still_recorded(self):
        rows = [staff_row(i) for i in range(40, 50)]
        stored = identity.tokenise_rows("biz.staff", STAFF_NAMES, rows)
        identity.begin_request()
        identity.note_reader("reader:first")
        identity.served([list(r) for r in stored])   # read once, cold (recorded)
        self.vault.values.clear()          # a restart: the start warms what readers opened

        class Warm:
            reader_id, scopes = "service:warm", (identity.SCOPE,)
        self.vault.warm_values(Warm())
        before, logged = self.store.round_trips, len(self.store.access_log)
        holder = identity.begin_request()
        identity.note_reader("reader:warm")
        page = {"rows": [list(r) for r in stored]}
        self.assertEqual(card_text.mask_served_in(page)["rows"], [list(r) for r in rows])
        self.assertEqual(self.store.round_trips, before)          # nothing on the request's path
        identity.end_request(holder)
        identity.flush_audit()
        self.assertEqual(self.store.access_log[logged][1:3], ("reader:warm", True))
        self.assertEqual(set(self.store.access_log[logged][0]),
                         {c for r in stored for c in (r[0], r[1], r[2], r[3])})
        # the audit writer failing: warm serving stops, every name goes the recorded way
        with mock.patch.object(self.store, "record_many", side_effect=OSError("down")):
            identity._AUDIT._add("reader:x", ["tk_" + "a" * 26])
            identity.flush_audit()
        self.assertFalse(identity._AUDIT.usable())
        self.assertTrue(identity._AUDIT.pending)                  # kept, not dropped
        identity.begin_request()
        identity.note_reader("reader:sync")
        fresh = [r for r in identity.tokenise_rows("biz.staff", STAFF_NAMES, [staff_row(77)])]
        card_text.mask_served_in({"rows": [list(r) for r in fresh]})
        self.assertEqual(self.store.access_log[-1][1:3], ("reader:sync", True))

    def test_api_bodies_and_host_code_results_are_revealed(self):
        from operator_api.app import JSONResponse, sse
        from operator_api.serving import _Watched
        tok = self.vault.tokenize("person_name", "Zoë \"Z\" Ng", identity.SCOPE)
        self.assertEqual(json.loads(JSONResponse({"buyer": tok}).body), {"buyer": 'Zoë "Z" Ng'})
        name = 'Zo\u00eb "Z" Ng'
        self.assertIn(json.dumps(name, ensure_ascii=False), sse("row", {"buyer": tok}))

        class Access:
            def agent_server(self):
                class Server:
                    def handle(self, message, **kw):
                        return {"result": {"content": [{"type": "text",
                                                        "text": json.dumps({"by": tok})}]}}
                return Server()
        server = _Watched(Access(), lambda name: None).agent_server()
        call = {"method": "tools/call", "params": {"name": "plx.sql"}}
        for host_code in (False, True):
            got = server.handle(call, host_code=host_code)["result"]["content"][0]["text"]
            self.assertEqual(json.loads(got), {"by": 'Zoë "Z" Ng'})

    def test_build_side_reads_get_written_forms(self):
        from operating.pg import parties

        class Conn:
            def __init__(self, rows):
                self.rows = rows

            def execute(self, sql, *a):
                cur = mock.Mock()
                cur.description = [mock.Mock(name=c) for c in ("handle", "name", "email",
                                                                "phone")]
                for d, c in zip(cur.description, ("handle", "name", "email", "phone")):
                    d.name = c
                cur.fetchall.return_value = self.rows
                return cur

        plain = [("c:1", "Acme", "AP@acme.com", "519-555-0101"), ("c:2", "Bolt", None, None)]
        cols = (identity.Column("biz.customers", "email", "email"),
                identity.Column("biz.customers", "phone", "phone"))
        with mock.patch.object(identity, "COLUMNS", cols):
            stored = identity.tokenise_rows("biz.customers", ["handle", "name", "email", "phone"],
                                            plain)
        self.assertNotIn("acme.com", json.dumps(stored))
        got = parties._rows(Conn(stored), "suppliers")
        self.assertEqual([(r["handle"], r["name"], r["email"], r["phone"]) for r in got], plain)

    def test_party_evidence_is_tokenised_and_reads_back(self):
        from operating.pg import parties
        members = [("h1", 7, "sage", "joined", "rule",
                    json.dumps({"name": "acme", "email": "ap@acme.com"})),
                   ("h2", 7, "bc", "joined", "rule", json.dumps({"name": "acme",
                                                                 "phone": "5195550101"}))]
        out = parties._tokenised(members, 5, "biz.party_members")
        self.assertEqual([m[:5] for m in out], [m[:5] for m in members])
        self.assertNotIn("acme.com", out[0][5])
        self.assertNotIn("5550101", out[1][5])
        self.assertEqual([json.loads(identity.served(m[5])) for m in out],
                         [json.loads(m[5]) for m in members])


class OperatorCliTests(VaultCase):
    def setUp(self):
        super().setUp()
        self.policy = Path(self.tmp.name) / "door.json"
        self.audit = Path(self.tmp.name) / "door.jsonl"
        self.door = OperatorDoor(self.vault.envelope, self.policy, FileAuditSink(self.audit),
                                 self.vault)
        self.toks = [self.vault.tokenize("person_name", f"Jane {i}", identity.SCOPE)
                     for i in range(5)]

    def run_cli(self, args, stdin=""):
        from operating.crypto import reveal
        out = io.StringIO()
        with mock.patch("sys.stderr", io.StringIO()):
            code = reveal.main(args, io.StringIO(stdin), out, self.door)
        return code, out.getvalue()

    def test_door_off_shows_nothing(self):
        code, out = self.run_cli(["--principal", "claude-code", "--purpose", "x", self.toks[0]])
        self.assertEqual((code, out), (3, ""))
        self.policy.write_text(json.dumps({"enabled": True, "principals": ["someone"]}))
        code, out = self.run_cli(["--principal", "claude-code", "--purpose", "x", self.toks[0]])
        self.assertEqual((code, out), (3, ""))
        self.assertFalse(self.audit.exists())

    def test_every_reveal_is_recorded_and_streams_are_revealed_whole(self):
        from operating.crypto import reveal
        self.policy.write_text(json.dumps({"enabled": True, "principals": ["claude-code"]}))
        code, out = self.run_cli(["--principal", "claude-code", "--purpose", "buyer check",
                                  *self.toks[:2]])
        self.assertEqual(code, 0)
        self.assertEqual(sorted(out.splitlines()), sorted(f"{t}\tJane {i}"
                                                          for i, t in enumerate(self.toks[:2])))
        lines = [f" {i} | {self.toks[i % 5]} | x\n" for i in range(25)]
        with mock.patch.object(reveal, "BLOCK", 10):
            code, out = self.run_cli(["--principal", "claude-code", "--purpose", "psql"],
                                     "".join(lines))
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [f" {i} | Jane {i % 5} | x" for i in range(25)])
        events = [json.loads(x) for x in self.audit.read_text().splitlines()]
        self.assertEqual(len(events), 1 + 3)    # one per call / block of 10 lines
        self.assertEqual({e["principal"] for e in events}, {"claude-code"})
        self.assertNotIn("Jane", self.audit.read_text())
        self.assertTrue(all(r.startswith("operator:") for _, r, _, _ in self.store.access_log))
        code, _ = self.run_cli(["--principal", "claude-code", "--purpose", "x", "nottoken"])
        self.assertEqual(code, 2)


class _AsLogin:
    """A vault pool whose connections act as one database login (``SET SESSION
    AUTHORIZATION``: the test cluster maps OS users by peer, so a role cannot log in itself).
    ``session_user`` is then that login, as the vault's own checks read it."""

    def __init__(self, conninfo: str, role: str):
        from operating.crypto.vault_pg import _Pool
        self.pool, self.role = _Pool(conninfo, 2), role

    def conn(self):
        from contextlib import contextmanager

        @contextmanager
        def one():
            with self.pool.conn() as c:
                c.execute(f"SET SESSION AUTHORIZATION {self.role}")
                yield c
        return one()

    def close(self) -> None:
        self.pool.close()


class PgVaultTests(unittest.TestCase):
    """The vault database's own rules, on a throwaway database of the test cluster: what the
    app login may do (reveal only through the recorded function, its reader's scopes taken
    from the vault's own table, never every scope), what only the full-reader role may do,
    and the audience names."""

    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_testdb
        cls.pg_testdb = pg_testdb
        cls.name, dsn = pg_testdb.create_db()
        import psycopg
        from operating.crypto import vault_setup
        from operating.pg import scratch_db
        # the vault's roles are what a superuser's setup makes (the role-file tests' login)
        cls.dsn = scratch_db.superuser_dsn(dsn)
        suffix = uuid.uuid4().hex[:8]
        cls.owner, cls.app = f"vault_owner_t{suffix}", f"vault_app_t{suffix}"
        cls.full, cls.operator = f"vault_full_t{suffix}", f"vault_op_t{suffix}"
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            conn.execute(f"CREATE ROLE {cls.owner} NOLOGIN")
            for role in (cls.app, cls.operator):
                conn.execute(f"CREATE ROLE {role} NOLOGIN")
                conn.execute(f"GRANT CONNECT ON DATABASE {cls.name} TO {role}")
            conn.execute(f"CREATE ROLE {cls.full} NOLOGIN")
            conn.execute(f"GRANT {cls.full} TO {cls.operator}")
        vault_setup.apply(cls.dsn, cls.owner, cls.app, cls.full, seed=False)
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            conn.execute("INSERT INTO vault.reader_scopes (reader_prefix, scopes) VALUES "
                         "('reader:', ARRAY['org']), ('service:', ARRAY['org']), "
                         "('service:audience-door', ARRAY['names'])")

    @classmethod
    def tearDownClass(cls):
        import psycopg
        from operating.pg import scratch_db
        if hasattr(cls, "tmp"):
            cls.tmp.cleanup()
        cls.pg_testdb.drop_db(cls.name)
        with psycopg.connect(scratch_db.superuser_dsn(scratch_db.admin_dsn()),
                             autocommit=True) as conn:
            for role in (cls.operator, cls.full, cls.app, cls.owner):
                conn.execute(f"DROP ROLE IF EXISTS {role}")

    def _vault(self, role: str) -> TokenVault:
        from operating.crypto.vault_pg import PgKeyStore, PgVaultStore
        keystore = PgKeyStore(self.dsn, pool=_AsLogin(self.dsn, role))   # type: ignore[arg-type]
        self.addCleanup(keystore.pool.close)
        ring = KeyRing(keystore, LocalDevProvider(self.keys), dict(KEKS))
        store = PgVaultStore(self.dsn)
        store.pool = _AsLogin(self.dsn, role)   # type: ignore[assignment]
        self.addCleanup(store.pool.close)
        return TokenVault(Envelope(ring), BlindIndexer(ring.index_root, NANP), store)

    def setUp(self):
        env = mock.patch.dict(os.environ, {"PLX_CRYPTO_LOCAL_DEV": "1"})
        env.start()
        self.addCleanup(env.stop)
        if not hasattr(type(self), "keys"):   # one key file for the class's one database
            type(self).tmp = tempfile.TemporaryDirectory()
            type(self).keys = Path(type(self).tmp.name) / "dev-keys.json"
            LocalDevProvider.create_key_file(type(self).keys, KEKS.values())
        self.vault = self._vault(self.app)
        self.store = self.vault.store

    def _log(self) -> list[tuple]:
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            return conn.execute("SELECT reader_id, allowed, n, db_user::text, what FROM "
                                "vault.access_log ORDER BY id").fetchall()

    def test_app_login_reveals_only_through_the_recorded_function(self):
        import psycopg
        from operating.crypto import vault_setup

        class R:
            reader_id, scopes = "reader:pgtest", (identity.SCOPE,)
        values = [f"person{i}@example.com" for i in range(60)] + ["Person0@Example.com"]
        toks = self.vault.tokenize_many("email", values, identity.SCOPE)
        self.assertEqual(len(set(toks)), 61)
        self.assertEqual(self.vault.tokenize_many("email", values, identity.SCOPE), toks)
        self.assertEqual(self.vault.lookup("email", "PERSON0@example.com", identity.SCOPE),
                         sorted([toks[0], toks[60]]))
        before = self.store.round_trips
        self.assertEqual(self.vault.detokenize_many(toks, R()), values)
        self.assertEqual(self.store.round_trips - before, 1)
        with self.store.pool.conn() as conn:
            # a value asked for but not among the recorded tokens never comes back
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM vault.reveal('reader:pgtest', %s, %s)",
                (toks[0], toks[1])).fetchone()[0], 0)
        for sql in ("SELECT sealed FROM vault.entries LIMIT 1",
                    "SELECT * FROM vault.access_log", "DELETE FROM vault.access_log",
                    "UPDATE vault.entries SET sealed = sealed",
                    "SELECT * FROM vault.reader_scopes",
                    "INSERT INTO vault.reader_scopes VALUES ('x', ARRAY['partners'])",
                    f"INSERT INTO vault.full_roles VALUES ('{self.app}')",
                    "SELECT sealed FROM vault.names",
                    # the caller-asserted form of the old function is gone
                    "SELECT * FROM vault.reveal('r', 'a', ARRAY['*'], 'a')"):
            with self.store.pool.conn() as conn:
                with self.assertRaises((psycopg.errors.InsufficientPrivilege,
                                        psycopg.errors.UndefinedFunction), msg=sql):
                    conn.execute(sql)
        other = self.vault.tokenize("email", "x@example.com", "partners")
        with self.assertRaises(AccessDenied):
            self.vault.detokenize_many([toks[0], other], R())
        with self.assertRaises(TokenNotFound):
            self.vault.detokenize_many(["tk_" + "q" * 26], R())
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            dump = conn.execute("SELECT string_agg(encode(sealed, 'escape'), '') "
                                "FROM vault.entries").fetchone()[0]
        mine = [r for r in self._log() if r[0] == "reader:pgtest"]
        self.assertEqual([r[:3] for r in mine],
                         [("reader:pgtest", True, 61), ("reader:pgtest", True, 1),
                          ("reader:pgtest", False, 2), ("reader:pgtest", False, 1)])
        self.assertEqual({r[3] for r in mine}, {self.app})   # the login, not a parameter
        self.assertNotIn("example.com", dump)
        self.assertEqual(vault_setup.check(self.dsn, self.app, self.full),
                         {**vault_setup.check(self.dsn, self.app, self.full),
                          "app_reads_sealed": False, "app_reads_log": False,
                          "app_writes_log": False, "app_reveal": True,
                          "app_reads_readers": False, "app_writes_readers": False,
                          "app_reads_names": False, "app_full": False})

    def test_scopes_come_from_the_vault_and_every_scope_only_from_the_full_role(self):
        from operating.crypto.vault import ALL_SCOPES

        class Claims:   # what a caller may say about itself: never believed
            reader_id, scopes = "reader:anyone", ALL_SCOPES

        class Unknown:
            reader_id, scopes = "nobody-registered", (identity.SCOPE,)
        partner = self.vault.tokenize("email", "partner@example.com", "partners")
        org = self.vault.tokenize("email", "staff@example.com", identity.SCOPE)
        with self.assertRaises(AccessDenied):
            self.vault.detokenize_many([partner], Claims())        # '*' asserted by the app
        with self.assertRaises(AccessDenied):
            self.vault.detokenize_many([org], Unknown())           # no row: nothing opens
        operator = self._vault(self.operator)

        class Op:
            reader_id, scopes = "operator:claude-code", ALL_SCOPES
        self.assertEqual(operator.detokenize_many([partner, org], Op()),
                         ["partner@example.com", "staff@example.com"])
        log = self._log()
        self.assertEqual([(r[0], r[1], r[3]) for r in log[-3:]],
                         [("reader:anyone", False, self.app),
                          ("nobody-registered", False, self.app),
                          ("operator:claude-code", True, self.operator)])

    def test_a_start_warms_only_what_readers_opened(self):
        from operating.crypto.vault import WARM_READER

        class R:
            reader_id, scopes = "reader:warmtest", (identity.SCOPE,)

        class Warm:
            reader_id, scopes = WARM_READER, (identity.SCOPE,)
        opened = self.vault.tokenize("email", "opened@example.com", identity.SCOPE)
        never = self.vault.tokenize("email", "never@example.com", identity.SCOPE)
        self.vault.detokenize_many([opened], R())
        fresh = self._vault(self.app)
        self.assertEqual(fresh.warm_values(Warm()), {"tokens": 1, "unreadable": 0})
        self.assertEqual(set(fresh.values.get_many([opened, never])), {opened})
        # the warm-up's own reads never seed the next start's warm
        self.assertNotIn(never, fresh.store.recent_tokens(24))
        self.assertEqual(self._log()[-1][:2], (WARM_READER, True))

    def test_audience_names_open_only_for_the_door_reader(self):
        from operating.crypto import audience
        from operating import audience_names
        tok = audience.Tokeniser(self.vault.indexer, constants=())
        keys = ["mail:0f0e0d0c-0000-4000-8000-000000000001", "teams:19:abc@thread.v2"]
        got = audience.register(keys, vault=self.vault, tok=tok)
        audience.register(["example.com"], kind=audience.KIND_DOMAIN, vault=self.vault, tok=tok)
        self.assertTrue(all(audience_names.is_token(t) for t in got.values()))
        self.addCleanup(audience_names.reset)
        with self.assertRaises(AccessDenied):
            audience.load_names("reader:x", vault=self.vault)
        self.assertEqual(audience.load_names(vault=self.vault), {"names": 3})
        self.assertEqual({audience_names.NAMES[t] for t in got.values()}, set(keys))
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            dump = conn.execute("SELECT string_agg(encode(sealed, 'escape'), '') "
                                "FROM vault.names").fetchone()[0]
        self.assertNotIn("thread.v2", dump)
        self.assertNotIn("example.com", dump)
        self.assertEqual([r[:2] for r in self._log() if r[4] == "names"][-2:],
                         [("reader:x", False), ("service:audience-door", True)])


if __name__ == "__main__":
    unittest.main()
