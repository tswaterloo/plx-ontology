"""The stored-vs-live comparison of recorded questions (``scripts/comms_live_compare.py``):
each surfaced mail/Teams item read once, compared by digest and said, excluded mailboxes not
read, a changed or failed item fails the run, and the output holds no text or ids.

Evidence label: injected-transport (a fake live reader and a fake Postgres)."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from integrations import comms_live as cl
from scripts import comms_live_compare as cmp

BOX = "99999999-8888-7777-6666-555555555555"
H = [f"graph-mail://{BOX}/AAMkMSG{i}=@ck{i}" for i in range(4)]
CHAT = "teams-chat://19%3Aabc%40thread.v2/1797@v1"


def sha(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


class Pg:
    def __init__(self, rows: dict) -> None:
        self.rows = rows

    def execute(self, sql, params):
        if "text_fields" in sql:
            return [(h, r["digest"]) for h, r in self.rows.items() if h in params[0]]
        if "unnest" in sql:
            return type("R", (), {"fetchall": lambda s: [(x, "said:" + x) for x in params[0]]})()
        view = "teams_messages" if "teams_messages" in sql else "emails"
        return [(h, r["said"], r.get("excluded", False), None) for h, r in self.rows.items()
                if h in params[0] and r["view"] == view]


class Live:
    def __init__(self, texts: dict) -> None:
        self.texts, self.asked = texts, []

    def read(self, handles, *, reply_to=None):
        self.asked += list(handles)
        return {h: (cl.Got(h, cl.OK, text=self.texts[h], preview="p" + h[-3:],
                           sha256=sha(self.texts[h])) if h in self.texts
                    else cl.Got(h, cl.NOT_FOUND)) for h in handles}


class Compare(unittest.TestCase):
    def run_tool(self, rows, texts, run_text):
        with tempfile.TemporaryDirectory() as d:
            run = Path(d, "q1.json")
            run.write_text(json.dumps({"calls": [{"result": run_text}]}))
            out = Path(d, "out.json")
            live = Live(texts)
            code = cmp.main([str(run), "--out", str(out)], connect=lambda: _Ctx(Pg(rows)),
                            live=live)
            return code, json.loads(out.read_text()), live

    def test_same_text_and_said_pass_excluded_not_read(self):
        rows = {H[0]: {"digest": sha("one"), "said": "said:p" + H[0][-3:], "view": "emails"},
                H[1]: {"digest": sha("two"), "said": None, "view": "emails"},
                H[2]: {"digest": sha("x"), "said": "s", "view": "emails", "excluded": True},
                CHAT: {"digest": sha("chat"), "said": "chat", "view": "teams_messages"}}
        text = f"{H[0]} again {H[0]} {H[1]} {H[2]} {CHAT} {H[0]}#attachment=a"
        code, out, live = self.run_tool(rows, {H[0]: "one", H[1]: "two", CHAT: "chat"}, text)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(live.asked), sorted([H[0], H[1], CHAT]))
        s = out["summary"]
        self.assertEqual((s["items"], s["read"], s["skipped_excluded"], s["same_text"]),
                         (4, 3, 1, 3))
        self.assertEqual((s["said_compared"], s["said_same"]), (2, 2))
        dumped = json.dumps(out)
        for secret in ("one", "AAMkMSG", BOX, "abc"):
            self.assertNotIn(secret, dumped)

    def test_a_changed_or_missing_item_fails_the_run(self):
        rows = {H[0]: {"digest": sha("one"), "said": None, "view": "emails"},
                H[3]: {"digest": sha("four"), "said": None, "view": "emails"}}
        code, out, _ = self.run_tool(rows, {H[0]: "one edited"}, f"{H[0]} {H[3]}")
        self.assertEqual(code, 1)
        self.assertEqual(out["summary"]["changed_text"], 1)
        self.assertEqual(out["summary"]["status"], {cl.OK: 1, cl.NOT_FOUND: 1})

    def test_no_runs_is_bad_input(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(cmp.main(["--out", str(Path(d, "o"))], live=Live({})), 2)


class _Ctx:
    def __init__(self, pg):
        self.pg = pg

    def __enter__(self):
        return self.pg

    def __exit__(self, *a):
        return False


if __name__ == "__main__":
    unittest.main()
