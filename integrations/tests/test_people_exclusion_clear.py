"""Focused security and behavior tests for ``PLX_EXCLUDED_PEOPLE_CLEAR``."""
from __future__ import annotations

import unittest
from typing import Any

from integrations import capture_mail, people_exclusion as pe

EXCLUDED_OID = "11111111-2222-3333-4444-555555555555"
NORMAL_OID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
HIDDEN_GROUP_ID = "99999999-8888-7777-6666-555555555555"
EXCL_GROUP_ID = "77777777-6666-5555-4444-333333333333"


class _FakeGraphApi:
    def __init__(self, *, users: list[dict[str, Any]], groups: list[dict[str, Any]] | None,
                 members: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.users = users
        self.groups = groups
        self.members = members or {}

    def get_pages(self, url: str, **_kw: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if "/users" in url:
            return list(self.users), {"complete": True}
        if "/groups/" in url and "/members" in url:
            gid = url.split("/groups/", 1)[1].split("/", 1)[0].lower()
            return list(self.members.get(gid, [])), {"complete": True}
        if "/groups" in url:
            if self.groups is None:
                raise RuntimeError("groups endpoint unavailable")
            return list(self.groups), {"complete": True}
        if "/organization" in url:
            return [{"verifiedDomains": [{"name": "1hourafter.com"}, {"name": "co.example"}]}], {"complete": True}
        return [], {"complete": True}


class PeopleExclusionClearTests(unittest.TestCase):
    def _api(self, *, fail_groups: bool = False) -> _FakeGraphApi:
        users = [
            {
                "id": EXCLUDED_OID,
                "userPrincipalName": "exec@co.example",
                "mail": "exec@co.example",
                "proxyAddresses": ["SMTP:exec@co.example", "smtp:boss-alias@co.example"],
            },
            {
                "id": NORMAL_OID,
                "userPrincipalName": "alex@co.example",
                "mail": "alex@co.example",
                "proxyAddresses": ["SMTP:alex@co.example"],
            },
        ]
        groups = None if fail_groups else [
            {
                "id": HIDDEN_GROUP_ID,
                "mail": "ross@1hourafter.com",
                "proxyAddresses": ["SMTP:ross@1hourafter.com"],
                "groupTypes": ["Unified"],
                "hiddenMembership": True,
            },
            {
                "id": EXCL_GROUP_ID,
                "mail": "board@co.example",
                "proxyAddresses": ["SMTP:board@co.example"],
                "groupTypes": [],
                "hiddenMembership": False,
            },
        ]
        members = {
            EXCL_GROUP_ID: [
                {
                    "@odata.type": "#microsoft.graph.user",
                    "id": EXCLUDED_OID,
                    "userPrincipalName": "exec@co.example",
                    "mail": "exec@co.example",
                }
            ]
        }
        return _FakeGraphApi(users=users, groups=groups, members=members)

    def test_clear_resolves_undecided_hidden_group_address(self):
        # Without PLX_EXCLUDED_PEOPLE_CLEAR: hidden-membership group raises ExclusionUnavailable.
        g_without = pe.PeopleExclusion.from_env({pe.ENV_IDS: EXCLUDED_OID})
        api = self._api()
        g_without.bind(api)
        g_without.list_groups(api)
        with self.assertRaises(pe.ExclusionUnavailable):
            g_without.is_excluded("ross@1hourafter.com")

        # With PLX_EXCLUDED_PEOPLE_CLEAR: explicitly cleared non-excluded address returns False.
        g_with = pe.PeopleExclusion.from_env({
            pe.ENV_IDS: EXCLUDED_OID,
            pe.ENV_CLEAR: "Ross@1HourAfter.com",
        })
        g_with.bind(api)
        g_with.list_groups(api)
        self.assertFalse(g_with.is_excluded("ross@1hourafter.com"))
        self.assertFalse(g_with.is_excluded("ROSS@1HOURAFTER.COM"))

        # Digest and fingerprint both change when PLX_EXCLUDED_PEOPLE_CLEAR is set.
        self.assertNotEqual(g_without.fingerprint(), g_with.fingerprint())
        self.assertNotEqual(capture_mail._purge_digest(g_without), capture_mail._purge_digest(g_with))

    def test_clear_resolves_undecided_when_groups_listing_unavailable(self):
        api = self._api(fail_groups=True)
        g = pe.PeopleExclusion.from_env({
            pe.ENV_IDS: EXCLUDED_OID,
            pe.ENV_CLEAR: "ross@1hourafter.com",
        })
        g.bind(api)
        g.list_groups(api)
        self.assertFalse(g.groups_listed)
        self.assertFalse(g.is_excluded("ross@1hourafter.com"))
        # Other unlisted addresses in verified/tenant domains remain undecided (fail closed).
        with self.assertRaises(pe.ExclusionUnavailable):
            g.is_excluded("other-list@1hourafter.com")

    def test_security_invariant_clear_can_never_bypass_excluded_oid_or_excluded_group(self):
        # Attempt to smuggle excluded OID, its UPN, its alias, AND an excluded group into CLEAR.
        g = pe.PeopleExclusion.from_env({
            pe.ENV_IDS: EXCLUDED_OID,
            pe.ENV_CLEAR: f"{EXCLUDED_OID}, exec@co.example, boss-alias@co.example, board@co.example, ross@1hourafter.com",
        })
        api = self._api()
        g.bind(api)
        g.list_groups(api)

        # Excluded OID, primary address, proxy alias, and group containing excluded OID MUST remain excluded!
        self.assertTrue(g.is_excluded(EXCLUDED_OID))
        self.assertTrue(g.is_excluded("exec@co.example"))
        self.assertTrue(g.is_excluded("boss-alias@co.example"))
        self.assertTrue(g.is_excluded("board@co.example"))
        # Only the non-excluded undecided address is cleared.
        self.assertFalse(g.is_excluded("ross@1hourafter.com"))

        # tenant_listing_rows MUST emit ross@1hourafter.com (tagged with members_checked_digest)
        # and MUST NEVER emit exec@co.example, boss-alias@co.example, or board@co.example.
        res = pe.tenant_listing_rows(g)
        self.assertIsNotNone(res)
        _at, rows = res  # type: ignore[misc]
        listed_addrs = {addr for addr, _oid, _kind in rows}
        self.assertIn("ross@1hourafter.com", listed_addrs)
        self.assertNotIn("exec@co.example", listed_addrs)
        self.assertNotIn("boss-alias@co.example", listed_addrs)
        self.assertNotIn("board@co.example", listed_addrs)

        # Offline guard attaching that listing decides ross@1hourafter.com cleanly,
        # and refuses to decide if the exclusion OID list changes!
        offline = pe.PeopleExclusion.from_env({pe.ENV_IDS: EXCLUDED_OID})
        offline.attach_listing(rows)
        self.assertFalse(offline.is_excluded("ross@1hourafter.com"))

        offline_changed = pe.PeopleExclusion.from_env({pe.ENV_IDS: f"{EXCLUDED_OID},{NORMAL_OID}"})
        offline_changed.attach_listing(rows)
        with self.assertRaises(pe.ExclusionUnavailable):
            offline_changed.is_excluded("ross@1hourafter.com")

    def test_unbound_guard_fails_closed_even_with_clear(self):
        g = pe.PeopleExclusion.from_env({
            pe.ENV_IDS: EXCLUDED_OID,
            pe.ENV_CLEAR: "ross@1hourafter.com",
        })
        self.assertFalse(g.bound)
        with self.assertRaises(pe.ExclusionUnavailable):
            g.is_excluded("ross@1hourafter.com")

    def test_reloading_exclusion_preserves_clear_env(self):
        rel = pe.ReloadingExclusion({
            pe.ENV_IDS: EXCLUDED_OID,
            pe.ENV_CLEAR: "ross@1hourafter.com",
        })
        self.assertIn("ross@1hourafter.com", rel.current()._cleared)


if __name__ == "__main__":
    unittest.main()
