"""Start-up of the app API: flags -> authenticator + backend -> uvicorn on a checked bind.

Exactly one identity mode is chosen by flags (``operator_api.auth``); there is no default
principal and no default mode:

* ``--mock``: fixture payloads (``operator_api.mock``), a fixture demo identity behind
  dev-login. Loopback or Tailscale bind only.
* ``--dev`` (with the state flags): the real backend with a configured test identity
  (``--dev-ticket-login`` over live state, ``--dev-employee-oid`` over dev state,
  ``--dev-fixture-principal`` over fixture state). Loopback or Tailscale bind only.
* ``--entra-resource FILE`` (with the state flags): the real backend, each request's
  Entra access token verified. Loopback bind only (Caddy terminates TLS in front).

A deploy restarts the API without ever routing a reader to it cold (ARCH-T6,
``deploy/release/plx-release``): Caddy sends ``/api/*`` to 127.0.0.1:8780, and to the
standby's unix socket (``--unix-socket``, in a directory only the API's own user may write:
no stray listener can take its place) when 8780 takes no connection. An API started while
``<PLX_API_HOLD_DIR>/hold-<name>`` exists (``HOLD_DIR``; the deploy writes it; ``name``: the
port, or the socket's directory) opens its port only once warm (``hold_until_ready``), and
on SIGTERM it stops accepting, so the other one takes the next request, and drains: the
requests under way and every Ask answer under way run to their end, at most
``drain_seconds()`` (``PLX_API_DRAIN_SECONDS``, set beside the units' ``TimeoutStopSec``), then
it exits. A reader the switch sends to the other API reads the answer there
(``ask_runs.RemoteRun``). The standby socket is for the real backend only: the mock and the
fixed dev identities are refused on it.
"""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import signal
import threading
import time
from typing import Optional
import sys
from typing import Any


HOLD_DIR = "/run/plx-api"     # hold-<name> here: open that port or socket only once warm
HOLD_MAX_AGE_SECONDS = 900    # past the drain, an older hold file is a deploy's leftover
HOLD_MAX_SECONDS = 180        # held longer (the deploy gives up at 240 s): open it anyway
# (the first pass is cut at ``warm_process.FIRST_PASS_SECONDS``, 25 s: this is the backstop)
GRACE_SECONDS = 180           # the drain when PLX_API_DRAIN_SECONDS is not set (a unit
# installed before 12-15, whose TimeoutStopSec=210 leaves room for no more)
# SIGTERM: how long the requests and Ask answers under way may still run (``drain_seconds``).
# The units set it (deploy/systemd: plx-api.service, plx-api@.service, zz-stop.conf) with
# TimeoutStopSec = it + DRAIN_STOP_MARGIN_SECONDS, one place. 1800 s: Ask answers have no run
# limit; it is every read's own ceiling (operating.runaway.RUNAWAY_SECONDS), and of the 1,018
# Asks kept 11-15..12-15 1,016 took less (p90 255 s, p99 793 s; 7 over 1,200 s). A stop
# waits only as long as something is still running.
DRAIN_ENV = "PLX_API_DRAIN_SECONDS"
DRAIN_STOP_MARGIN_SECONDS = 30   # the worker joins (20 s) and the exit, inside TimeoutStopSec
DRAIN_SAY_SECONDS = 60           # while draining, a line this often
# the Ask runs still under way this long before the drain ends are ended "restart", said to
# their readers (``ask_runs.AskRunRegistry.closing``), before uvicorn cuts their streams
# (12-09: a stream cut there closed with no answer and no error)
ASK_CUT_MARGIN_SECONDS = 15
HOLD_POLL_SECONDS = 0.5
HOLD_SAY_SECONDS = 60         # while held, a line this often
# once warm and before the held port opens, the kept pages' checks and the insights' copies get
# at most this long each (they go on in the background past it): the deploy's minute holds them
AFTER_WARM_SECONDS = 8.0


def drain_seconds(environ: Any = os.environ) -> float:
    """How long a stopping API lets its requests and Ask answers under way run: ``DRAIN_ENV``
    when a positive number of seconds, else ``GRACE_SECONDS`` (an unreadable value is
    logged and the default used)."""
    raw = str(environ.get(DRAIN_ENV, "") or "").strip()
    if not raw:
        return float(GRACE_SECONDS)
    try:
        got = float(raw)
    except ValueError:
        got = -1.0
    if got > 0 and got != float("inf"):
        return got
    logging.getLogger("operator_api").warning(
        '{"api_drain_setting_unreadable": %s, "used": %s}', repr(raw[:40]), GRACE_SECONDS)
    return float(GRACE_SECONDS)


class Drain:
    """After the API stopped serving (its uvicorn returned), whether the process may end: when
    every Ask run here has sent its answer or error (an answer is kept in the work log before
    it is sent), or once ``seconds`` passed since (the runs left then end "restart", said:
    ``AskRunRegistry.interrupt_all``). Never silent while it waits."""

    def __init__(self, runs: Any, seconds: float, clock: Any = time.monotonic) -> None:
        self.runs = runs
        self.seconds = float(seconds)
        self.clock = clock
        self.since: Optional[float] = None
        self.said: Optional[float] = None
        self.was_cut = False
        # a rollback asked for the cut before the stop (``cut_drain`` on a serving API)
        self.urgent = False

    def cut(self) -> None:
        """A rollback (``DRAIN_CUT_SIGNAL``): the drain ends now. The Ask runs still under way
        end "restart", said to their readers and kept as interrupted; a rollback beats an
        answer on the release it takes off."""
        self.was_cut = True
        ended = self.runs.interrupt_all() if self.runs is not None else []
        logging.getLogger("operator_api").warning(
            '{"api_drain_cut": %d}', len(ended or []))

    def done(self) -> bool:
        if self.was_cut:
            return True
        log = logging.getLogger("operator_api")
        now = self.clock()
        live = ([r for r in self.runs.live() if not r.said_end()]
                if self.runs is not None else [])
        if self.since is None:
            self.since = now
            if live:
                self.said = now
                log.info('{"api_draining": %d, "at_most_s": %d}', len(live), self.seconds)
        if not live:
            if self.said is not None:
                log.info('{"api_drained_after_s": %.1f}', now - self.since)
            return True
        if now - self.since >= self.seconds:
            self.runs.interrupt_all()
            return True
        if self.said is not None and now - self.said >= DRAIN_SAY_SECONDS:
            self.said = now
            log.info('{"api_draining": %d, "left_s": %d}', len(live),
                     self.seconds - (now - self.since))
        return False


# plx-release sends this to a stopping API when it rolls back or a switch failed: the drain
# ends now (``cut_drain``) rather than hold the rollback for up to ``drain_seconds()``
DRAIN_CUT_SIGNAL = signal.SIGUSR1


def cut_drain(server: Any, drain: Drain) -> None:
    """A rollback's ``DRAIN_CUT_SIGNAL``. An API stopping ends its drain at once: the runs under
    way end "restart" (said), uvicorn stops waiting for the streams still open and the owner
    loop lets the process end. An API still serving keeps serving and drains nothing at its
    stop (the rollback's restart comes next: the order of the two never matters). Runs on a
    thread of its own (from a signal handler: the registry's locks may be held by the
    interrupted thread)."""
    drain.urgent = True
    if not server.should_exit:
        logging.getLogger("operator_api").warning('{"api_drain_cut_at_stop": true}')
        return

    def run() -> None:
        drain.cut()
        server.force_exit = True
    threading.Thread(target=run, name="plx-drain-cut", daemon=True).start()


def hold_name(port: int, unix_socket: Optional[str]) -> str:
    """What a deploy's hold file names this API by: its socket's directory, else its port."""
    return Path(unix_socket).parent.name if unix_socket else str(port)


def held(name: str, now: Optional[float] = None) -> bool:
    """Whether a deploy asked the API ``name`` (``hold_name``) to open only once warm: its
    hold file exists and is not older than ``HOLD_MAX_AGE_SECONDS`` (a deploy interrupted
    before it removed the file never holds a later start)."""
    path = Path(os.environ.get("PLX_API_HOLD_DIR") or HOLD_DIR) / f"hold-{name}"
    try:
        age = (time.time() if now is None else now) - path.stat().st_mtime
    except OSError:
        return False
    # the deploy writes it before the stop it waits on: the old API's drain comes first
    return age <= HOLD_MAX_AGE_SECONDS + drain_seconds()


def hold_until_ready(backend: Any, stop: Any = None, poll: float = HOLD_POLL_SECONDS,
                     limit: float = HOLD_MAX_SECONDS) -> bool:
    """Start the warm-up now and wait until the backend is ready (``WorkspaceBackend.ready``:
    the known readers' first read-ahead kept under this code version), at most ``limit``
    seconds (the deploy that asked stops an API that is not ready in its own 660 s; past
    ``limit`` nobody is waiting, so the port opens rather than stay shut). The first pass
    itself is time-boxed (``warm_process.FIRST_PASS_SECONDS``), so a slow or stuck read
    never keeps the API unready. True when ready,
    False at the limit or when ``stop`` (an Event) is set first."""
    log = logging.getLogger("operator_api")
    begin = getattr(backend, "start_warm_now", None)
    if callable(begin):
        begin()
    check = getattr(backend, "ready", None)
    started = time.monotonic()
    log.info("holding the port until warm (deploy)")
    said = started
    while callable(check) and not check():
        if time.monotonic() - said >= HOLD_SAY_SECONDS:   # never silent while held
            said = time.monotonic()
            log.info("holding the port: not warm yet after %.0f s", said - started)
        if time.monotonic() - started >= limit:
            log.warning("not warm after %.0f s: opening the port", limit)
            return False
        if stop is not None and stop.wait(poll):
            return False
        if stop is None:
            time.sleep(poll)
    log.info("warm after %.1f s: opening the port", time.monotonic() - started)
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m operator_api serve",
                                     description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--mock", action="store_true", help="fixture payloads (demo/front end)")
    mode.add_argument("--dev", action="store_true",
                      help="DEMO ONLY: a configured test identity; loopback/Tailscale bind")
    mode.add_argument("--entra-resource", help="plx-entra-resource/v1 JSON (production)")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--unix-socket", metavar="PATH",
                        help="serve on this unix socket instead of --port (the deploy's "
                             "standby, plx-api@.service; never --mock or a fixed dev identity)")
    parser.add_argument("--allowed-origin", action="append", default=[],
                        help="browser Origin allowed to POST (default: same host only)")
    parser.add_argument("--insecure-cookie", action="store_true",
                        help="dev/mock over plain http on loopback: cookie without Secure")
    parser.add_argument("--mock-ticket-env", metavar="VAR",
                        help="--mock: sign-in takes the access ticket held in this variable "
                             "(the access-link flow, end to end, over fixtures)")
    parser.add_argument("--mock-step-delay", type=float, default=0.25,
                        help="--mock: seconds between streamed steps (realistic pacing)")
    parser.add_argument("--latency-log", help="append request latency JSON lines here")
    parser.add_argument("--check", action="store_true",
                        help="configuration preflight: parse the flags, check the bind, run "
                             "every start-up check (store, identity configuration) and exit "
                             "0 without serving or starting a worker (plx-release preflight)")
    add_backend_arguments(parser)
    return parser


def add_backend_arguments(parser: argparse.ArgumentParser) -> None:
    from .backend import add_arguments
    add_arguments(parser)


def mock_ticket(expected: str, identity: Any) -> Any:
    """The mock's access ticket: exactly ``expected`` opens the fixture identity."""
    import hmac
    from operating.session_identity import SessionIdentityRefused

    def check(ticket: str) -> Any:
        if not hmac.compare_digest(ticket.encode(), expected.encode()):
            raise SessionIdentityRefused("session_ticket_invalid")
        return identity()
    return check


def _stopping(app: Any) -> None:
    """Shutdown began: long-lived SSE streams close now, and the Ask runs still under way
    just before the grace ends are said cut by the restart (never a silent close)."""
    state = getattr(app, "state", None)
    center = getattr(state, "event_center", None)
    if center is not None:
        center.shutdown()
    runs = getattr(state, "ask_runs", None)
    if runs is not None:
        runs.closing(drain_seconds() - ASK_CUT_MARGIN_SECONDS)


def _make_server(config: Any) -> Any:
    """A uvicorn Server that signals ``app.state.event_center`` to close long-lived SSE
    streams as soon as shutdown starts (before uvicorn waits ``drain_seconds()`` for
    in-flight requests like streaming Ask answers to drain), and the Ask runs still under
    way just before that drain ends are said cut by the restart (``_stopping``)."""
    import uvicorn

    class _Server(uvicorn.Server):
        async def shutdown(self, sockets: Any = None) -> None:
            _stopping(self.config.app)
            await super().shutdown(sockets=sockets)

    return _Server(config)


def main(argv: list[str] | None = None, *, ready: Any = None, fixtures: Any = None,
         planner: Any = None) -> int:
    """``fixtures``/``planner``: the console's fixture world and a scripted planner, passed
    only by tests (as ``case_console.main`` takes them)."""
    from .auth import DevAuth, check_bind, fixture_identity

    parser = build_parser()
    args = parser.parse_args(argv)
    mode = "mock" if args.mock else "dev" if args.dev else "entra"
    try:
        check_bind(args.bind, mode)
    except ValueError:
        parser.error(f"--bind {args.bind} refused in {mode} mode: " +
                     ("loopback only (Caddy fronts the API)" if mode == "entra"
                      else "loopback or a Tailscale address only"))
    if args.unix_socket and (args.mock or getattr(args, "dev_employee_oid", None)
                             or getattr(args, "dev_fixture_principal", None)):
        # Caddy sends readers to the standby socket: it never signs anyone in as a fixed
        # identity or serves fixtures as the Workbench's data
        parser.error("--unix-socket serves readers: not with --mock, --dev-employee-oid or "
                     "--dev-fixture-principal")
    if args.check and args.mock:
        print('{"operator_api_check": "ok", "mode": "mock"}', flush=True)
        return 0
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(name)s %(message)s")
    if args.unix_socket:
        # the deploy's standby serves readers only for the minute of a switch: it reads
        # pages ahead and answers what it is sent, but makes no Ask session ready ahead
        # (each a Claude Code process and a tool host; 12-15: 7 idle ones while it warmed)
        from .simple_ask import ready_sessions_off
        ready_sessions_off("the deploy's standby (--unix-socket)")
    if args.latency_log:
        handler = logging.FileHandler(args.latency_log)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logging.getLogger("operator_api.latency").addHandler(handler)
    def start(backend: Any, auth: Any, auth_config: dict[str, Any]) -> int:
        """Serve ``backend``. A real backend's workspace calls run on this thread
        (``backend.loop``) while uvicorn runs on another; ``ready`` (tests) gets the
        server instead of a socket and stops the backend when done."""
        from .app import create_app
        app = create_app(backend, auth, allowed_origins=frozenset(args.allowed_origin),
                         auth_config=auth_config, secure_cookie=not args.insecure_cookie)
        import threading
        import uvicorn
        where = ({"uds": args.unix_socket} if args.unix_socket
                 else {"host": args.bind, "port": args.port})
        config = uvicorn.Config(app, **where, log_level="warning",
                                access_log=False, proxy_headers=mode == "entra",
                                forwarded_allow_ips="127.0.0.1",
                                timeout_graceful_shutdown=drain_seconds())
        server = _make_server(config)
        from .feedback import start_nightly   # yesterday's feedback digest, once a night
        start_nightly(app.state.feedback)
        warm_known = getattr(backend, "warm_known_domains", None)
        if callable(warm_known):   # the known-domain set, read in the background at start
            warm_known()
        owner_loop = getattr(backend, "loop", None)
        if ready is not None:
            if owner_loop is None:
                ready(server)
                return 0
            threading.Thread(target=ready, args=(server,), daemon=True).start()
            owner_loop()
            return 0
        if owner_loop is not None:   # a real backend: the code fingerprint before a first read
            from . import preload
            preloading = preload.start(getattr(backend, "state_dir", None))
        else:
            preloading = None
        if held(hold_name(args.port, args.unix_socket)):
            if hold_until_ready(backend):
                if preloading is not None:   # the first request finds the status read
                    preloading.join(preload.HOLD_JOIN_SECONDS)
                # the first visit's own checks, run once more over the pages just kept
                after = getattr(backend, "prewarm_checks_after_warm", None)
                if callable(after):
                    try:
                        after(AFTER_WARM_SECONDS)
                    except Exception:  # noqa: BLE001 - the port opens; each visit decides
                        logging.getLogger("operator_api").exception("kept checks failed")
        if not args.unix_socket and owner_loop is not None:
            start = getattr(backend, "start_recurring", None)
            if callable(start):   # the standby never runs them: one process runs each
                start()
            from . import tiles   # saved-question tiles asked again when their data moved
            tiles.start(backend)
        served = (f"unix:{args.unix_socket}" if args.unix_socket
                  else f"http://{args.bind}:{args.port}")
        print(f'{{"operator_api": "{served}", "mode": "{mode}"}}', file=sys.stderr, flush=True)
        if owner_loop is None:
            server.run()
            return 0
        # once it serves no more, the Ask runs whose readers left (or were sent to the other
        # API) still run here to their end: the workspace calls they make run on this loop
        drain = Drain(getattr(app.state, "ask_runs", None), drain_seconds())
        if threading.current_thread() is threading.main_thread():
            # uvicorn on its own thread sets no signal handler: SIGTERM (systemctl stop)
            # closes long-lived SSE streams at once, closes the port and lets real
            # in-flight requests (e.g. streaming Ask answers) drain, then returns; after a
            # rollback's DRAIN_CUT_SIGNAL it drains nothing
            def _on_sigterm(*_: Any) -> None:
                _stopping(app)
                server.should_exit = True
                if drain.urgent:
                    cut_drain(server, drain)
            signal.signal(signal.SIGTERM, _on_sigterm)
            signal.signal(DRAIN_CUT_SIGNAL, lambda *_: cut_drain(server, drain))
        from .zombie_reaper import ZombieReaper, backend_protected_pids
        reaper = ZombieReaper(protected=lambda: backend_protected_pids(backend))
        reaper.start()
        thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
        thread.start()
        logging.getLogger("operator_api").info(
            '{"api_stop_drain_s": %d}', drain.seconds)
        try:
            owner_loop(lambda: not thread.is_alive() and drain.done())
        except KeyboardInterrupt:
            pass
        finally:
            reaper.stop()
            app.state.event_center.shutdown()
            server.should_exit = True
            thread.join(timeout=10)
        return 0

    if args.mock:
        from .mock import MockBackend
        identity = fixture_identity("plx", ["staff:demo"])
        auth = DevAuth(identity, mode="mock")
        if args.mock_ticket_env:
            expected = os.environ.get(args.mock_ticket_env) or ""
            if len(expected) < 16:
                parser.error(f"--mock-ticket-env: {args.mock_ticket_env} holds no ticket "
                             "(16 characters at least)")
            auth = DevAuth(ticket_identity=mock_ticket(expected, identity), mode="mock")
        from . import mock_studio
        backend = MockBackend(step_delay=max(0.0, min(args.mock_step_delay, 2.0)))
        mock_studio.install(backend)
        return start(backend, auth,
                     {"sign_in_available": True,
                      "message": "Demo data: sign in with the demo button."})
    from .backend import run
    return run(parser, args, mode, start, fixtures=fixtures, planner=planner)
