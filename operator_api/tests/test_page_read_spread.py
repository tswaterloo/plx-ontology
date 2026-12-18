"""A record page's reads that wait on many independent tool calls read them side by side
when the page's read is spread, and the page is the same as read one call after another:

* the full page's first (quick) read is spread as the app's own ``?quick=1`` read is: read
  one call after another it held a cold customer's full page 48-149 s live (12-10);
* the margin (``SPREAD_SECTIONS``) is never sent to a section-pool slot while the Ask pool
  can spread it: on a slot its orders were read one by one, a large customer's past the
  slot's 300 s limit, which stopped the slot for the process's life (a full page 543 s);
* the timeline's per-record names and statuses (``label_timeline``) are read side by side,
  in the rows' order, and a spread cut short is no timeline at all (never labelled in part).
"""
from __future__ import annotations

import threading
from concurrent.futures import Future
import unittest.mock
import unittest
from types import SimpleNamespace

from operator_api import backend as be
from operator_api import models as m
from operator_api import page_parts
from operator_api.backend_pages import PAGE_SPREAD
from operator_api.workspace.object_workspace import WORKSPACE_SPREAD

CUSTOMER = 'Customer:sage.ar_customer:{"idcust":"C1"}'
ORDERS = [f'SalesOrder:sage.oe_order_header:{{"ordnumber":"O{i}"}}' for i in range(6)]
STATUS = {oid: ("Shipped" if i % 2 else "open") for i, oid in enumerate(ORDERS)}


class Cards:
    """``plx.object`` of an order: its display and status; which thread asked, kept."""

    def __init__(self) -> None:
        self.threads: list[str] = []

    def call(self, tool: str, args: dict) -> dict:
        assert tool == "plx.object" and args["properties"] == ["status"], (tool, args)
        self.threads.append(threading.current_thread().name)
        oid = args["object_id"]
        if oid.endswith('"O3"}'):
            return {}   # not readable for this reader: no name, no status
        return {"object": {"display": "Order " + oid.rsplit('"', 2)[-2]},
                "values": [{"property": "status", "value": STATUS[oid]}]}


def side_by_side(call, tasks, late):
    """Each task on its own thread (as the Ask pool's workers read them), in any order; a
    task's error raised once every task ended (``serving.fan_out``)."""
    out: list = [None] * len(tasks)
    failed: list = []

    def run(i: int) -> None:
        try:
            out[i] = tasks[i](call)
        except BaseException as error:  # noqa: BLE001 - raised below, as fan_out does
            failed.append(error)
    threads = [threading.Thread(target=run, args=(i,), name=f"worker-{i}")
               for i in reversed(range(len(tasks)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if failed:
        raise failed[0]
    return out


def timeline_page() -> tuple[m.ObjectPage, list[dict]]:
    rows, events = [], []
    for i, oid in enumerate(ORDERS + [ORDERS[1], CUSTOMER]):
        rows.append(m.TimelineEvent(at=f"2026-01-{i + 1:02d}", system="Sage", title="Ordered"))
        events.append({"objects": [{"object_id": CUSTOMER}, {"object_id": oid}]})
    page = m.ObjectPage.model_construct(object_id=CUSTOMER, type="Customer", facts=[],
                                        timeline=rows)
    return page, events


def labelled(spread) -> tuple[list[tuple], Cards]:
    page, events = timeline_page()
    cards = Cards()
    token = PAGE_SPREAD.set(spread)
    try:
        page_parts.label_timeline(SimpleNamespace(_call=cards.call), page, {}, {}, events)
    finally:
        PAGE_SPREAD.reset(token)
    return [(r.at, r.title, r.summary, r.own) for r in page.timeline], cards


class TimelineLabelsSpread(unittest.TestCase):
    def test_spread_labels_the_same_timeline_as_serial(self) -> None:
        serial, one_by_one = labelled(None)
        spread, beside = labelled(side_by_side)
        self.assertEqual(spread, serial)
        # each record read once (the repeated order too), on the pool's threads when spread
        self.assertEqual(len(one_by_one.threads), len(ORDERS))
        self.assertEqual(len(beside.threads), len(ORDERS))
        self.assertTrue(all(t.startswith("worker-") for t in beside.threads))
        # what the rows say: each order's name and status as read, in the rows' order; an
        # order the reader may not read keeps its row unnamed; the record's own row too
        self.assertEqual(serial[0][1:3], ("Ordered: sales order Order O0", "Status: Open"))
        self.assertEqual(serial[1][1:3], ("Ordered: sales order Order O1", "Status: Shipped"))
        self.assertEqual(serial[3][1:3], ("Ordered", None))
        self.assertEqual(serial[6][1:3], ("Ordered: sales order Order O1", "Status: Shipped"))
        self.assertEqual(serial[7][1:3], ("Ordered", None))   # the record's own row
        self.assertEqual(len(serial), len(ORDERS) + 2)

    def test_a_spread_cut_short_is_no_timeline(self) -> None:
        page, events = timeline_page()
        before = [(r.title, r.summary) for r in page.timeline]
        token = PAGE_SPREAD.set(lambda call, tasks, late: [t(call) for t in tasks[:2]])
        try:
            with self.assertRaises(TimeoutError):
                page_parts.label_timeline(SimpleNamespace(_call=Cards().call), page, {}, {},
                                          events)
        finally:
            PAGE_SPREAD.reset(token)
        self.assertEqual([(r.title, r.summary) for r in page.timeline], before)

    def test_a_read_that_fails_fails_the_timeline_spread_or_not(self) -> None:
        def failing(tool, args):
            raise PermissionError("ontology_store_unavailable")
        for spread in (None, side_by_side):
            page, events = timeline_page()
            token = PAGE_SPREAD.set(spread)
            try:
                with self.assertRaises(PermissionError):
                    page_parts.label_timeline(SimpleNamespace(_call=failing), page, {}, {},
                                              events)
            finally:
                PAGE_SPREAD.reset(token)


class FullPageQuickReadSpread(unittest.TestCase):
    """The full page's read (no ``?quick``) runs its first quick read, its plan sections and
    its full read with the walk spread, as the app's ``?quick=1`` read runs."""

    def backend(self, seen: list) -> be.WorkspaceBackend:
        backend = be.WorkspaceBackend.__new__(be.WorkspaceBackend)
        backend.ask_workers = (object(), object(), object())
        backend.ask_jobs, backend.ask_stopped = None, threading.Event()
        backend.sections = object()
        backend.page_cache = SimpleNamespace(store=object())
        backend._serving = lambda reader, name, read, reading=None: read()
        backend._sections_on_pool = lambda *a: (lambda: seen.append(("pool", None, None)))
        backend._sections_ahead = lambda *a: seen.append(("ahead", None, None))
        backend._labelled = lambda reader, page, path: page
        backend.reads = SimpleNamespace(run=lambda reader, job, timeout=None: job(object()))
        return backend

    def read(self, quick: bool) -> list:
        seen: list = []

        def object_page(backend, view, kind, oid, *, quick=False):
            seen.append(("page" if not quick else "quick", WORKSPACE_SPREAD.get() is not None,
                         PAGE_SPREAD.get() is not None))
            return m.ObjectPage(object_id=oid, type=kind, label="C1", summary="",
                                status=m.ObjectStatus(state="ok", text=""), complete=False,
                                freshness=m.Freshness())

        def page_sections(backend, view, kind, oid, sections):
            seen.append(("sections", WORKSPACE_SPREAD.get() is not None,
                         PAGE_SPREAD.get() is not None))
        who = SimpleNamespace(key="u:reader", mode="dev",
                              session=SimpleNamespace(canary=True))
        backend = self.backend(seen)
        with unittest.mock.patch.object(be, "object_page", object_page), \
                unittest.mock.patch.object(be, "page_sections", page_sections):
            backend.object_page(who, "Customer", CUSTOMER, quick=quick)
        return seen

    def test_every_read_of_the_full_page_is_spread(self) -> None:
        self.assertEqual(self.read(quick=False), [
            ("quick", True, True), ("sections", True, True), ("pool", None, None),
            ("page", True, True)])

    def test_the_quick_read_is_spread_as_before(self) -> None:
        self.assertEqual(self.read(quick=True), [("quick", True, True), ("ahead", None, None)])


class WalkWorkersOwnTheWalk(unittest.TestCase):
    """12-16 live: the biggest customer's page read every hop one after another while the
    Ask pool was busy (``fan_out`` cancels the helpers no worker started), 2+ min against
    5-15 s calm, so it was never current within the numbers check's 150 s. With walk workers
    the walk is spread on them, never queued behind a question on the Ask pool."""

    def backend(self, walkers: int) -> "be.WorkspaceBackend":
        import queue
        backend = be.WorkspaceBackend.__new__(be.WorkspaceBackend)
        backend.ask_jobs, backend.ask_stopped = queue.PriorityQueue(), threading.Event()
        backend.ask_workers = [object(), object(), object()]   # every one busy: never drained
        backend.walk_jobs, backend.walk_stopped = queue.PriorityQueue(), threading.Event()
        backend.walk_workers = []
        self.addCleanup(backend.walk_stopped.set)
        for n in range(walkers):
            def drain(name: str = f"walk-{n}") -> None:
                view = SimpleNamespace(_call=lambda tool, args: threading.current_thread().name)
                while not backend.walk_stopped.is_set():
                    try:
                        _p, _s, item = backend.walk_jobs.get(timeout=0.05)
                    except Exception:  # noqa: BLE001 - empty: look again
                        continue
                    if item is None:
                        return
                    future, _reader, job = item
                    if future.set_running_or_notify_cancel():
                        future.set_result(job(view))
            threading.Thread(target=drain, name=f"walk-{n}", daemon=True).start()
            backend.walk_workers.append(object())
        return backend

    def walked(self, walkers: int) -> tuple[list, "be.WorkspaceBackend"]:
        backend = self.backend(walkers)
        walking = threading.Event()

        def task(call):
            name = call("plx.object", {})
            if name.startswith("walk-"):
                walking.set()
            elif walkers:
                walking.wait(5)   # the caller holds its task until a walk worker took one
            return name

        def job(view):
            spread = WORKSPACE_SPREAD.get()
            return spread(lambda tool, args: threading.current_thread().name,
                          [task] * 6, lambda: False)
        who = SimpleNamespace(key="u:reader", mode="dev", session=SimpleNamespace())
        return backend._spread(who, job)(SimpleNamespace()), backend

    def test_the_walk_is_read_on_its_own_workers_while_the_ask_pool_is_busy(self) -> None:
        got, backend = self.walked(2)
        self.assertEqual(len(got), 6)                       # every task read, none dropped
        self.assertTrue({"walk-0", "walk-1"} & set(got))    # on the walk workers too
        self.assertTrue(backend.ask_jobs.empty())           # nothing queued on the Ask pool
        self.assertEqual(len(backend._spreaders()), 3)
        self.assertFalse(be.on_slots("margin", backend._spreaders()))

    def test_without_walk_workers_the_ask_pool_spreads_as_before(self) -> None:
        backend = self.backend(0)
        self.assertEqual(len(backend._spreaders()), 3)
        got, backend = self.walked(0)
        self.assertEqual(len(got), 6)
        self.assertFalse(backend.ask_jobs.empty())          # its helpers were asked there


class Pool:
    """The section pool: which sections were sent to a slot."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def slot_for(self, section, sections):
        return SimpleNamespace(warm=lambda: True)

    def submit(self, slot, key, message, ahead=False):
        self.sent.append(message[3])
        done: Future = Future()
        done.set_result(None)
        return done


class SpreadSectionsNeverOnSlots(unittest.TestCase):
    def sent(self, workers: int, ahead: bool) -> list[str]:
        backend = be.WorkspaceBackend.__new__(be.WorkspaceBackend)
        backend.sections = pool = Pool()
        backend.ask_workers = tuple(object() for _ in range(workers))
        who = SimpleNamespace(key="u:reader", session=SimpleNamespace())
        if ahead:
            backend._sections_ahead(who, "Customer", CUSTOMER)
        else:
            backend._sections_on_pool(who, "Customer", CUSTOMER, be.POOL_SECTIONS)()
        return pool.sent

    def test_the_margin_is_read_spread_never_on_a_slot(self) -> None:
        for ahead in (False, True):
            sent = self.sent(4, ahead)
            self.assertNotIn("margin", sent)
            self.assertIn("trail", sent)   # every other section still on its slot

    def test_without_a_pool_to_spread_on_the_margin_stays_on_its_slot(self) -> None:
        for ahead in (False, True):
            self.assertIn("margin", self.sent(1, ahead))


if __name__ == "__main__":
    unittest.main()
