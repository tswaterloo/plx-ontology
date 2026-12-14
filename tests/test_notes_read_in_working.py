"""Notes an Ask session only read go to the working, not under the answer."""
import json
import unittest

from operator_api import notebook, simple_ask


def _event(action, nid, text):
    return {"type": "tool_call", "name": "plx.notes", "arguments": {"action": action},
            "result": json.dumps({"notes": [{"id": nid, "text": text, "status": "confirmed"}]})}


class NotesWorking(unittest.TestCase):
    def test_read_only_notes_become_working_lines(self):
        got = notebook.shown([_event("read", "n1", "Ross volume"), _event("add", "n2", "new fact")])
        self.assertEqual(len(got), 2)
        acted = [n for n in got if n["used"] != "read"]
        read = [n for n in got if n["used"] == "read"]
        self.assertEqual([n["id"] for n in acted], ["n2"])
        self.assertEqual(simple_ask.notes_read_lines(read),
                         ["Read a data notebook note: Ross volume"])

    def test_no_notes_no_lines(self):
        self.assertEqual(simple_ask.notes_read_lines([]), [])


if __name__ == "__main__":
    unittest.main()
