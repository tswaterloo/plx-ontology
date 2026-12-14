#!/usr/bin/env python3
"""Who decides (owner 12-08): a ratchet on fixed decision rules in the answer path.

For anything the app decides, the owner asks who decides it:
  (1) the MODEL, from evidence, what data means;
  (2) the PERSON, asked with options and remembered, a preference;
  (3) a fixed rule ONLY for permissions, safety and plumbing.
Any other hardcoded decision is a bug. This tool finds the shapes a fixed decision takes in the
layer between the data or the model and the person (``ANSWER_PATH``), and
``tests/test_decision_rules.py`` (in the lander's smoke set) fails on a NEW one:

  label      a verdict-like field (outcome, verdict, status, badge, severity, tone, department,
             role) set to a fixed word under a condition: the code labels what an answer or a
             record IS. The model says it (a declared field of its output) or the person does.
  threshold  a comparison against a number other than -1, 0, 1, 2: a fixed bar deciding
             something (late, big, enough, relevant).
  word-set   a membership test against a list of plain words (``x in ("late", "overdue")``, or
             a module constant holding 3+ of them): meaning read from words.
  word-regex a regex alternating 2+ plain words (``late|overdue``): a word list in disguise.

    python3 tools/decision_rules.py                  # findings not in the baseline (exit 1)
    python3 tools/decision_rules.py --list            # every finding with file:line and key
    python3 tools/decision_rules.py --write-baseline  # today's findings as the baseline: only
                                                      # to SHRINK it (the test refuses growth)

A finding is keyed by its rule, file, enclosing function and normalized source text, never by
line, so moving code is not a new rule and an edited rule is. ``tools/decision-rules.json``
holds two lists:

  ``baseline``  the census of 12-08 (``/data/scratch/gate-census-1208.md``): what exists. It
                only shrinks: an entry may be removed (the rule was taken out or converted),
                never added or widened (``test_baseline_never_grows_against_main``).
  ``keep``      a class (3) rule that is right as written: ``{"key", "class": "permission" |
                "safety" | "plumbing", "why"}``. There is no inline pragma: a new fixed rule is
                visible in this one file, where the reviewer judges its class. A (1) or (2)
                decision is never a keep entry: the model or the person decides it.

Stdlib only; the scan reads ``ANSWER_PATH`` in well under a second.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Iterable, NamedTuple

ROOT = Path(__file__).resolve().parents[1]
RULES_FILE = ROOT / "tools" / "decision-rules.json"
# The answer path: what turns the model's words and the rows it read into what the person sees
# (post-processing, labels, filters, rewrites, blanks, caps and gates). A new ask_*.py is in it
# by its name.
ANSWER_PATH = ("operator_api/simple_ask.py", "operator_api/ask_*.py", "operator_api/presentation.py",
               "operator_api/charts.py", "operator_api/serving.py", "operator_api/answers.py")
CLASSES = ("permission", "safety", "plumbing")
RULES = ("label", "threshold", "word-set", "word-regex")
LABEL_FIELDS = frozenset({"outcome", "verdict", "status", "badge", "severity", "tone",
                          "department", "role"})
PLAIN_NUMBERS = frozenset({-1, 0, 1, 2})
WORD = re.compile(r"^[a-z][a-z ]{2,}$")          # a plain lower-case word or phrase
ALT_WORDS = re.compile(r"(?<![A-Za-z\\])[A-Za-z]{3,}(?:\|[A-Za-z]{3,})+(?![A-Za-z])")
RE_CALLS = frozenset({"compile", "search", "match", "fullmatch", "sub", "subn", "findall",
                      "finditer", "split"})


class Finding(NamedTuple):
    rule: str
    path: str
    line: int
    where: str      # the enclosing def/class qualname, or "<module>"
    text: str       # the construct's normalized source

    @property
    def key(self) -> str:
        return f"{self.rule}|{self.path}|{self.where}|{self.text}"


def answer_files(root: Path = ROOT) -> list[str]:
    out: set[str] = set()
    for pattern in ANSWER_PATH:
        out.update(str(p.relative_to(root)) for p in root.glob(pattern)
                   if p.is_file() and "/tests/" not in str(p))
    return sorted(out)


def _norm(node: ast.AST) -> str:
    return " ".join(ast.unparse(node).split())[:240]


def _words(node: ast.AST) -> list[str]:
    elts = node.elts if isinstance(node, (ast.Tuple, ast.List, ast.Set)) else \
        list(node.keys) if isinstance(node, ast.Dict) else []
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
            and node.func.id in ("frozenset", "set", "tuple") and node.args:
        return _words(node.args[0])
    return [e.value for e in elts if isinstance(e, ast.Constant) and isinstance(e.value, str)
            and WORD.match(e.value)]


def _number(node: ast.AST):
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        got = _number(node.operand)
        return None if got is None else -got
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) \
            and not isinstance(node.value, bool):
        return node.value
    return None


def _field(target: ast.AST) -> str | None:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) \
            and isinstance(target.slice.value, str):
        return target.slice.value
    return None


def _fixed_word(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and bool(node.value)
    if isinstance(node, ast.IfExp):
        return _fixed_word(node.body) or _fixed_word(node.orelse)
    return False


class _Scan(ast.NodeVisitor):
    def __init__(self, path: str, constants: dict[str, int]) -> None:
        self.path, self.constants = path, constants
        self.scope: list[str] = []
        self.cond = 0
        self.out: list[Finding] = []

    def add(self, rule: str, node: ast.AST, text: str | None = None) -> None:
        self.out.append(Finding(rule, self.path, getattr(node, "lineno", 0),
                                ".".join(self.scope) or "<module>", text or _norm(node)))

    def _scoped(self, node: ast.AST) -> None:
        self.scope.append(node.name)  # type: ignore[attr-defined]
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scoped

    def _conditional(self, node: ast.AST) -> None:
        self.visit(node.test)  # type: ignore[attr-defined]
        self.cond += 1
        for part in ("body", "orelse"):
            got = getattr(node, part)
            for child in (got if isinstance(got, list) else [got]):
                self.visit(child)
        self.cond -= 1

    visit_If = visit_IfExp = _conditional

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        self.cond += 1
        for case in node.cases:
            self.visit(case)
        self.cond -= 1

    def _label(self, target: ast.AST, value: ast.AST, node: ast.AST) -> None:
        if _field(target) in LABEL_FIELDS and _fixed_word(value) \
                and (self.cond or isinstance(value, ast.IfExp)):
            self.add("label", node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for t in node.targets:
            self._label(t, node.value, node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._label(node.target, node.value, node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        for kw in node.keywords:
            if kw.arg in LABEL_FIELDS and _fixed_word(kw.value) \
                    and (self.cond or isinstance(kw.value, ast.IfExp)):
                self.add("label", kw.value, f"{kw.arg}={_norm(kw.value)}")
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else ""
        base = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else ""
        if base == "re" and name in RE_CALLS and node.args \
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) \
                and ALT_WORDS.search(node.args[0].value):
            self.add("word-regex", node, _norm(node.args[0]))
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        sides = [node.left, *node.comparators]
        for op, right in zip(node.ops, node.comparators):
            if isinstance(op, (ast.In, ast.NotIn)):
                named = right.id if isinstance(right, ast.Name) else \
                    right.attr if isinstance(right, ast.Attribute) else None
                if len(_words(right)) >= 2 or (named and self.constants.get(named, 0) >= 3):
                    self.add("word-set", node)
            elif isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                if any((n := _number(s)) is not None and n not in PLAIN_NUMBERS for s in sides):
                    self.add("threshold", node)
        self.generic_visit(node)


def _constants(tree: ast.Module) -> dict[str, int]:
    """Module constants holding plain words, with how many."""
    out: dict[str, int] = {}
    for s in tree.body:
        targets = s.targets if isinstance(s, ast.Assign) else \
            [s.target] if isinstance(s, ast.AnnAssign) else []
        value = getattr(s, "value", None)
        for t in targets:
            if isinstance(t, ast.Name) and value is not None:
                n = len(_words(value))
                if n:
                    out[t.id] = n
    return out


def scan_file(root: Path, rel: str) -> list[Finding]:
    src = (root / rel).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=rel)
    v = _Scan(rel, _constants(tree))
    v.visit(tree)
    return v.out


def scan(root: Path = ROOT, files: Iterable[str] | None = None) -> list[Finding]:
    out: list[Finding] = []
    for rel in (answer_files(root) if files is None else files):
        out.extend(scan_file(root, rel))
    return out


def load(path: Path = RULES_FILE) -> dict:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if set(doc) != {"note", "baseline", "keep"}:
        raise ValueError(f"{path.name}: keys must be note, baseline, keep")
    for entry in doc["keep"]:
        if set(entry) != {"key", "class", "why"} or entry["class"] not in CLASSES \
                or len(str(entry["why"]).strip()) < 20:
            raise ValueError(f"{path.name}: a keep entry is {{key, class in {CLASSES}, why "
                             f"(20+ chars)}}: {entry}")
    return doc


def allowed(doc: dict) -> Counter:
    """How many of each key may exist: the baseline's count plus the keep entries."""
    got = Counter(doc["baseline"])
    got.update(e["key"] for e in doc["keep"])
    return got


def new_findings(findings: list[Finding], doc: dict) -> list[Finding]:
    """The findings beyond what the baseline and the keep list allow, per key."""
    room = allowed(doc)
    out = []
    for f in findings:
        if room[f.key] > 0:
            room[f.key] -= 1
        else:
            out.append(f)
    return out


def explain(new: list[Finding]) -> str:
    lines = [f"{len(new)} new fixed decision rule(s) in the answer path. Who decides? The MODEL "
             "(what data means: a declared field of its output), the PERSON (a preference: "
             "asked with options, remembered), or a fixed rule ONLY for permission, safety or "
             "plumbing (a keep entry in tools/decision-rules.json with its class and why):"]
    lines += [f"  {f.path}:{f.line} [{f.rule}] in {f.where}: {f.text}" for f in new]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--write-baseline", action="store_true")
    args = ap.parse_args(argv)
    found = scan()
    if args.list:
        for f in found:
            print(f"{f.path}:{f.line}\t{f.rule}\t{f.key}")
        return 0
    if args.write_baseline:
        doc = load() if RULES_FILE.exists() else {"note": "", "baseline": [], "keep": []}
        left = Counter(f.key for f in found) - Counter(e["key"] for e in doc["keep"])
        doc["baseline"] = sorted(left.elements())
        RULES_FILE.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n",
                              encoding="utf-8")
        print(f"{len(doc['baseline'])} baseline findings, {len(doc['keep'])} keep entries")
        return 0
    new = new_findings(found, load())
    if new:
        print(explain(new))
        return 1
    print(f"no new fixed decision rule ({len(found)} findings, all known)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
