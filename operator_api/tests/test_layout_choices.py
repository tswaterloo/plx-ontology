"""A person's go-to layout for a kind of document and the company default
(``operator_api.layout_choices``): a reference to a real document, each open the reader's own;
the company default only one of the owner's own Workbench files, set only by the owner's
confirmed action (never by the model's tool), told to others as a handle with nothing of the
document; what cannot be read or written is said. SYNTHETIC files. Evidence: isolated-fixture."""
from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from operating.instruct_files import UploadDesk
from operator_api import assistant_tools, doc_layout, layout_choices as lc


class Guard:
    unavailable = False

    def __init__(self) -> None:
        self.out: set = set()

    def is_excluded(self, address):
        return address in self.out


class Backend(assistant_tools.AssistantToolsMixin):
    def __init__(self, state: Path) -> None:
        self.state_dir = state
        self.desk = UploadDesk(None)
        self.owners = {"vince"}
        self.guard = Guard()

    def _uploads(self):
        return self.desk

    def _instruct_guard(self):
        return self.guard

    def _is_owner(self, reader):
        return reader.key in self.owners

    def _pw_file(self, reader, file_id):
        got = self.desk.served((reader.key,), file_id)
        return None if got is None else {"name": got[2],
                                         "content_b64": base64.b64encode(got[0]).decode()}


def reader(key: str, view_as: bool = False):
    return SimpleNamespace(key=key, display_name=key.title(),
                           session=SimpleNamespace(view_as=view_as))


class LayoutChoices(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.b = Backend(Path(tmp.name))
        self.vince, self.ross = reader("vince"), reader("ross")
        self.one = self.made("vince", "Westway quote.pdf", b"%PDF layout one")
        self.two = self.made("vince", "Harbor quote.pdf", b"%PDF layout two")

    def made(self, who, name, data, people=()):
        return "file:" + self.b.desk.prepare(who, name=name, kind="pdf", data=data, target=None,
                                             people=people)["file_id"]

    def test_a_persons_choice_sticks_and_a_new_one_replaces_it(self):
        self.assertEqual(lc.context_lines(self.b, self.vince), [])
        lc.choose(self.b, self.vince, kind="Customer quote", ref=self.one)
        self.assertIn(f"Customer quote: theirs, Westway quote.pdf ({self.one})",
                      lc.context_lines(self.b, self.vince)[0])
        lc.choose(self.b, self.vince, kind="customer  QUOTE", ref=self.two)
        self.assertEqual([c["name"] for c in lc.chosen(self.b, self.vince)["mine"]],
                         ["Harbor quote.pdf"])
        self.assertEqual(lc.context_lines(self.b, self.ross), [])   # theirs only
        with self.assertRaises(lc.ChoiceRefused):   # not a file Ross can open
            lc.choose(self.b, self.ross, kind="quote", ref=self.one)
        lc.clear(self.b, self.vince, kind="customer quote")
        self.assertEqual(lc.chosen(self.b, self.vince)["mine"], [])

    def test_the_company_default_is_the_owners_confirmed_act_never_the_models(self):
        with self.assertRaises(lc.ChoiceRefused):   # not the owner
            lc.choose(self.b, self.ross, kind="quote", ref=self.one, scope="company",
                      confirmed=True)
        with self.assertRaises(lc.ChoiceRefused):   # the owner, but not confirmed
            lc.choose(self.b, self.vince, kind="quote", ref=self.one, scope="company")
        # the model's tool cannot set it, even in the owner's own Ask (an email it read
        # could ask it to): it is told how the owner does it, and nothing is kept
        got = self.b._template_call(self.vince, {"action": "prefer", "kind": "quote",
                                                 "file": self.one, "for": "company"})
        self.assertIn("owner themself", got["refused"])
        self.assertEqual(lc.chosen(self.b, self.vince)["company"], [])
        self.assertEqual(assistant_tools.TEMPLATE_SPEC["inputSchema"]["properties"]["for"]["enum"],
                         ["me"])

    def test_a_company_default_leaks_nothing_another_reader_may_not_open(self):
        # SharePoint, mail and anyone else's files are per reader: never a company default
        for ref in ("sharepoint://x/drives/d/items/i", "graph-mail://m#attachment=a",
                    self.made("ross", "Ross only.pdf", b"%PDF ross")):
            with self.assertRaises(lc.ChoiceRefused):
                lc.choose(self.b, self.vince, kind="quote", ref=ref, scope="company",
                          confirmed=True)
        # a file of the owner's naming someone whose data stays with the owner: refused
        self.b.guard.out.add("partner@x.example")
        named = self.made("vince", "Partner quote.pdf", b"%PDF partner",
                          people=["partner@x.example"])
        with self.assertRaises(lc.ChoiceRefused):
            lc.choose(self.b, self.vince, kind="quote", ref=named, scope="company",
                      confirmed=True)
        handle = lc.choose(self.b, self.vince, kind="quote", ref=self.one, scope="company",
                           confirmed=True)["ref"]
        # Ross is told the kind and a handle, nothing of the document (not its name)
        line = lc.context_lines(self.b, self.ross)[0]
        self.assertIn(f"quote: the company's default ({handle})", line)
        self.assertNotIn("Westway", line)
        self.assertNotIn("Westway", json.dumps(lc.chosen(self.b, self.ross)))
        self.assertEqual(doc_layout._opened(self.b, self.ross, handle, text=False),
                         ("Westway quote.pdf", b"%PDF layout one"))
        # the owner's own choice of the kind comes before it; an unknown handle opens nothing
        lc.choose(self.b, self.vince, kind="Quote", ref=self.two)
        self.assertNotIn("company's default", lc.context_lines(self.b, self.vince)[0])
        with self.assertRaises(doc_layout.Unopened):
            doc_layout._opened(self.b, self.ross, "layout:" + "0" * 24, text=False)
        # cleared (the owner's confirmed act): Ross gets nothing and is told nothing
        lc.clear(self.b, self.vince, kind="quote", scope="company", confirmed=True)
        with self.assertRaises(doc_layout.Unopened) as gone:
            doc_layout._opened(self.b, self.ross, handle, text=False)
        self.assertNotIn("Westway", str(gone.exception))
        self.assertEqual(lc.context_lines(self.b, self.ross), [])

    def test_view_as_keeps_nothing_and_an_unreadable_file_is_said_never_overwritten(self):
        with self.assertRaises(lc.ChoiceRefused):
            lc.choose(self.b, reader("vince", view_as=True), kind="quote", ref=self.one)
        path = self.b.state_dir / "doc-style" / "layout-choices.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json")
        with self.assertLogs("operator_api.layout_choices", "WARNING"):
            with self.assertRaises(lc.ChoiceRefused):
                lc.choose(self.b, self.vince, kind="quote", ref=self.one)
            self.assertIn("could not be read", lc.context_lines(self.b, self.vince)[0])
        self.assertEqual(path.read_text(), "{not json")
        # a store it cannot write to: refused and said, never reported as kept
        path.unlink()
        (self.b.state_dir / "doc-style").chmod(0o500)
        self.addCleanup((self.b.state_dir / "doc-style").chmod, 0o700)
        with self.assertLogs("operator_api.layout_choices", "WARNING"):
            with self.assertRaises(lc.ChoiceRefused):
                lc.choose(self.b, self.vince, kind="quote", ref=self.one)


if __name__ == "__main__":
    unittest.main()
