"""Tests for passing any Assist matter to a colleague (organic handoff, fail-closed)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from operator_api import assist_routes, models as m
from operator_api.autopilot_area import HAND_FILE, AutopilotAreaMixin
from operator_api.errors import UserFacing


class _FakeViewAs:
    available = True

    def __init__(self, people: dict[str, tuple[str, str]], names: dict[str, str]) -> None:
        self._people = people
        self._names = names

    def named(self, key: str, exclude: set[str]) -> tuple[str, str] | None:
        hit = self._people.get(key)
        if hit is None or hit[0] in exclude:
            return None
        return hit

    def name_among(self, ids: set[str]) -> str:
        for i in sorted(ids):
            if i in self._names:
                return self._names[i]
        return "A colleague"


class _FakeBackend(AutopilotAreaMixin):
    def __init__(self, state_dir: Path, view_as: _FakeViewAs) -> None:
        self.state_dir = state_dir
        self.view_as = view_as

    def _apa_state(self) -> Path:
        return self.state_dir

    def _apa_me(self, reader) -> set[str]:
        return {reader.key}

    def _ap_queue_path(self):
        return None


class AssistMatterHandTests(unittest.TestCase):
    def test_hand_matter_writes_journal_and_decorates_sender_and_recipient(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            va = _FakeViewAs(
                people={"k_colleague": ("u-colleague", "Alex Rivera")},
                names={"u-sender": "Jordan Lee", "u-colleague": "Alex Rivera"},
            )
            backend = _FakeBackend(state, va)
            sender = SimpleNamespace(key="u-sender")
            recipient = SimpleNamespace(key="u-colleague")

            assist_routes._hand_matter(
                backend,
                sender,
                "m_po_100481",
                m.AutopilotHandRequest(to="k_colleague", note="Can you confirm ETA with vendor?"),
            )
            self.assertTrue((state / HAND_FILE).exists())

            hands = backend._apa_handed(state)
            self.assertEqual(backend._apa_to_me(hands, {"u-colleague"}), ("m_po_100481",))
            self.assertEqual(backend._apa_to_me(hands, {"u-other"}), ())

            base = m.AutopilotPrepared(
                item_id="m_po_100481",
                sender="vendor@example.com",
                kind="todo",
                channel="mail",
                created_at="2026-12-02T12:00:00Z",
                summary="Follow up on PO 100481 ETA",
            )
            for_sender = assist_routes._with_hand(base, hands, {"u-sender"})
            self.assertEqual(for_sender.handed_to, "Alex Rivera (Can you confirm ETA with vendor?)")
            self.assertEqual(for_sender.handed_from, "")

            for_recipient = assist_routes._with_hand(base, hands, {"u-colleague"})
            self.assertEqual(for_recipient.handed_from, "Jordan Lee: Can you confirm ETA with vendor?")
            self.assertEqual(for_recipient.handed_to, "")

    def test_hand_matter_refuses_unknown_or_self_target_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            va = _FakeViewAs(
                people={"k_self": ("u-sender", "Jordan Lee")},
                names={"u-sender": "Jordan Lee"},
            )
            backend = _FakeBackend(state, va)
            sender = SimpleNamespace(key="u-sender")

            with self.assertRaises(UserFacing) as ctx:
                assist_routes._hand_matter(backend, sender, "m_1", m.AutopilotHandRequest(to="k_missing"))
            self.assertEqual(ctx.exception.status, 404)

            with self.assertRaises(UserFacing) as ctx2:
                assist_routes._hand_matter(backend, sender, "m_1", m.AutopilotHandRequest(to="k_self"))
            self.assertEqual(ctx2.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
