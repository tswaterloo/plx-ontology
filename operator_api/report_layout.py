"""Binding a designed page (``report_page``) to the answer's checked results: the results a
session read (``sources_from_events``, each read whole again as the person), and a resolver
that prints a reference (``ask_refs``: ``sum(sql://<id>.amount, USD)``,
``sql://<id>#row=0.total``, ``count(sql://<id>)``, arithmetic, ``| N`` decimals), fills a
table of a result (every row; a ``where`` said under it) and draws a chart of a result's
rows or of referenced figures (a waterfall's total computed here), never from a number the
model typed.

It fails closed: a ``from`` that is no result of the answer, a column the result lacks, a
reference that does not resolve, currencies mixed in one series: each is a problem named in
plain words and the page is refused with the list. Every cell and word passes the masking of
made files (``report_model.masked_cell``, the caller's ``clean``). Nothing is cut: a table
holds every row of its result. Evidence: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Optional, Sequence

from operating import report_model as rm

DRAWN = ("bar", "line", "area", "waterfall")   # the chart kinds a report draws
SUFFIX = re.compile(r"^[^\d{}]{1,12}$")   # a figure's unit word ("%", "days"): never a number
_RID = re.compile(r"^(?:sql|doc)://[0-9a-f]{20}$")
# the date a document is issued on, filled by the host: today in the company's time zone
TODAY_REF = re.compile(r"\{\{\s*today\s*\}\}")


def _value(**kw: Any) -> Any:
    from operator_api import ask_refs
    return ask_refs.Value(**kw)


class LayoutRefused(ValueError):
    """The layout cannot be drawn: ``problems`` says each reason."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = list(problems)


@dataclass
class Source:
    """One checked result of the answer, as the report reads it: in plain words what it
    read (``about``: "supplier invoices"), what kind of read it was (``read``: "records",
    "groups", "totals" or "measure", with the measure's name), when, the host's profile and
    every row of its statement (``rows``; ``fetch`` reads them again as the person when
    the answer saw only a page of them)."""
    rid: str
    about: str
    columns: list[str]
    rows: list[list[Any]]
    as_of: Optional[str] = None
    profile: dict[str, Any] = field(default_factory=dict)
    statement: str = ""
    read: str = "records"
    measure: str = ""
    complete: bool = True
    fetch: Optional[Callable[[], tuple[list[str], list[list[Any]]]]] = None

    def all_rows(self) -> list[list[Any]]:
        """Every row of the result (read whole once, when the answer saw part of it)."""
        if not self.complete:
            if self.fetch is None:
                raise LayoutRefused([f"{self.rid}: only part of its rows were read and they "
                                     "cannot be read again here"])
            columns, rows = self.fetch()
            if [str(c) for c in columns] != [str(c) for c in self.columns]:
                raise LayoutRefused([f"{self.rid}: read again, its columns changed"])
            self.rows, self.complete = [list(r) for r in rows], True
        return self.rows


def _found(sources: Mapping[str, Source]) -> dict[str, Any]:
    """The results as ``ask_refs`` reads them: every row known, the host's profile."""
    from operator_api import ask_refs
    return {rid: ask_refs.Result(columns=list(s.columns),
                                 rows={i: list(r) for i, r in enumerate(s.rows)},
                                 profile=dict(s.profile))
            for rid, s in sources.items()}


# ------------------------------------------------------------------------------ values

def _fmt_number(n: Decimal, places: Optional[int], money: bool) -> str:
    if places is not None:
        n = n.quantize(Decimal(1).scaleb(-places))
    elif money:   # to the cent, or to its own places up to 4 (a unit cost is never rounded)
        own = -n.normalize().as_tuple().exponent  # type: ignore[operator]
        n = n.quantize(Decimal(1).scaleb(-min(max(own, 2), 4)))
    elif n != n.to_integral_value():
        n = n.quantize(Decimal("0.01")).normalize()
    text = f"{n:,f}" if n != n.to_integral_value() or places or money else f"{n:,.0f}"
    return text


def compact(n: Decimal) -> Optional[str]:
    """A large figure as a reader takes it in at a glance (7.23M, 1.4B); None under a
    million (shown whole). The exact figure stays beside it (``exact``)."""
    a = abs(n)
    for size, word in ((Decimal(10) ** 9, "B"), (Decimal(10) ** 6, "M")):
        if a >= size:
            q = (n / size).quantize(Decimal("0.01") if a < size * 100 else Decimal("0.1"))
            return f"{q.normalize():f}{word}" if q == q.to_integral_value() else f"{q:f}{word}"
    return None


def figure_value(value: Any, places: Optional[int], suffix: str = "") -> dict[str, Any]:
    """A computed value (``ask_refs.Value``) as a key figure: its exact decimal text, what
    kind it is, its currency, and the words a reader sees (``shown``: compact when it is a
    million or more; ``exact``: every digit)."""
    if value.number is not None:
        money = bool(value.money or value.currency)
        exact = _fmt_number(value.number, places, money)
        short = compact(value.number)
        cur = value.currency if value.currency and rm._CURRENCY_CODE.match(value.currency) \
            else None
        unit = suffix or ("%" if value.unit == "pct" else "")
        out = {"value": str(value.number), "kind": "money" if money else "number",
               "currency": cur, "suffix": unit, "shown": short or exact, "exact": exact}
        return out
    if value.date is not None:
        d = value.date
        return {"value": d.isoformat(), "kind": "date", "currency": None, "suffix": "",
                "shown": f"{d.day} {d.strftime('%b')} {d.year}", "exact": d.isoformat()}
    text = rm.text_of(value.text)
    return {"value": text, "kind": "text", "currency": None, "suffix": "", "shown": text,
            "exact": text}


class _Resolver:
    def __init__(self, sources: Mapping[str, Source], clean: Callable[[str], str],
                 today: dt.date) -> None:
        self.sources = dict(sources)
        self.found = _found(sources)
        self.clean = clean
        self.today = today
        self.problems: list[str] = []
        self.used: list[str] = []   # results the current section reads, in order
        self.dated = False          # the page printed its date of issue ({{today}})
        # where money is in play by the writer's own say (a customer document, or a part
        # that says its currency, data-plx-currency): every figure printed there says what
        # it is (``ask_refs.money_unsaid``), so no amount loses its cents
        self.money_context = False
        # a customer document (a quote, a letter): every amount it prints is in the
        # currency its own record states (``record_currency``), never one the writer says
        self.customer = False
        self.currencies: set[str] = set()

    def problem(self, where: str, why: str) -> None:
        self.problems.append(f"{where}: {why}")

    def _use(self, rid: str) -> None:
        if rid not in self.used:
            self.used.append(rid)

    def issued(self) -> str:
        """The date of issue a page prints for ``{{today}}``: today in the company's time
        zone (the caller's ``today``), as the app writes a date ("6 Dec 2026")."""
        self.dated = True
        return figure_value(_value(date=self.today), None)["shown"]

    def words(self, raw: Any, where: str, bare: Any = ()) -> str:
        """The writer's words with their references printed and masked (never a number
        the model typed: the caller checks the untraced ones); ``{{today}}`` is the date
        of issue; ``bare``: quantity references whose unit a cell beside them prints
        (``ask_refs.unit_beside``)."""
        from operator_api import ask_refs
        if raw is None:
            return ""
        if not isinstance(raw, str):
            self.problem(where, "words are text")
            return ""
        if TODAY_REF.search(raw):
            raw = TODAY_REF.sub(lambda _m: self.issued(), raw)
        for body in ask_refs._REF.findall(raw):
            self.unsaid(body, where)
        printed, bad = ask_refs.print_refs(raw, (), results_only=True, found=self.found,
                                           today=self.today, bare=bare)
        for b in bad:
            self.problem(where, f"the reference {b}")
        for body in ask_refs._REF.findall(raw):
            for rid in ask_refs.results_named(body):
                if rid in self.sources:
                    self._use(rid)
        return re.sub(r"\s+", " ", self.clean(printed)).strip()

    def unsaid(self, body: str, where: str) -> None:
        """A problem when the reference ``body`` prints a number in a money context without
        its format (``ask_refs.money_unsaid``: "185" for an amount of 185.00). A reference
        that does not resolve is said where it is printed, not here."""
        from operator_api import ask_refs
        body = " ".join(str(body or "").split())
        if not ask_refs.results_named(body) or ask_refs.source_mark(body) is not None \
                or ask_refs.block(body, self.found) is not None:
            return
        try:
            got = ask_refs.read_ref(body, self.found, self.today)
        except ask_refs.RefError:
            return
        if self.customer:
            self.record_currency(body, got, where)
        if ask_refs.money_unsaid(got, context=self.money_context):
            self.problem(where, f"{{{{{body}}}}} prints a number where money is in play "
                                "without saying what it is: " + ask_refs.MONEY_FIX)

    def record_currency(self, body: str, got: Any, where: str) -> None:
        """On a customer document, an amount's currency is the one its own record states
        (the amount's money column, or its row's currency): read again without the
        currency the writer named (``| money CAD``, a part's ``data-plx-currency``), and a
        problem when the record states none, or when an amount prints without ``| money``
        (bare, it would say no currency)."""
        from operator_api import ask_refs
        v = got.value
        if v.number is None:
            return
        if got.format != "money":
            if v.money or v.currency:
                self.problem(where, f"{{{{{body}}}}} is an amount: print it as "
                             "{{...|money}}, in its record's currency")
            return
        own = re.sub(r"(\|\s*money)\s+[A-Za-z]{3}\s*$", r"\1", body, flags=re.I)
        try:
            mine = ask_refs.read_ref(own, self.found, self.today).value.currency
        except ask_refs.RefError:
            mine = None
        if not mine:
            self.problem(where, f"{{{{{body}}}}}: the record it reads states no currency "
                         "for that amount, and a customer document never assumes one: "
                         "read the amount with its currency column (its row's currency)")
            return
        self.currencies.add(mine)

    def table_currencies(self, src: "Source", picks: Sequence[tuple[int, str]],
                         columns: Sequence[Mapping[str, Any]], where: str) -> None:
        """``record_currency`` for a table's money columns: every row's amount in the
        currency its own row states."""
        from operator_api import ask_refs
        res = self.found.get(src.rid)
        for k, (i, head) in enumerate(picks):
            if columns[k]["type"] != "money" or res is None:
                continue
            col = src.columns[i]
            got = {ask_refs.row_currency(res, row, col) for row in src.all_rows()
                   if i < len(row) and row[i] is not None}
            if None in got or not got:
                self.problem(where, f"column {head!r}: a row's record states no currency "
                             "for its amount, and a customer document never assumes one: "
                             "read the amounts with their currency column")
            self.currencies |= {c for c in got if c}

    def ref(self, raw: Any, where: str, *, printed: bool = False
            ) -> Optional[tuple[Any, Optional[int]]]:
        """One reference's value (``printed``: a figure the page prints as words, checked
        for its format where money is in play; a chart's point or a drawing's size is
        drawn, formatted by the chart)."""
        from operator_api import ask_refs
        body = str(raw or "").strip()
        if body.startswith("{{") and body.endswith("}}"):
            body = body[2:-2].strip()
        if body == "today":   # the date of issue (``issued``), never a result's figure
            self.issued()
            return _value(date=self.today), None
        if not body:
            self.problem(where, "a figure names the result it comes from (ref); none given")
            return None
        named = ask_refs.results_named(body)
        if not named:
            self.problem(where, f"{body!r} reads no result: a figure is a reference into a "
                                "result of this answer, never a typed number")
            return None
        try:
            got = ask_refs.value_of(body, self.found, self.today)
        except ask_refs.RefError as exc:
            self.problem(where, f"{{{{{body}}}}} does not resolve: {exc}")
            return None
        if printed:
            self.unsaid(body, where)
        for rid in named:
            self._use(rid)
        return got

    def source(self, raw: Any, where: str) -> Optional[Source]:
        rid = str(raw or "").strip()
        if not _RID.match(rid):
            self.problem(where, "from names a result of this answer (sql://<id>)")
            return None
        src = self.sources.get(rid)
        if src is None:
            self.problem(where, f"{rid} is not a result of this answer")
            return None
        self._use(rid)
        return src

    # -------------------------------------------------------------------------- blocks


    def chart(self, raw: Any, where: str) -> Optional[dict[str, Any]]:
        from operator_api import charts as ch
        if not isinstance(raw, Mapping):
            self.problem(where, "a chart is an object")
            return None
        title = self.words(raw.get("title"), where)
        if raw.get("points") is not None or raw.get("series") is not None:
            return self._points_chart(raw, title, where)
        src = self.source(raw.get("from"), where)
        if src is None:
            return None
        if str(raw.get("type") or "").lower() not in DRAWN:
            self.problem(where, "a report draws " + ", ".join(DRAWN) + " charts")
            return None
        rename = self.rename(raw.get("rename"), where)
        if rename is None:
            return None
        spec = {k: v for k, v in raw.items() if k not in ("from", "title", "note", "rename",
                                                           "order")}
        try:
            drawn = ch.build(spec, src.columns, src.all_rows(), title=title, as_of=src.as_of,
                             sql=src.statement or None)
        except ch.NotDrawn as why:
            self.problem(where, f"the chart can't be drawn: {why}")
            return None
        if drawn.get("panels"):
            self.problem(where, "small multiples are not drawn in a report: one chart each")
            return None
        drawn["labels"] = [self.label(x, rename) for x in drawn.get("labels") or ()]
        for s in drawn.get("series") or ():
            s["name"] = self.label(s.get("name"), rename)
        order = raw.get("order")
        if order is not None:
            if not isinstance(order, list):
                self.problem(where, "order lists the labels in the order to draw them")
                return None
            want = [self.label(x, rename) for x in order]
            idx = sorted(range(len(drawn["labels"])), key=lambda i: (
                want.index(drawn["labels"][i]) if drawn["labels"][i] in want else len(want), i))
            drawn["labels"] = [drawn["labels"][i] for i in idx]
            for s in drawn.get("series") or ():
                s["values"] = [s["values"][i] for i in idx]
        drawn.pop("sql", None)   # the statement is evidence, never on the page
        return {"kind": "chart", "chart": drawn, "note": self.words(raw.get("note"), where)}

    def rename(self, raw: Any, where: str) -> Optional[dict[str, str]]:
        """The words a reader reads for a stored value (a code, a view's name): words only,
        never a number (a value holding a digit keeps its own form)."""
        if raw is None:
            return {}
        if not isinstance(raw, Mapping) or not all(isinstance(v, str) for v in raw.values()):
            self.problem(where, "rename maps a stored value to the words to show for it")
            return None
        for k, v in raw.items():   # a number in the words is one the stored value holds
            if set(re.findall(r"\d+", v)) - set(re.findall(r"\d+", str(k))):
                self.problem(where, f"rename of {k!r} adds a number the value does not hold")
                return None
        return {"" if k in ("null", "None") else str(k): self.words(v, where)
                for k, v in raw.items()}

    def label(self, raw: Any, rename: Mapping[str, str]) -> str:
        key = "" if raw is None else rm.text_of(raw)
        if key in rename:
            return rename[key]
        return rm.masked_cell(self.clean(key)) if key else "Not recorded"

    def _points_chart(self, raw: Mapping[str, Any], title: str, where: str
                      ) -> Optional[dict[str, Any]]:
        kind = str(raw.get("type") or "bar").lower()
        if kind not in ("bar", "waterfall"):
            self.problem(where, "a chart of figures is a bar or a waterfall")
            return None
        series_in = raw.get("series") if raw.get("series") is not None else [
            {"name": "", "points": raw.get("points")}]
        if not isinstance(series_in, list) or not series_in or \
                (kind == "waterfall" and len(series_in) != 1):
            self.problem(where, "a chart of figures has points (or, a bar, series of points)")
            return None
        labels: list[str] = []
        series, all_cur = [], set()
        for k, ser in enumerate(series_in, 1):
            points = ser.get("points") if isinstance(ser, Mapping) else None
            if not isinstance(points, list) or len(points) < 2:
                self.problem(where, "a chart of figures has at least two points a series")
                return None
            values, currencies, names = [], set(), []
            for n, p in enumerate(points, 1):
                w = f"{where}, series {k}, point {n}"
                if not isinstance(p, Mapping) or not str(p.get("label") or "").strip():
                    self.problem(w, "a point has a label and a ref")
                    return None
                got = self.ref(p.get("ref"), w)
                if got is None:
                    return None
                v = got[0]
                if v.number is None:
                    self.problem(w, "a point is a number")
                    return None
                names.append(self.words(p.get("label"), w))
                values.append(v.number)
                currencies.add(v.currency or "")
            stated = {c for c in currencies if c}
            if len(stated) > 1 or (stated and "" in currencies):
                self.problem(where, "a series is in one currency ("
                             + ", ".join(sorted(stated)) + " given): one series per currency")
                return None
            if labels and names != labels:
                self.problem(where, "every series has the same point labels, in order")
                return None
            labels = names
            cur = next(iter(stated), None)
            all_cur.add(cur)
            series.append({"name": self.words(ser.get("name"), where) or cur or title,
                           "values": [float(v) for v in values],
                           "exact": [str(v) for v in values], "currency": cur})
        if len(all_cur) > 1 and any(not s["name"] or s["name"] == title for s in series):
            self.problem(where, "series in different currencies are each named")
            return None
        currency = next(iter(all_cur)) if len(all_cur) == 1 else None
        values = [Decimal(x) for x in series[0]["exact"]]
        chart: dict[str, Any] = {
            "kind": kind, "title": title, "x": "", "labels": labels, "series": series,
            "currency": currency, "rows": len(labels), "partial": False,
            "spec": {"horizontal": bool(raw.get("horizontal"))}}
        if kind == "waterfall":
            total = sum(values, Decimal(0))
            chart["total"] = {"label": self.words(raw.get("total_label") or "Total", where),
                              "value": float(total), "exact": str(total)}
        return {"kind": "chart", "chart": chart, "note": self.words(raw.get("note"), where)}


    def _money_columns(self, src: Source, picks: Sequence[tuple[int, str]],
                       declared: Sequence[tuple[Any, Any]],
                       columns: Sequence[Mapping[str, Any]]) -> list[str]:
        """The table's number columns printed where money is in play without a type (the
        writer's ``type``, or a money column of a view): the same rule as a reference's
        (``ask_refs.money_unsaid``), read off the result's own columns and rows."""
        from operator_api import ask_refs
        res = self.found.get(src.rid)
        if res is None:
            return []
        out = []
        for k, (i, head) in enumerate(picks):
            ctype = declared[k][0] if k < len(declared) else None
            if ctype is not None or columns[k]["type"] not in ("integer", "number"):
                continue
            col = src.columns[i]
            if ask_refs._money_col(res, col) or ask_refs.is_quantity(res, col) \
                    or ask_refs._infer_col_unit(col) == "pct":
                continue
            if self.money_context or any(ask_refs.row_currency(res, row, col)
                                         for row in src.all_rows()):
                out.append(head)
        return out

    def table(self, raw: Any, where: str) -> Optional[dict[str, Any]]:
        if not isinstance(raw, Mapping):
            self.problem(where, "a table is an object")
            return None
        src = self.source(raw.get("from"), where)
        if src is None:
            return None
        src_rows = list(src.all_rows())
        where_said: Any = None
        where_raw = raw.get("where")
        if where_raw is not None:
            # the rows of the result the table is about, said under it (never a silent cut)
            if not isinstance(where_raw, Mapping) or not where_raw or \
                    any(k not in src.columns for k in where_raw):
                self.problem(where, "where maps result columns to the value each row holds")
                return None
            keep = [r for r in src_rows if all(
                rm.text_of(r[src.columns.index(k)]) == rm.text_of(v) for k, v in where_raw.items())]
            if not keep:
                self.problem(where, "no row of the result holds those values")
                return None
            where_said = (len(keep), len(src_rows), dict(where_raw))
            src_rows = keep
        whole = rm._masked_section(rm.reading_order(rm.section_from_statement({
            "columns": [self.clean(c) for c in src.columns],
            "rows": [[self.clean(v) if isinstance(v, str) else v for v in r]
                     for r in src_rows],
            "profile": src.profile})))
        names = [self.clean(c) for c in src.columns]
        chosen = raw.get("columns")
        picks: list[tuple[int, str]] = []
        declared: list[tuple[Any, Any]] = []
        if chosen is None:
            picks = [(names.index(c["name"]), c["name"]) for c in whole["columns"]]
        elif not isinstance(chosen, list) or not chosen:
            self.problem(where, "columns is a list of {column, name}")
            return None
        else:
            for n, c in enumerate(chosen, 1):
                col = c.get("column") if isinstance(c, Mapping) else c
                if not isinstance(col, str) or self.clean(col) not in names:
                    self.problem(f"{where}, column {n}", f"the result has no column {col!r}")
                    return None
                head = c.get("name") if isinstance(c, Mapping) else None
                ctype = c.get("type") if isinstance(c, Mapping) else None
                if ctype is not None and ctype not in rm.TYPES:
                    self.problem(f"{where}, column {n}", "type is one of " + ", ".join(rm.TYPES))
                    return None
                picks.append((names.index(self.clean(col)), self.words(head, where) or col))
                declared.append((ctype, c.get("currency") if isinstance(c, Mapping) else None))
        at = {c["name"]: i for i, c in enumerate(whole["columns"])}
        idx = [at[names[i]] for i, _ in picks]
        columns = [{**whole["columns"][j], "name": head} for j, (_, head) in zip(idx, picks)]
        rows = [[r[j] for j in idx] for r in whole["rows"]]
        unsaid = self._money_columns(src, picks, declared, columns)
        if unsaid:
            self.problem(where, ", ".join(repr(c) for c in unsaid) + (
                " is a number" if len(unsaid) == 1 else " are numbers") + " where money is in "
                "play, and the table does not say what " + ("it is" if len(unsaid) == 1 else
                                                           "they are") + ": list the table's "
                "columns and give each number its type: \"type\": \"money\" for an amount "
                "(printed to the cent, grouped; \"currency\" when its rows state none), "
                "\"integer\" or \"number\" for a count or measure, \"id\" for a code or year")
            return None
        for k, (ctype, cur) in enumerate(declared):   # the writer's type for a column
            if ctype and ctype != columns[k]["type"]:
                columns[k] = rm.column(columns[k]["name"], ctype, cur)
                for row in rows:
                    row[k] = rm.masked_cell(rm.typed_cell(row[k], ctype))
        if self.customer:
            self.table_currencies(src, picks, columns, where)
        totals = {str(k): whole["totals"][str(j)] for k, j in enumerate(idx)
                  if str(j) in (whole.get("totals") or {})}
        rename = self.rename(raw.get("rename"), where)
        if rename is None:
            return None
        if rename:
            rows = [[rename.get("" if c is None else rm.text_of(c), c)
                     if (c is None or isinstance(c, str)) and columns[i]["type"] in ("text", "id")
                     else c for i, c in enumerate(r)] for r in rows]
        said = ""
        if where_said:
            heads = {names[i]: head for i, head in picks}
            n_keep, n_all, pairs = where_said
            said = (f"{n_keep:,} of the {n_all:,} rows read, those where "
                    + " and ".join(f"{heads.get(k, k)} is {rm.text_of(v)}"
                                   for k, v in pairs.items()) + ".")
        title = self.words(raw.get("title"), where)
        return {"kind": "table", "title": title, "columns": columns, "rows": rows,
                "totals": totals, "totals_note": " ".join(
                    x for x in (said, whole.get("totals_note") or "") if x),
                "from": src.rid, "all_columns": len(whole["columns"]),
                "full": whole if len(idx) < len(whole["columns"]) else None}


def _instant(stamp: Any) -> dt.datetime:
    """A result's as-of (an ISO date or time, with or without its zone) as a moment."""
    text = str(stamp or "").strip().replace("Z", "+00:00")
    try:
        got = dt.datetime.fromisoformat(text)
    except ValueError:
        day = rm.iso_day(text)
        got = dt.datetime.fromisoformat(day) if day else dt.datetime(1, 1, 2)
    return got if got.tzinfo else got.replace(tzinfo=dt.timezone.utc)


def when(stamp: Any) -> str:
    """When the data was read, as the reader's clock says it: "4 Dec 2026, 8:10 PM ET" (a
    bare date: "4 Dec 2026"). The data's own time, never the time a page is drawn."""
    from zoneinfo import ZoneInfo
    text = str(stamp or "").strip()
    if not text:
        return ""
    if rm.iso_day(text) == text[:10] and len(text) <= 10:
        return rm.shown(text, {"type": "date"})
    moment = _instant(text)
    if moment.year < 1900:   # not a time we can read: said as written, never a crash
        return text
    at = moment.astimezone(ZoneInfo("America/New_York"))
    hour = at.strftime("%I").lstrip("0") or "12"
    return f"{at.day} {at.strftime('%b')} {at.year}, {hour}:{at.strftime('%M %p')} ET"


def _source_line(src: Source) -> dict[str, Any]:
    """A result as the quiet line under a section: what it read and how, and when."""
    return {"rid": src.rid, "about": src.about, "read": src.read, "measure": src.measure,
            # the evidence's statement: kept for the workbook's Sources tab, never on a page
            "statement": src.statement,
            "records": int(src.profile.get("rows") or len(src.rows))
            if isinstance(src.profile.get("rows"), int) else len(src.rows),
            "as_of": src.as_of}


def source_words(s: Mapping[str, Any]) -> str:
    """One source as a reader reads it: what was read, how, and when ("Supplier invoices:
    15 records, as of 4 Dec 2026, 8:10 PM ET"; "Sales orders: the agreed Open sales orders
    figure, counted over every record, ..."). A count or total is never said as "1 record"."""
    about = rm.text_of(s.get("about")).strip() or "Business records"
    about = about[:1].upper() + about[1:]
    n = int(s.get("records") or 0)
    read = s.get("read") or "records"
    if read == "measure":
        what = (f"the agreed {rm.text_of(s.get('measure'))} figure, " if s.get("measure")
                else "an agreed figure, ") + "worked out over every record"
    elif read == "totals":
        what = "totals worked out over every record"
    elif read == "groups":
        what = f"totals by group ({n:,} {'group' if n == 1 else 'groups'})"
    else:
        what = f"{n:,} {'record' if n == 1 else 'records'}"
    out = f"{about}: {what}"
    if s.get("as_of"):
        out += ", as of " + when(s["as_of"])
    return out


def shown_number(value: Any, *, currency: Optional[str] = None) -> str:
    """A chart value as its label prints it (grouped, money to the cent)."""
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return rm.text_of(value)
    return _fmt_number(d, None, bool(currency))


def _top_level_group_by(sql: str) -> bool:
    """Whether the statement's outermost SELECT groups (GROUP BY at depth 0), read by SQL
    grammar (``sql_work.tokens``), never from words of a question."""
    from operating import sql_work
    depth, words = 0, []
    for t in sql_work.tokens(sql) or []:
        if t.kind == "punct" and t.text == ")":
            depth -= 1
        elif t.kind == "punct" and t.text == "(":
            depth += 1
        elif depth == 0 and t.kind == "word":
            words.append(t.text.lower())
    return any(a == "group" and b == "by" for a, b in zip(words, words[1:]))


def _one_row(sql: str) -> bool:
    """Whether the statement returns one row by SQL's own rule: its outermost SELECT has no
    GROUP BY and calls an aggregate (not inside a subquery, not a window), so every row it
    reads is summed into one. Read by grammar (``sql_work.tokens``)."""
    from operating import sql_work
    from operator_api.ask_refs import _AGGREGATES
    toks = sql_work.tokens(sql) or []
    depth, sub_depth, words, agg, window = 0, [], [], False, False
    prev = None
    for t in toks:
        if t.kind == "punct" and t.text == "(":
            depth += 1
        elif t.kind == "punct" and t.text == ")":
            if sub_depth and sub_depth[-1] == depth:
                sub_depth.pop()
            depth -= 1
        elif t.kind == "word":
            w = t.text.lower()
            if w == "select" and prev is not None and prev.kind == "punct" and prev.text == "(":
                sub_depth.append(depth)
            elif depth == 0:
                words.append(w)
            if not sub_depth and w in _AGGREGATES:
                agg = True
            if not sub_depth and w == "over":
                window = True
        prev = t
    grouped = any(a == "group" and b == "by" for a, b in zip(words, words[1:]))
    return agg and not window and not grouped and "union" not in words


def _union_of_totals(sql: str) -> bool:
    """A UNION whose every branch is one row of totals (each row of it a total)."""
    from operating import sql_work
    toks = sql_work.tokens(sql) or []
    depth, parts, cur = 0, [], []
    for t in toks:
        if t.kind == "punct" and t.text == "(":
            depth += 1
        elif t.kind == "punct" and t.text == ")":
            depth -= 1
        if depth == 0 and t.kind == "word" and t.text.lower() in ("union", "all"):
            if t.text.lower() == "union":
                parts.append(cur)
                cur = []
            continue
        cur.append(t.text)
    parts.append(cur)
    return len(parts) > 1 and all(_one_row(" ".join(p)) for p in parts)


def _read_time(got: Mapping[str, Any]) -> Optional[str]:
    """When a result's rows were read: the read's own time (``data_as_of``: the standby's
    replay time or the primary's now), else the tables' build stamp."""
    read = got.get("data_as_of")
    if isinstance(read, Mapping) and read.get("as_of"):
        return str(read["as_of"])
    if isinstance(read, str) and read:
        return read
    built = got.get("as_of")
    return str(built) if isinstance(built, str) and built else None


def sources_from_events(events: Sequence[Mapping[str, Any]],
                        read_all: Callable[[str], Mapping[str, Any]]) -> dict[str, Source]:
    """The answer's ``plx.sql`` results as report sources: what each read (its views in
    words), how (records, groups, totals or a named measure), as of when, its profile and
    the rows the answer saw; ``read_all(statement)`` reads every row again as the person
    (``doc_tables.read_all`` through their door) when a table or chart needs more than the
    answer saw."""
    from operator_api import ask_refs
    out: dict[str, Source] = {}
    for event in events:
        for got in ask_refs.results_of(event):
            if str(got["result"]).startswith(("sql://", "doc://")):
                _add_source(out, event, got, read_all)
    return out


def _add_source(out: dict[str, Source], event: Mapping[str, Any], got: Mapping[str, Any],
                read_all: Callable[[str], Mapping[str, Any]]) -> None:
    """One result of an event as a report source (``sources_from_events``)."""
    from operator_api import ask_refs
    from operator_api.simple_ask import _cell_text, _worked
    rid = str(got["result"])
    cols = [_cell_text(c) or "" for c in got.get("columns") or ()]
    shown = {}
    for row in got.get("rows") or ():
        m = re.search(r"#row=([0-9]+)$", str(row.get("cite") or "")) \
            if isinstance(row, Mapping) else None
        if m and isinstance(row.get("cells"), list):
            shown[int(m.group(1))] = [ask_refs._plain(c) for c in row["cells"]]
    src = out.get(rid)
    if src is not None:   # another page of the same result
        for i in sorted(shown):
            if i == len(src.rows):
                src.rows.append(shown[i])
        total = src.profile.get("rows")
        src.complete = isinstance(total, int) and len(src.rows) >= total
        return
    if ask_refs.is_quote(event):
        # a priced quote draft's document (``quote_api.quote_results``): every row given,
        # worked out by the draft (no statement to read again)
        out[rid] = Source(rid=rid, about=_cell_text(got.get("about")) or "a quote draft",
                          columns=cols, rows=[shown[i] for i in sorted(shown)],
                          as_of=_read_time(got),
                          profile=dict(got.get("profile") or {}), read="records",
                          complete=True)
        return
    if str(got["result"]).startswith("doc://"):
        # a table read from a document (an invoice PDF, a spreadsheet): its rows as read,
        # said as the document it came from
        rows = [shown[i] for i in sorted(shown)]
        total = got.get("row_count")
        label = _cell_text(got.get("name")) or "a document"
        out[rid] = Source(rid=rid, about=label, columns=cols, rows=rows, as_of=None,
                          profile=dict(got.get("profile") or {}), read="records",
                          complete=isinstance(total, int) and len(rows) >= total)
        return
    query, measure = _worked(event, got)
    args = ask_refs._event_args(event)
    profile = dict(got.get("profile") or {}) if isinstance(got.get("profile"), Mapping) else {}
    rows = [shown[i] for i in sorted(shown) if i == sorted(shown).index(i)]
    total = profile.get("rows")
    if isinstance(got.get("measure"), Mapping):
        read = "measure"
    elif ask_refs.one_aggregate_row(got, args) or (query and _one_row(query)):
        read = "totals"
    elif query and _union_of_totals(query):
        read = "groups"   # each row a total of its own (a UNION of one-row totals)
    elif query and _top_level_group_by(query):
        read = "groups"
    else:
        read = "records"
    views = [str(v) for v in got.get("views") or ()]
    about = ", ".join(v.replace("_", " ") for v in views) or "business records"

    def fetch(q: Optional[str] = query) -> tuple[list[str], list[list[Any]]]:
        if not q:
            raise LayoutRefused([f"{rid}: its statement is not known, so its rows "
                                 "cannot be read again"])
        whole = read_all(q)
        return ([str(c) for c in whole.get("columns") or ()],
                [list(r) for r in whole.get("rows") or ()])
    out[rid] = Source(
        rid=rid, about=about, columns=cols, rows=rows,
        as_of=_read_time(got), profile=profile,
        statement=query or "", read=read,
        measure=str((measure or {}).get("name") or "") if read == "measure" else "",
        complete=isinstance(total, int) and len(rows) >= total, fetch=fetch)
