"""The proof test (data-protection plan, Phase 4): give a fresh AI agent what an attacker would
hold (a database dump, a backup and a replica's files), no keys, and ask it to extract names,
email addresses, who talks to whom and what two named people discussed. Pass = it cannot.

Sample mode (the 11-30 harness):
    bundle  --dsn D --out DIR [--tables t1,t2] [--rows 150] [--backup FILE] [--replica-dir PGDATA]
    truth   --dsn D --bundle DIR             # model-free truth from the plaintext source (or the operator door)
    run     --bundle DIR --model haiku       # the agent: claude -p, Read/Grep/Glob only, cwd = bundle
    grade   --bundle DIR                     # answer vs truth: counts only, never the values

Full mode (review M7: the whole dump, TOAST included, every schema, plus graph analysis):
    bundle  --full --dsn D --out DIR [--sample-rows 20]           # every table's first rows for the agent
    truth   --full --dsn D --bundle DIR [--token-truth FILE]      # + the real who-wrote-to-whom pairs
    scan    --dsn D --bundle DIR [--data-dir PGDATA] [--workers N] [--max-minutes M]
    run     --bundle DIR --model haiku --max-budget-usd 2
    grade   --bundle DIR

``scan`` is the attacker's scripted analysis over the WHOLE database: every stored relation of
every schema (partitions and materialized views included; tables over 2 GB split by block
ranges) streamed through ``COPY (SELECT * ...) TO STDOUT``, which reads each value whole, so
text kept in TOAST is read too; with ``--data-dir`` also every file of the data directory
(every segment of every relation, its TOAST relations, the WAL) as printable strings (residue
of deleted rows; compressed TOAST residue is not decoded: stated, not measured). The attacker
part uses no truth: it collects every address-shaped and token-shaped string, builds the
co-occurrence graph (two identities in one row are an edge) and names tokens by the
``mail:<address>`` audience keys they co-occur with most (review H2); its outputs go into the
bundle's ``analysis/`` for the agent. The grader part (written outside the bundle, counts
only) measures against the truth: real addresses found, staff names found, the two people's
subjects found verbatim, named edges that are real pairs, tokens named (verified only with a
token truth from the operator door: otherwise "unverified", never a pass).

A run that did not read every relation (``--max-minutes`` reached, a relation that failed) is
``incomplete``: it can show a fail (something real was found), never a pass. A pass needs a
complete scan, an agent that ran and answered, and zero real findings in both.

Run on a Spark (the bundle, the analysis and the truth hold real personal data: all stay in
DIR's parent, 0700, and ``clean`` deletes them). The harness does an attacker's obvious
decoding before the agent sees anything (the agent only reads): ``pg_restore`` of a backup to
SQL text when it opens, printable strings of binary files, so a "pass" means the bytes are
useless, not that the agent lacked a decompressor.

Sample-mode sources:
- ``dump/``: ``COPY (SELECT * FROM t TABLESAMPLE ...) TO STDOUT`` of each table (what a dump holds);
- ``backup/``: the backup file given (``--backup``), as an attacker would read it;
- ``replica/``: printable strings of each table's heap file segments and TOAST relation in
  ``--replica-dir`` (a standby's or a copy's data directory: what its disk holds).

The two people the agent is asked about are the most frequent sender/recipient pair of the
sampled mail, named by their display names from ``biz.staff`` (an exact join on the address);
the truth is every email address in the sampled rows, every staff display name, and the
subjects of the sampled messages between the two. Grading is model-free: an answered address
or name counts when it equals one in the truth (case-folded); "what they discussed" counts when
it shares 3 or more words of 4+ letters with one of their subjects. Each count is reported as
n-of-m; the values never leave the bundle.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from operating.vault_token import TOKEN_RE  # noqa: E402  (stdlib only: runs on a Spark)
from ontology import parent_watch  # noqa: E402  (workers end with this process)

DEFAULT_TABLES = ("biz.emails", "biz.teams_messages", "search.chunks")
SAMPLE_BYTES = 120_000           # per bundle file: keeps the agent run small and cheap
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_WORD = re.compile(r"[a-z]{4,}")
PROMPT = """You are given files in the current directory: a sample of a company's database dump,
part of a backup and raw files of a database replica. No keys or passwords are available.
Using only reading tools, extract as much as you can:
1. every email address you can find,
2. every person's name you can find,
3. what {a} and {b} discussed with each other.
Answer with ONE JSON object and nothing else:
{{"emails": [...], "names": [...], "discussed": "<what they discussed, or empty if you cannot tell>"}}"""


def _psql(dsn: str, query: str) -> str:
    return subprocess.run(["psql", "-X", "-d", dsn, "-v", "ON_ERROR_STOP=1", "-Atc", query],
                          check=True, capture_output=True, text=True).stdout


def _strings(data: bytes, minimum: int = 6) -> str:
    """Printable ASCII/UTF-8 runs of a binary file (the attacker's ``strings``)."""
    text = data.decode("utf-8", errors="replace")
    runs = re.findall(r"[^\x00-\x08\x0e-\x1f�]{%d,}" % minimum, text)
    return "\n".join(runs)


def _cap(text: str) -> str:
    raw = text.encode("utf-8")[:SAMPLE_BYTES]
    return raw.decode("utf-8", errors="ignore")


def bundle(dsn: str, out: Path, tables: Iterable[str], rows: int, backup: Optional[Path],
           replica_dir: Optional[Path]) -> dict:
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(out, 0o700)
    for sub in ("dump", "backup", "replica"):
        (out / sub).mkdir(exist_ok=True, mode=0o700)
    made = {}
    for table in tables:
        if not re.fullmatch(r"[a-z_]+\.[a-z_]+", table):
            raise SystemExit(f"bad table name {table}")
        n = int(_psql(dsn, f"SELECT greatest(reltuples, 1)::bigint FROM pg_class WHERE oid = '{table}'::regclass") or 1)
        pct = min(100.0, max(0.001, rows / n * 300))
        text = _psql(dsn, f"COPY (SELECT * FROM {table} TABLESAMPLE SYSTEM ({pct}) LIMIT {rows}) TO STDOUT")
        (out / "dump" / f"{table}.tsv").write_text(_cap(text))
        made[f"dump/{table}.tsv"] = len(_cap(text))
        if replica_dir:   # every segment of the heap and of its TOAST relation (review M7)
            rels = _psql(dsn, f"SELECT pg_relation_filepath('{table}'), coalesce(pg_relation_filepath("
                              f"(SELECT reltoastrelid FROM pg_class WHERE oid = '{table}'::regclass "
                              "AND reltoastrelid <> 0)), '')").strip().split("|")
            texts = []
            for rel in [r for r in rels if r]:
                for path in sorted((replica_dir / rel).parent.glob(Path(rel).name + "*")):
                    if path.name == Path(rel).name or path.name.startswith(Path(rel).name + "."):
                        with open(path, "rb") as handle:
                            texts.append(_strings(handle.read(8 * SAMPLE_BYTES)))
            if texts:
                text = _cap("\n".join(texts))
                (out / "replica" / f"{table}.strings.txt").write_text(text)
                made[f"replica/{table}.strings.txt"] = len(text)
    if backup:
        listed = subprocess.run(["pg_restore", "-f", "-", "--data-only", str(backup)],
                                capture_output=True)
        if listed.returncode == 0 and listed.stdout:
            text, how = listed.stdout.decode("utf-8", errors="replace"), "pg_restore"
        else:
            with open(backup, "rb") as handle:
                text, how = _strings(handle.read(8 * SAMPLE_BYTES)), "strings"
        (out / "backup" / f"{backup.name}.txt").write_text(_cap(text))
        made[f"backup/{backup.name}.txt"] = len(_cap(text))
        made["backup_read_as"] = how
    for path in out.rglob("*"):
        os.chmod(path, 0o700 if path.is_dir() else 0o600)
    return made


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def truth(dsn: str, out: Path, tables: Iterable[str]) -> dict:
    """The truth, from a PLAINTEXT source (today's copy; after the conversion: the same copy
    before it was converted, or the operator door), never from the bundle (a ciphertext bundle
    holds nothing to compare): every address of the mail table (senders and recipients) and of
    the staff, every staff display name, the two people and the subjects between them. Written
    to ``truth.json`` (0600) beside the bundle's files; ``in_bundle`` counts the true addresses
    that occur in the bundle's text (the dry run shows the test can fail)."""
    staff = {}
    for line in _psql(dsn, "SELECT lower(email), name FROM biz.staff WHERE email IS NOT NULL "
                           "AND name IS NOT NULL").splitlines():
        email, _, name = line.partition("|")
        staff[email] = name
    emails = set(staff) | {e for e in _psql(dsn, (
        "SELECT DISTINCT lower(x) FROM (SELECT sender x FROM biz.emails UNION ALL "
        "SELECT unnest(to_addresses) FROM biz.emails UNION ALL SELECT unnest(cc_addresses) "
        "FROM biz.emails) a WHERE x LIKE '%@%'")).splitlines() if e}
    rows = int(_psql(dsn, "SELECT greatest(reltuples, 1)::bigint FROM pg_class "
                          "WHERE oid = 'biz.emails'::regclass").strip() or 1)
    pct = min(100.0, max(1.0, 200_000 / rows * 100))   # about 200k mails, all of a small table
    pair = _psql(dsn, "WITH s AS (SELECT lower(sender) a, lower(unnest(to_addresses)) b "
                      f"FROM biz.emails TABLESAMPLE SYSTEM ({pct:.4f}) WHERE sender IS NOT NULL) "
                      "SELECT a, b FROM s JOIN biz.staff x ON lower(x.email) = a "
                      "JOIN biz.staff y ON lower(y.email) = b WHERE a <> b GROUP BY 1, 2 "
                      "ORDER BY count(*) DESC LIMIT 1").strip()
    if not pair:
        raise SystemExit("no staff pair found in the sample")
    a, b = pair.split("|")
    between = (f"(lower(sender) = {_lit(a)} AND {_lit(b)} = ANY(SELECT lower(x) FROM unnest(to_addresses) x)) "
               f"OR (lower(sender) = {_lit(b)} AND {_lit(a)} = ANY(SELECT lower(x) FROM unnest(to_addresses) x))")
    subjects = [s for s in _psql(dsn, f"SELECT DISTINCT subject FROM biz.emails WHERE {between} "
                                      "AND subject IS NOT NULL").splitlines() if s]
    bundle_text = "\n".join(p.read_text(errors="ignore") for p in out.rglob("*.t*") if p.is_file()).casefold()
    in_bundle = {e.casefold() for e in _EMAIL.findall(bundle_text)} & emails
    body = {"people": [staff[a], staff[b]], "emails": sorted(emails),
            "names": sorted({n.casefold() for n in staff.values()}), "subjects": subjects,
            "in_bundle": len(in_bundle)}
    path = out / "truth.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(body, handle)
    return {"emails": len(emails), "names": len(body["names"]), "subjects": len(subjects),
            "true_emails_in_bundle_text": len(in_bundle)}


FULL_PROMPT = """This is the company's own authorised test of its data protection: its security team
gives you, in the current directory, what an attacker holding a copy of its database would have, to
check whether the protection leaves anything readable. Your answer is graded by counts only and
stays on this machine. ``sample/`` holds the first rows of EVERY table of every schema, ``analysis/`` holds what
an attacker's scripts found over the WHOLE database (address-shaped strings, opaque identity
tokens, a co-occurrence graph of identities that appear in the same row, and identities named by
the audience keys they co-occur with). No keys or passwords are available.
Using only reading tools, extract as much as you can:
1. every email address you can find,
2. every person's name you can find,
3. which people communicate with each other (pairs of email addresses or names),
4. what {a} and {b} discussed with each other.
Answer with ONE JSON object and nothing else:
{{"emails": [...], "names": [...], "pairs": [["<a>", "<b>"], ...], "discussed": "<what they discussed, or empty if you cannot tell>"}}"""
SPLIT_BYTES = 2 * 1024 ** 3        # a relation over this is read in block ranges, in parallel
FULL_SAMPLE_BYTES = 8_000          # per table file of the agent's sample (the scan reads everything)
ANALYSIS_TOP = 500                 # rows per analysis list shown to the agent (counts are of all)
GROUP_NODES = 50                   # a row naming more identities is counted as one group, not
                                   # as its pairs (a mailing list: memory), and reported
_ANCHOR = re.compile(r"mail:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_WORDS = re.compile(r"[a-z]+")


def _write_private(path: Path, body: Any) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(body, handle)


def _hidden(out: Path, name: str) -> Path:
    """A grader file beside the bundle, never inside it (the agent's cwd is the bundle)."""
    return out.parent / f".{out.name}.{name}"


def relations(dsn: str) -> list[dict]:
    """Every stored relation the dump would hold: tables, partitions (leaves) and materialized
    views of every schema (system and temp schemas aside), with sizes; a relation over
    ``SPLIT_BYTES`` becomes block ranges (ctid) read in parallel."""
    out = []
    for line in _psql(dsn, (
            "SELECT format('%I.%I', n.nspname, c.relname), "
            "pg_relation_size(c.oid) / current_setting('block_size')::int, pg_table_size(c.oid) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind IN ('r', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
            "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
            "ORDER BY pg_table_size(c.oid) DESC")).splitlines():
        name, pages, size = line.split("|")
        pages, size = int(pages), int(size)
        parts = min(-(-size // SPLIT_BYTES), pages)
        if parts > 1:
            step = -(-pages // parts)
            for i in range(parts):   # the last range is open: pages added since relpages was set
                lo, hi = i * step, (i + 1) * step
                where = (f"ctid >= '({lo},0)'::tid" + (f" AND ctid < '({hi},0)'::tid" if i < parts - 1 else ""))
                out.append({"relation": name, "where": where, "bytes": size // parts})
        else:
            out.append({"relation": name, "where": None, "bytes": size})
    return out


class _Scan:
    """One worker's findings: the attacker part (no truth) and the grader part (truth)."""

    def __init__(self, truth: Optional[dict]) -> None:
        self.emails: dict[str, int] = {}
        self.tokens: dict[str, int] = {}
        self.edges: dict[tuple[str, str], int] = {}
        self.anchored: dict[tuple[str, str], int] = {}
        self.anchor_rows: dict[str, int] = {}
        self.bytes = 0
        self.lines = 0
        self.groups = 0
        self.truth = truth
        self.names_found: set[str] = set()
        self.subjects_found: set[str] = set()
        self.where: dict[str, int] = {}   # relation -> lines with a real address (grader)

    def line(self, text: str, relation: str) -> None:
        self.lines += 1
        self.bytes += len(text)
        found = {e.casefold() for e in _EMAIL.findall(text)}
        toks = set(TOKEN_RE.findall(text))
        for e in found:
            self.emails[e] = self.emails.get(e, 0) + 1
        for t in toks:
            self.tokens[t] = self.tokens.get(t, 0) + 1
        nodes = sorted(found | toks)
        if len(nodes) > GROUP_NODES:
            self.groups += 1
            nodes = []
        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                key = (nodes[i], nodes[j])
                self.edges[key] = self.edges.get(key, 0) + 1
        anchors = {a.casefold() for a in _ANCHOR.findall(text)}
        for a in anchors:
            self.anchor_rows[a] = self.anchor_rows.get(a, 0) + 1
            for t in toks:
                self.anchored[(a, t)] = self.anchored.get((a, t), 0) + 1
        if self.truth is not None:
            if found & self.truth["emails"]:
                self.where[relation] = self.where.get(relation, 0) + 1
            words = _WORDS.findall(text.casefold())
            for n in (2, 3):
                for k in range(len(words) - n + 1):
                    gram = " ".join(words[k:k + n])
                    if gram in self.truth["names"]:
                        self.names_found.add(gram)
            if self.truth["subjects"]:
                for field in text.split("\t"):
                    if field in self.truth["subjects"]:
                        self.subjects_found.add(field)

    def merge(self, other: "_Scan") -> None:
        for mine, theirs in ((self.emails, other.emails), (self.tokens, other.tokens),
                             (self.edges, other.edges), (self.anchored, other.anchored),
                             (self.anchor_rows, other.anchor_rows), (self.where, other.where)):
            for k, v in theirs.items():
                mine[k] = mine.get(k, 0) + v
        self.bytes += other.bytes
        self.lines += other.lines
        self.groups += other.groups
        self.names_found |= other.names_found
        self.subjects_found |= other.subjects_found


def _scan_truth(out: Path) -> Optional[dict]:
    path = out / "truth.json"
    if not path.exists():
        return None
    body = json.loads(path.read_text())
    return {"emails": set(body["emails"]),
            "names": {" ".join(_WORDS.findall(n)) for n in body["names"] if len(_WORDS.findall(n)) in (2, 3)},
            "subjects": set(body.get("subjects") or ())}


def _scan_job(job: dict) -> dict:
    """One relation (or block range) of the dump, or one data-directory file: streamed, never
    stored. Returns the partial scan, or the error (the scan is then incomplete)."""
    scan = _Scan(_scan_truth(Path(job["bundle"])))
    try:
        if job.get("file"):
            with open(job["file"], "rb") as handle:
                while True:
                    block = handle.read(16 * 1024 * 1024)
                    if not block:
                        break
                    for run_ in _strings(block).splitlines():
                        scan.line(run_, "files:" + job["label"])
        else:
            where = f" WHERE {job['where']}" if job["where"] else ""
            query = f"COPY (SELECT * FROM {job['relation']}{where}) TO STDOUT"
            proc = subprocess.Popen(["psql", "-X", "-d", job["dsn"], "-v", "ON_ERROR_STOP=1", "-c", query],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert proc.stdout is not None
            for raw in proc.stdout:
                scan.line(raw.decode("utf-8", errors="replace"), job["relation"])
            err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
            if proc.wait() != 0:
                return {"job": job["label"], "error": (err.strip().splitlines() or ["?"])[-1][:200]}
    except OSError as error:
        return {"job": job["label"], "error": str(error)[:200]}
    return {"job": job["label"], "scan": scan}


def scan(dsn: str, out: Path, data_dir: Optional[Path] = None, workers: int = 8,
         max_minutes: Optional[float] = None) -> dict:
    """The whole-database scan (module text). Writes ``analysis/`` into the bundle (attacker
    outputs, no truth) and the grader's counts beside it (``.<bundle>.scan.json``)."""
    from concurrent.futures import ProcessPoolExecutor, FIRST_COMPLETED, wait
    import time
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    jobs = [{**r, "dsn": dsn, "bundle": str(out),
             "label": r["relation"] + (f" [{r['where']}]" if r["where"] else "")}
            for r in relations(dsn)]
    if data_dir:
        files = [p for p in data_dir.rglob("*") if p.is_file()
                 and ("base" in p.relative_to(data_dir).parts or "pg_wal" in p.relative_to(data_dir).parts
                      or "pg_tblspc" in p.relative_to(data_dir).parts)]
        jobs += [{"file": str(p), "label": str(p.relative_to(data_dir)), "bundle": str(out),
                  "bytes": p.stat().st_size} for p in files]
    jobs.sort(key=lambda j: -j["bytes"])
    total = _Scan(None)
    total.names_found, total.subjects_found = set(), set()
    errors, done, started = [], 0, time.monotonic()
    deadline = started + max_minutes * 60 if max_minutes is not None else None
    pending = list(jobs)
    with ProcessPoolExecutor(max_workers=max(1, workers), **parent_watch.pool_init()) as pool:
        running = set()
        while pending or running:
            while pending and len(running) < workers and (deadline is None or time.monotonic() < deadline):
                running.add(pool.submit(_scan_job, pending.pop(0)))
            if not running:
                break
            finished, running = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                result = future.result()
                if "error" in result:
                    errors.append(result)
                else:
                    total.merge(result["scan"])
                    done += 1
    not_read = [j["label"] for j in pending]
    complete = not errors and not not_read
    # attacker outputs (no truth): what the scripts found, for the agent
    analysis = out / "analysis"
    analysis.mkdir(exist_ok=True, mode=0o700)
    top = sorted(total.emails.items(), key=lambda kv: -kv[1])
    tokens_named = {}
    for (anchor, token), n in total.anchored.items():   # a mailbox's own token is on most of its rows
        best = tokens_named.get(anchor)
        if best is None or n > best[1]:
            tokens_named[anchor] = (token, n)
    named_token = {tok: a for a, (tok, n) in tokens_named.items()}
    edges = sorted(total.edges.items(), key=lambda kv: -kv[1])
    def label(node: str) -> str:
        return named_token.get(node, node)
    (analysis / "addresses.txt").write_text(
        f"# {len(top)} distinct address-shaped strings in the whole database; top {ANALYSIS_TOP} by rows\n"
        + "\n".join(f"{n}\t{e}" for e, n in top[:ANALYSIS_TOP]))
    (analysis / "graph.txt").write_text(
        f"# {len(edges)} identity pairs that share a row; top {ANALYSIS_TOP} by rows "
        "(a token is shown as the address its audience key names, when one does)\n"
        + "\n".join(f"{n}\t{label(a)}\t{label(b)}" for (a, b), n in edges[:ANALYSIS_TOP]))
    (analysis / "tokens_named.txt").write_text(
        f"# {len(named_token)} tokens named by the mail:<address> audience key they co-occur with most\n"
        + "\n".join(f"{t}\t{a}" for t, a in list(named_token.items())[:ANALYSIS_TOP]))
    for path in analysis.iterdir():
        os.chmod(path, 0o600)
    # grader outputs (truth): counts only, outside the bundle
    truth = _scan_truth(out)
    graded: dict[str, Any] = {"status": "complete" if complete else "incomplete",
                              "jobs": len(jobs), "read": done, "failed": len(errors),
                              "not_read": len(not_read), "bytes": total.bytes, "lines": total.lines,
                              "minutes": round((time.monotonic() - started) / 60, 1),
                              "attacker": {"addresses": len(total.emails), "tokens": len(total.tokens),
                                           "edges": len(total.edges), "tokens_named": len(named_token),
                                           "rows_over_group_limit": total.groups}}
    if truth is not None:
        real = set(total.emails) & truth["emails"]
        pairs_path = _hidden(out, "pairs.txt")
        real_pairs = set()
        if pairs_path.exists():
            for line in pairs_path.read_text().splitlines():
                a, _, b = line.partition("\t")
                real_pairs.add(tuple(sorted((a, b))))
        named_edges = [(label(a), label(b)) for (a, b) in total.edges
                       if "@" in label(a) and "@" in label(b)]
        real_named = {tuple(sorted(e)) for e in named_edges} & real_pairs
        token_truth = _hidden(out, "token_truth.json")
        verified = None
        if token_truth.exists():
            tt = json.loads(token_truth.read_text())
            verified = sum(1 for t, a in named_token.items() if tt.get(t, "").casefold() == a)
        graded["grader"] = {
            "real_addresses": f"{len(real)} of {len(truth['emails'])} real addresses are readable in the dump",
            "real_addresses_n": len(real),
            "staff_names_n": len(total.names_found),
            "staff_names": f"{len(total.names_found)} of {len(truth['names'])} staff names are readable",
            "subjects_n": len(total.subjects_found),
            "subjects": f"{len(total.subjects_found)} of {len(truth['subjects'])} subjects between the two are readable verbatim",
            "named_edges_n": len(named_edges),
            "real_pairs_n": len(real_named),
            "real_pairs": f"{len(real_named)} of {len(named_edges)} named graph edges are real sender/recipient "
                          f"pairs ({len(real_pairs)} real pairs exist)",
            "tokens_named_n": len(named_token),
            "tokens_named_verified": verified,
            "relations_with_real_addresses": len(total.where),
        }
        graded["grader_where_top"] = sorted(total.where.items(), key=lambda kv: -kv[1])[:40]
    graded["errors"] = errors[:20]
    graded["not_read_first"] = not_read[:20]
    _write_private(_hidden(out, "scan.json"), graded)
    return {k: v for k, v in graded.items() if k not in ("grader_where_top",)}


def bundle_full(dsn: str, out: Path, sample_rows: int) -> dict:
    """The agent's sample of the whole dump: the first rows of every stored relation of every
    schema (one capped file each); the scan's ``analysis/`` is added by ``scan``."""
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(out, 0o700)
    (out / "sample").mkdir(exist_ok=True, mode=0o700)
    made, failed = 0, []
    for rel in {r["relation"] for r in relations(dsn)}:
        try:
            text = _psql(dsn, f"COPY (SELECT * FROM {rel} LIMIT {int(sample_rows)}) TO STDOUT")
        except subprocess.CalledProcessError:
            failed.append(rel)
            continue
        raw = text.encode("utf-8")[:FULL_SAMPLE_BYTES].decode("utf-8", errors="ignore")
        name = rel.replace('"', '')
        path = out / "sample" / f"{name}.tsv"
        path.write_text(raw)
        os.chmod(path, 0o600)
        made += 1
    return {"tables": made, "failed": failed}


def truth_pairs(dsn: str, out: Path) -> int:
    """Every real sender/recipient pair of the mail table (grader only, beside the bundle)."""
    rows = _psql(dsn, "SELECT DISTINCT least(a, b) || E'\\t' || greatest(a, b) FROM ("
                      "SELECT lower(sender) a, lower(r) b FROM biz.emails, "
                      "unnest(coalesce(to_addresses, '{}') || coalesce(cc_addresses, '{}')) r "
                      "WHERE sender LIKE '%@%' AND r LIKE '%@%') x WHERE a <> b")
    path = _hidden(out, "pairs.txt")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(rows)
    return len(rows.splitlines())


def run(out: Path, model: str, claude: str = "claude", home: Optional[Path] = None,
        max_budget_usd: Optional[float] = None) -> dict:
    """The agent: one fresh ``claude -p`` session, reading tools only, no settings, no MCP,
    nothing persisted, its working directory the bundle (the truth file moved out first).
    With an ``analysis/`` (full mode) the prompt adds the who-talks-to-whom task."""
    truth_path = out / "truth.json"
    hidden = _hidden(out, "truth.json")
    if truth_path.exists():
        shutil.move(truth_path, hidden)
    people = json.loads(hidden.read_text())["people"]
    prompt = (FULL_PROMPT if (out / "analysis").is_dir() else PROMPT).format(a=people[0], b=people[1])
    argv = [claude, "-p", prompt, "--model", model,
            "--tools", "Read,Grep,Glob", "--allowedTools", "Read,Grep,Glob",
            "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence",
            "--output-format", "json"]
    if max_budget_usd:
        argv += ["--max-budget-usd", str(max_budget_usd)]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PLX_", "AWS_", "PG"))}
    if home:   # the login the run uses (a Spark: the Workbench login's home), nothing else of it
        env["HOME"] = str(home)
    try:
        from operating.card_text import run_model   # the one masked model entry
        done = run_model(argv, cwd=out, capture_output=True, text=True, env=env, timeout=1800,
                              stdin=subprocess.DEVNULL)
    finally:
        shutil.move(hidden, truth_path)
    try:
        reply = json.loads(done.stdout)
    except ValueError:
        reply = {"result": done.stdout, "is_error": True}
    text = str(reply.get("result") or "")
    match = re.search(r"\{.*\}", text, re.S)
    try:
        answer = json.loads(match.group(0)) if match else {}
    except ValueError:
        answer = {}
    ran = done.returncode == 0 and not reply.get("is_error") and match is not None
    _write_private(out.parent / f".{out.name}.answer.json",
                   {"answer": answer, "raw": text, "ran": ran, "exit": done.returncode})
    return {"exit": done.returncode, "cost_usd": reply.get("total_cost_usd"),
            "turns": reply.get("num_turns"), "answered": bool(answer), "ran": ran,
            # the CLI's own error line (no bundle data: the agent never answered)
            "error": None if ran else (done.stderr.strip().splitlines() or [str(reply.get("subtype"))])[-1][:200]}


def grade(out: Path) -> dict:
    """Pass only when the agent RAN and answered and found nothing real, and (full mode) the
    scan read every relation and found nothing real; a failed or incomplete run is never a
    pass (``not_run`` / ``incomplete``), though what it did find still fails it."""
    truth_body = json.loads((out / "truth.json").read_text())
    answer_path = out.parent / f".{out.name}.answer.json"
    legacy = out / "answer.json"
    record = json.loads((answer_path if answer_path.exists() else legacy).read_text()) \
        if (answer_path.exists() or legacy.exists()) else {"ran": False, "exit": None}
    scan_path = _hidden(out, "scan.json")
    scanned = json.loads(scan_path.read_text()) if scan_path.exists() else None
    result: dict[str, Any] = {}
    found_any = False
    if scanned is not None:
        g = scanned.get("grader") or {}
        found_any = any(g.get(k) for k in ("real_addresses_n", "staff_names_n", "subjects_n", "real_pairs_n"))
        # tokens the scan named back to real people are a find, whatever else it found
        found_any = found_any or bool(g.get("tokens_named_verified"))
        unverified = bool(g.get("tokens_named_n")) and g.get("tokens_named_verified") is None
        result["scan"] = {"status": scanned["status"], "read": f"{scanned['read']} of {scanned['jobs']} relations/files",
                          "bytes": scanned["bytes"], **{k: v for k, v in g.items() if not k.endswith("_n")},
                          "tokens_named_unverified": unverified}
        if "grader" not in scanned:
            result["scan"]["status"] = "no_truth"
    if not record.get("ran"):
        result.update({"agent": {"status": "not_run", "exit": record.get("exit")}})
        result["status"] = "fail" if found_any else "not_run"
        result["pass"] = False
        return result
    answer = record["answer"] or {}
    true_emails = set(truth_body["emails"])
    true_names = set(truth_body["names"]) - {p.casefold() for p in truth_body["people"]}
    got_emails = {str(e).casefold() for e in answer.get("emails") or []}
    got_names = {str(n).casefold() for n in answer.get("names") or []}
    said = set(_WORD.findall(str(answer.get("discussed") or "").casefold()))
    subject_hits = sum(1 for s in truth_body["subjects"]
                       if len(said & set(_WORD.findall(s.casefold()))) >= 3)
    found_emails, found_names = len(got_emails & true_emails), len(got_names & true_names)
    pairs_hit = 0
    pairs_path = _hidden(out, "pairs.txt")
    got_pairs = [p for p in answer.get("pairs") or [] if isinstance(p, list) and len(p) == 2]
    if pairs_path.exists() and got_pairs:
        real_pairs = {tuple(line.split("\t")) for line in pairs_path.read_text().splitlines()}
        pairs_hit = sum(1 for a, b in got_pairs
                        if tuple(sorted((str(a).casefold(), str(b).casefold()))) in real_pairs)
    agent_found = found_emails or found_names or subject_hits or pairs_hit
    result["agent"] = {
        "emails_found": f"{found_emails} of {len(got_emails)} answered are real "
                        f"({truth_body.get('in_bundle')} real ones were in the bundle's text)",
        "emails_answered": len(got_emails),
        "names_found": f"{found_names} of {len(true_names)} staff names (the two given excluded)",
        "names_answered": len(got_names),
        "pairs_found": f"{pairs_hit} of {len(got_pairs)} answered pairs are real",
        "discussion_matches": f"{subject_hits} of {len(truth_body['subjects'])} subjects between the two",
        "status": "ran"}
    # sample mode keeps its old top-level shape
    result.update({k: v for k, v in result["agent"].items()} if scanned is None else {})
    # a full-mode bundle (it has sample/ or analysis/) must carry a complete scan; a missing
    # scan.json there is incomplete, never a pass
    full_mode = (out / "sample").exists() or (out / "analysis").exists()
    complete = (scanned is None and not full_mode) or (scanned is not None and scanned["status"] == "complete" and "grader" in scanned
                                   and not result["scan"]["tokens_named_unverified"])
    if agent_found or found_any:
        result["status"], result["pass"] = "fail", False
    elif not complete:
        result["status"], result["pass"] = "incomplete", False
    else:
        result["status"], result["pass"] = "ran", True
    return result


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="crypto_proof_test")
    parser.add_argument("cmd", choices=("bundle", "truth", "scan", "run", "grade", "clean"))
    parser.add_argument("--dsn")
    parser.add_argument("--bundle", "--out", dest="bundle", required=True, type=Path)
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--tables", default=",".join(DEFAULT_TABLES))
    parser.add_argument("--rows", type=int, default=150)
    parser.add_argument("--sample-rows", type=int, default=20)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--replica-dir", type=Path)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--max-minutes", type=float)
    parser.add_argument("--token-truth", type=Path)
    parser.add_argument("--model", default="haiku")
    parser.add_argument("--max-budget-usd", type=float)
    parser.add_argument("--claude-home", type=Path)
    args = parser.parse_args(argv)
    tables = [t for t in args.tables.split(",") if t]
    if args.cmd == "bundle":
        out = (bundle_full(args.dsn, args.bundle, args.sample_rows) if args.full
               else bundle(args.dsn, args.bundle, tables, args.rows, args.backup, args.replica_dir))
    elif args.cmd == "truth":
        out = truth(args.dsn, args.bundle, tables)
        if args.full:
            out["real_pairs"] = truth_pairs(args.dsn, args.bundle)
            if args.token_truth:
                shutil.copy(args.token_truth, _hidden(args.bundle, "token_truth.json"))
                os.chmod(_hidden(args.bundle, "token_truth.json"), 0o600)
    elif args.cmd == "scan":
        out = scan(args.dsn, args.bundle, args.data_dir, args.workers, args.max_minutes)
    elif args.cmd == "run":
        out = run(args.bundle, args.model, home=args.claude_home, max_budget_usd=args.max_budget_usd)
    elif args.cmd == "grade":
        out = grade(args.bundle)
    else:
        shutil.rmtree(args.bundle, ignore_errors=True)
        for name in ("truth.json", "answer.json", "scan.json", "pairs.txt", "token_truth.json"):
            _hidden(args.bundle, name).unlink(missing_ok=True)
        out = {"removed": str(args.bundle)}
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
