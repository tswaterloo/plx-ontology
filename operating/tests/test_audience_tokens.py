"""Audience keys and domains as keyed tokens (``operating.crypto.audience``), at the door's
boundary: with the switch off nothing changes (same objects, nothing contacted); with tokens
stored, every reader's grant decisions, search scope (allowed keys, hidden-count labels, the
people exclusion) and therefore every SQL row filter select exactly what the written keys
select; a token this process cannot name is granted to no one, whatever its family's grant.
"""
from __future__ import annotations

import os
import random
import unittest
import uuid
from unittest import mock

from integrations.people_exclusion import PeopleExclusion
from ontology.types import Actor
from operating import audience_names
from operating.crypto import audience
from operating.crypto.blind_index import BlindIndexer
from operating.crypto.errors import NormalisationError
from operating.ontology_tools_policy import OWNER_KEY, ReadPolicy, reader_grants
from operating.pg import permissions

TENANT = "plx"


def keys_like_the_store(rng: random.Random, n_mail: int = 12, n_teams: int = 40) -> list[str]:
    """Keys shaped as the 12-01 copy's families (mail object ids, Teams chats and channels,
    SharePoint drives and lists, Portal relations, BC companies, Mission Control scopes)."""
    mail = [f"mail:{uuid.UUID(int=rng.getrandbits(128), version=4)}" for _ in range(n_mail)]
    teams = [f"teams:chat:19:{rng.getrandbits(64):x}@thread.v2" for _ in range(n_teams)]
    teams += [f"teams:channel:19:{rng.getrandbits(64):x}@thread.tacv2" for _ in range(5)]
    return sorted({*mail, *teams,
                   *(f"sharepoint:b!{rng.getrandbits(48):x}" for _ in range(6)),
                   *(f"sharepoint-list:site{i}/list{i}" for i in range(4)),
                   "api:public.app_sales_order", "api:public.app_vendor",
                   "api:public.app_secret_margin", "api:public.app_customer", "api:audit.log",
                   "bc:PLX/items", "bc:Petra Soap/items", "mc:approvals", "mc:inventory",
                   "meetings:" + mail[0].split(":", 1)[1], "org:chart", OWNER_KEY})


def policies(keys: list[str], rng: random.Random) -> list[tuple[str, ReadPolicy, Actor]]:
    """An owner (everything), a staff reader (shared families, one mailbox, some chats, a
    prefix grant inside a family with one exact deny), and a narrow reader."""
    mail = [k for k in keys if k.startswith("mail:")]
    chats = [k for k in keys if k.startswith("teams:chat:")]
    owner = ReadPolicy(TENANT, {"*": frozenset({"owner"})}, unrestricted=True, owner=True)
    staff_grants = {"api:public.app_*": frozenset({"staff"}),
                    "api:public.app_secret_margin": frozenset(),   # exact deny inside a prefix
                    "bc:*": frozenset({"staff"}), "mc:*": frozenset({"staff"}),
                    "sharepoint-list:*": frozenset({"staff"}), "teams:channel:*":
                    frozenset({"staff"}), "org:chart": frozenset({"staff"}),
                    mail[1]: frozenset({"staff"})}
    staff_grants.update({k: frozenset({"staff"}) for k in rng.sample(chats, len(chats) // 4)})
    narrow = {"bc:PLX/*": frozenset({"narrow"}), mail[2]: frozenset({"narrow"})}
    return [("owner", owner, Actor(TENANT, frozenset({"owner"}))),
            ("staff", ReadPolicy(TENANT, staff_grants), Actor(TENANT, frozenset({"staff"}))),
            ("narrow", ReadPolicy(TENANT, narrow), Actor(TENANT, frozenset({"narrow"})))]


class Case(unittest.TestCase):
    def setUp(self):
        audience_names.reset()
        self.addCleanup(audience_names.reset)
        os.environ.pop(audience.SWITCH, None)
        self.tok = audience.Tokeniser(BlindIndexer(lambda: b"k" * 32))
        audience.use_tokeniser(self.tok)
        self.addCleanup(audience.use_tokeniser, None)

    def tokenised(self, keys: list[str]) -> dict[str, str]:
        """written -> stored, with this process holding the names (as ``load_names`` does)."""
        stored = {k: self.tok.key(k) for k in keys}
        audience_names.replace({t: k for k, t in stored.items() if t != k}, active=True)
        return stored


class SwitchTests(Case):
    def test_off_returns_the_same_objects_and_contacts_nothing(self):
        keys = ["mail:a", "teams:chat:b"]
        with mock.patch("operating.crypto.identity.vault",
                        side_effect=AssertionError("vault contacted")):
            self.assertIs(audience.stored(keys[0]), keys[0])
            self.assertIs(audience.stored_many(keys), keys)
            self.assertIsNone(audience.start())
        self.assertEqual(audience_names.written("mail:a"), "mail:a")
        self.assertEqual(audience_names.status(), {"active": False, "names": 0, "unknown": 0})

    def test_unknown_value_or_unready_system_fails_closed(self):
        for value in ("maybe", "true", "yes"):
            with mock.patch.dict(os.environ, {audience.SWITCH: value}):
                with self.assertRaises(audience.AudienceConfigError):
                    audience.stored("mail:a")
        # the census is empty (10.2 d built, 10.2 c with the vault);
        # on without the identity vault configured is refused, never half on
        self.assertEqual(audience.PENDING_AUDIENCE_CONSUMERS, ())
        from operating.crypto import identity
        env = {k: v for k, v in os.environ.items() if k != identity.DSN_ENV}
        with mock.patch.dict(os.environ, {**env, audience.SWITCH: "on"}, clear=True):
            with self.assertRaisesRegex(audience.AudienceConfigError, "vault"):
                audience.stored_many(["mail:a"])
        with mock.patch.object(audience, "PENDING_AUDIENCE_CONSUMERS", ("a writer",)), \
                mock.patch.dict(os.environ, {audience.SWITCH: "on"}):
            with self.assertRaisesRegex(audience.AudienceConfigError, "PENDING"):
                audience.stored_many(["mail:a"])

    def test_every_declared_column_has_a_known_kind_and_shape(self):
        for col in audience.COLUMNS:
            self.assertIn(col.kind, (audience.KIND_AUDIENCE, audience.KIND_DOMAIN), col)
            self.assertIn(col.shape, ("text", "text[]", "jsonb"), col)
            self.assertEqual(col.table.count("."), 1, col)
        self.assertEqual(len({(c.table, c.column) for c in audience.COLUMNS}),
                         len(audience.COLUMNS))


class TokenTests(Case):
    def test_tokens_keep_the_family_hide_the_unit_and_are_deterministic(self):
        key = "mail:0f0e0d0c-0000-4000-8000-000000000001"
        token = self.tok.key(key)
        self.assertTrue(audience_names.is_token(token))
        self.assertTrue(token.startswith("mail:aud1_"))
        self.assertNotIn("0f0e0d0c", token)
        self.assertEqual(self.tok.key(key), token)
        self.assertEqual(self.tok.key(token), token)          # a re-run over tokens
        other = audience.Tokeniser(BlindIndexer(lambda: b"j" * 32))
        self.assertNotEqual(other.key(key), token)           # keyed: no key, no name
        self.assertTrue(audience_names.is_domain_token(self.tok.domain("example.com")))
        for constant in ("plx:owner", "plx:full-reader", "org:chart"):
            self.assertEqual(self.tok.key(constant), constant)   # the door's SQL names them
        for bad in ("", "nofamily", "Mail:x", "mail:"):
            with self.assertRaises(NormalisationError, msg=bad):
                self.tok.key(bad)

    def test_distinct_keys_never_share_a_token(self):
        rng = random.Random(7)
        keys = keys_like_the_store(rng, n_mail=200, n_teams=2000)
        self.assertEqual(len({self.tok.key(k) for k in keys}), len(keys))


class DoorTests(Case):
    """The decisions the door, the search filter, the shared key sets and the 1-bit copy are
    made of: identical on tokens and on written keys, for every reader."""

    def assert_same_decisions(self, keys: list[str], exclusion: PeopleExclusion) -> None:
        rng = random.Random(len(keys))
        readers = policies(keys, rng)
        # the written-key answers first, with tokens off
        audience_names.reset()
        plain = {}
        for name, policy, actor in readers:
            grants = reader_grants(object(), policy, actor, tuple(keys))
            scope = permissions.scope_for(policy, actor, keys, exclusion=exclusion)
            plain[name] = (grants[0], scope)
        stored = self.tokenised(keys)
        back = {t: k for k, t in stored.items()}
        stored_keys = [stored[k] for k in keys]
        for name, written_policy, actor in readers:
            policy = audience.token_policy(written_policy)
            self.assertIs(audience.token_policy(written_policy), policy)   # once per policy
            for family in {k.split(":", 1)[0] for k in keys}:
                self.assertEqual(policy.covers_family(actor, family),
                                 written_policy.covers_family(actor, family), (name, family))
            self.assertEqual(policy.granted_sources(actor), written_policy.granted_sources(actor))
            grants = reader_grants(object(), policy, actor, tuple(stored_keys))
            scope = permissions.scope_for(policy, actor, stored_keys, exclusion=exclusion)
            want_grants, want_scope = plain[name]
            self.assertEqual(tuple(back[k] for k in grants[0]), want_grants, name)
            self.assertEqual({back[k] for k in scope.allowed_audience_keys},
                             set(want_scope.allowed_audience_keys), name)
            self.assertEqual({back[k]: v for k, v in scope.countable.items()},
                             want_scope.countable, name)
            self.assertEqual(scope.held_markings, want_scope.held_markings, name)
            self.assertEqual(scope.withheld, want_scope.withheld, name)
            self.assertTrue(all(audience_names.is_token(k) or k in (OWNER_KEY, "org:chart")
                                for k in scope.allowed_audience_keys), name)

    def test_every_reader_gets_the_same_rows_on_tokens(self):
        rng = random.Random(1201)
        keys = keys_like_the_store(rng)
        mail = [k.split(":", 1)[1] for k in keys if k.startswith("mail:")]
        for exclusion in (PeopleExclusion([mail[3]]), PeopleExclusion([]),
                          PeopleExclusion(unavailable="excluded_people_oids_absent")):
            self.assert_same_decisions(keys, exclusion)

    def test_cardinality_one_ten_sixty_mailboxes(self):
        for n in (1, 10, 60):
            keys = keys_like_the_store(random.Random(n), n_mail=max(n, 3), n_teams=n)
            self.assert_same_decisions(keys, PeopleExclusion([]))

    def test_a_token_this_process_cannot_name_is_granted_to_no_one(self):
        keys = ["mail:0f0e0d0c-0000-4000-8000-000000000001", "bc:PLX/items"]
        stored = self.tokenised(keys)
        stranger = self.tok.key("mail:11111111-0000-4000-8000-000000000002")   # not loaded
        owner = ReadPolicy(TENANT, {"*": frozenset({"o"}), "mail:*": frozenset({"o"})},
                           unrestricted=True, owner=True)
        actor = Actor(TENANT, frozenset({"o"}))
        # a unit the policy names is decided on its token exactly as on its key; one no entry
        # names gets the family grant, exactly as a new written key does today
        written_cut = ReadPolicy(TENANT, {"mail:*": frozenset({"o", "s"}),
                                          keys[0]: frozenset({"o"})})
        cut = audience.token_policy(written_cut)
        s_actor = Actor(TENANT, frozenset({"s"}))
        self.assertFalse(cut.may_read(s_actor, stored[keys[0]]))
        self.assertEqual(cut.may_read(s_actor, stranger),
                         written_cut.may_read(s_actor, "mail:11111111-0000-4000-8000-000000000002"))
        # a unit cut out of a family by a PREFIX: a token never named gets only what every
        # unit of the family gets (a prefix cannot match a token)
        prefixed = audience.token_policy(ReadPolicy(TENANT, {
            "mail:*": frozenset({"o", "s"}), "mail:1*": frozenset({"o"})}))
        self.assertFalse(prefixed.may_read(s_actor, stranger))
        self.assertTrue(prefixed.may_read(actor, stranger))
        self.assertTrue(owner.may_read(actor, stored[keys[0]]))
        scope = permissions.scope_for(owner, actor, [*stored.values(), stranger],
                                      exclusion=PeopleExclusion([]))
        self.assertNotIn(stranger, scope.allowed_audience_keys)
        self.assertNotIn(stranger, scope.countable)
        self.assertEqual(audience_names.status()["unknown"], 1)
        with self.assertRaises(audience.AudienceConfigError):
            audience.written_many([stranger])
        self.assertEqual(audience.written_many([stored[keys[0]], "x"]), [keys[0], "x"])

    def test_the_excluded_persons_mailbox_is_dropped_on_its_token(self):
        oid = "0f0e0d0c-0000-4000-8000-000000000009"
        keys = [f"mail:{oid}", "bc:PLX/items"]
        stored = self.tokenised(keys)
        owner = ReadPolicy(TENANT, {"*": frozenset({"o"})}, unrestricted=True, owner=True)
        scope = permissions.scope_for(owner, Actor(TENANT, frozenset({"o"})),
                                      list(stored.values()), exclusion=PeopleExclusion([oid]))
        self.assertEqual(scope.allowed_audience_keys, (stored["bc:PLX/items"],))


if __name__ == "__main__":
    unittest.main()


class LayerPolicyTests(Case):
    """10.2 d: the delta overlay's SQLite layers keep WRITTEN keys; a layer is read under the
    written form of the host's stored policy (``audience.written_policy``), which decides
    every written key exactly as the stored policy decides its token, for every reader."""

    def test_written_form_decides_as_the_stored_policy_at_1_10_60(self):
        for n in (1, 10, 60):
            keys = keys_like_the_store(random.Random(n), n_mail=max(n, 3), n_teams=n)
            readers = policies(keys, random.Random(len(keys)))
            audience_names.reset()
            plain = {name: reader_grants(object(), p, a, tuple(keys))
                     for name, p, a in readers}
            stored = self.tokenised(keys)
            for name, written, actor in readers:
                st = audience.token_policy(written)
                layer = audience.written_policy(st)
                self.assertIs(audience.written_policy(st), layer)   # once per policy
                got = reader_grants(object(), layer, actor, tuple(keys))
                self.assertEqual(got[0], plain[name][0], (n, name))
                self.assertEqual(got[1:], plain[name][1:], (n, name))
                for k in keys:   # each written key as the stored policy decides its token
                    self.assertEqual(layer.may_read(actor, k), st.may_read(actor, stored[k]),
                                     (n, name, k))
                self.assertFalse(any(audience_names.is_token(p) for p in layer.audiences))

    def test_an_unnamed_token_grants_no_written_key_and_off_is_the_same_object(self):
        keys = ["mail:0f0e0d0c-0000-4000-8000-000000000001", "bc:PLX/items"]
        written = ReadPolicy(TENANT, {keys[0]: frozenset({"s"}), "bc:*": frozenset({"s"})})
        self.assertIs(audience.written_policy(written), written)   # tokens off
        stranger = self.tok.key("mail:11111111-0000-4000-8000-000000000002")
        self.tokenised(keys)
        st = audience.token_policy(written)
        st = audience.dataclasses.replace(st, audiences={**st.audiences,
                                                          stranger: frozenset({"s"})})
        layer = audience.written_policy(st)
        actor = Actor(TENANT, frozenset({"s"}))
        self.assertTrue(layer.may_read(actor, keys[0]))
        self.assertFalse(layer.may_read(actor, "mail:11111111-0000-4000-8000-000000000002"))
        self.assertNotIn(stranger, layer.audiences)


class PolicyBuilderTests(Case):
    """The host's policy builders (``ontology_host.case_host_policy``: the staff scope, the
    full reader) fed the store's STORED keys and units decide every unit's token exactly as
    they decide the written key today, with a policy no larger than today's."""

    def decisions(self, unrestricted: bool) -> None:
        from tests import test_staff_scope as fx
        keys = list(fx.KEYS)
        runtime, _, _ = fx._runtime(unrestricted=unrestricted)
        plain = fx.case_host_policy(runtime, fx.ACTOR, None, audience_keys=keys,
                                    bc_units={"bc:prod/items": "prod"},
                                    staff_units=dict(fx.UNITS))
        want = {k: plain.may_read(fx.ACTOR, k) for k in keys}
        stored = self.tokenised(keys)
        runtime, _, _ = fx._runtime(unrestricted=unrestricted)
        policy = fx.case_host_policy(
            runtime, fx.ACTOR, None, audience_keys=[stored[k] for k in keys],
            bc_units={stored["bc:prod/items"]: "prod"},
            staff_units={stored[k]: u for k, u in fx.UNITS.items()})
        self.assertEqual(policy.staff, plain.staff)
        self.assertEqual(policy.unrestricted, plain.unrestricted)
        for k in keys:
            self.assertEqual(policy.may_read(fx.ACTOR, stored[k]), want[k], k)
        for family in {k.split(":", 1)[0] for k in keys}:
            self.assertEqual(policy.covers_family(fx.ACTOR, family),
                             plain.covers_family(fx.ACTOR, family), family)
            self.assertEqual(policy.ungranted_units(fx.ACTOR, family),
                             plain.ungranted_units(fx.ACTOR, family), family)
        self.assertEqual(policy.held_markings(fx.ACTOR), plain.held_markings(fx.ACTOR))
        self.assertEqual(len(policy.audiences), len(plain.audiences))

    def test_staff_reader(self):
        self.decisions(unrestricted=False)

    def test_full_reader(self):
        self.decisions(unrestricted=True)

    def test_off_is_the_same_policy_code_path(self):
        from tests import test_staff_scope as fx
        runtime, _, _ = fx._runtime()
        with mock.patch("operating.crypto.audience.written_keys",
                        side_effect=AssertionError("converted while off")):
            fx.case_host_policy(runtime, fx.ACTOR, None, audience_keys=list(fx.KEYS),
                                staff_units=dict(fx.UNITS))


class ParserTests(Case):
    def test_units_built_from_written_parts_are_looked_up_as_stored(self):
        from operator_api.workspace.object_workspace import audience_unit
        self.assertEqual(audience_unit("api://public.app_vendor/1"), "api:public.app_vendor")
        stored = self.tokenised(["api:public.app_vendor"])
        self.assertEqual(audience_unit("api://public.app_vendor/1"),
                         stored["api:public.app_vendor"])
        self.assertEqual(audience_names.stored_key("api:not-named"), "api:not-named")

    def test_the_watcher_decides_the_exclusion_on_the_written_unit(self):
        from operating.ai_watcher import _person_audience_withheld
        oid = "0f0e0d0c-0000-4000-8000-000000000009"
        stored = self.tokenised([f"mail:{oid}"])
        seen = []
        _person_audience_withheld(stored[f"mail:{oid}"], object(),
                                  lambda _g, key: seen.append(key) or False)
        self.assertEqual(seen, [f"mail:{oid}"])
        stranger = self.tok.key("mail:11111111-0000-4000-8000-000000000002")
        self.assertTrue(_person_audience_withheld(stranger, object(), lambda _g, _k: False))
