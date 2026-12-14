"""The Ask slot folder in the shared state directory stays readable by the alarms' user
(group): a folder made 0700 once, without the parent's setgid bit, is repaired when an API
opens it (12-10: alarm_check_error ask_slots PermissionError for a day)."""
from __future__ import annotations

import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

from operating import ask_slots


class SharedSlotFolder(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="plx-askslots-")
        self.state = Path(self._tmp.name) / "state"
        self.state.mkdir()
        os.chmod(self.state, 0o2770)           # like /data/plx-state: shared group, setgid
        self.addCleanup(self._tmp.cleanup)

    def test_a_folder_that_lost_setgid_is_shared_again_and_its_status_readable(self) -> None:
        folder = self.state / ask_slots.DIR_NAME
        folder.mkdir()
        os.chmod(folder, 0o700)                # what an older API left (setgid cleared)
        slots = ask_slots.BoxSlots.for_state(self.state, 2)
        self.assertTrue(slots.shared)
        mode = os.stat(folder).st_mode
        self.assertTrue(mode & stat.S_ISGID, oct(mode))
        self.assertEqual(mode & 0o070, 0o070, oct(mode))
        slots.status(waiting=0, longest=0.0, force=True)
        status = next(folder.glob("status-*.json"))
        self.assertTrue(os.stat(status).st_mode & 0o040, oct(os.stat(status).st_mode))
        self.assertEqual(len(ask_slots.read_statuses(self.state, time.time())), 1)

    def test_outside_a_shared_parent_the_folder_stays_private(self) -> None:
        os.chmod(self.state, 0o700)
        slots = ask_slots.BoxSlots.for_state(self.state, 2)
        self.assertTrue(slots.shared)
        self.assertEqual(os.stat(self.state / ask_slots.DIR_NAME).st_mode & 0o7777, 0o700)


if __name__ == "__main__":
    unittest.main()
