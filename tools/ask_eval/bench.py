"""bench.py API_ARGS MINT LINK ROOT [IDS]: one run of an Ask question set through the in-process app as the
OWNER eval reader (own session store, nothing sent, never confirms a send), CONC questions at a time.

Item shapes (BENCH_ITEMS = {"items": [...]}):
- {"id", "question", "attach"?: [path]}: one question; writes ROOT/runs/held/<id>.json flat (the answer,
  "run" = tool calls + usage, first_words_s, total_s). attach paths are relative to BENCH_DATA.
- {"id", "turns": [q, ...], "seed"?: [{role, text}]}: one conversation; writes {"id", "turns": [...]},
  each turn as above. History handed to the next turn: the bench's own, as the 12-03..12-11 benches did
  (last 12 turns, 4,000 characters each); stated here because it is the bench's, not the app's.
Recovered 12-14 from /data/scratch/ask-bench-1118/hard20/bench_att.py and
/data/scratch/ask-raw-1210/bench/bench_turns_seed.py (one script for both)."""
import base64, json, os, shlex, sys, time, threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from scripts import eval_generative as eg
from scripts import eval_live_ops as lo


T0 = {}
PROF = []


def profile():
    """PROFILE=1: wall times of the simple Ask's phases and every stream line (scratch)."""
    import operator_api.simple_ask as sa
    import operating.agent_session as ags
    def wrap(mod, name):
        f = getattr(mod, name)
        def g(*a, **k):
            t = time.monotonic(); PROF.append((round(t - T0.get("t", t), 2), name, "start"))
            try:
                return f(*a, **k)
            finally:
                PROF.append((round(time.monotonic() - T0.get("t", t), 2), name, "end"))
        setattr(mod, name, g)
    for n in ("host_for", "scope_digest", "agent_for", "system_prompt", "task", "gate"):
        wrap(sa, n)
    for cls, n in ((ags.ClaudeCodeAgent, "open_session"), (ags.AttachedSession, "turn"),
                   (ags.WarmProcess, "__init__"), (ags.HostGate, "host_ready"), (ags.HostGate, "__init__")):
        wrap(cls, n)
    orig = ags.WarmProcess.turn
    def turn(self, text, timeout, *, on_line=None, stop=None):
        def tee(line):
            try:
                m = json.loads(line); kind = m.get("type")
                if kind == "stream_event":
                    e = m.get("event") or {}; kind = "se:" + str(e.get("type"))
                    if e.get("type") == "content_block_delta":
                        kind += ":" + str((e.get("delta") or {}).get("type"))
                    if e.get("type") == "message_start":
                        u = (e.get("message") or {}).get("usage") or {}
                        kind += f":cr={u.get('cache_read_input_tokens')},cc={u.get('cache_creation_input_tokens')}"
                elif kind == "system":
                    kind += ":" + str(m.get("subtype"))
                elif kind == "result":
                    kind += f":think={(m.get('usage') or {}).get('output_tokens_details')}"
                if not PROF or PROF[-1][1] != kind:
                    PROF.append((round(time.monotonic() - T0.get("t", 0), 2), kind, ""))
            except Exception:
                pass
            if on_line is not None:
                on_line(line)
        return orig(self, text, timeout, on_line=tee, stop=stop)
    ags.WarmProcess.turn = turn


RUNS = {}


def capture():
    """Every simple run's counts by its question (scratch): tool calls (ms, start ms),
    the model's usage (turns, thinking tokens, api ms), so model time and tool time are
    told apart from the box's load."""
    import operator_api.simple_ask as sa
    orig = sa.run
    def run(asker, session, question, *a, **k):
        t = time.monotonic()
        ran = orig(asker, session, question, *a, **k)
        calls = [{"tool": e.get("name"), "ms": e.get("elapsed_ms"), "at": e.get("start_ms"),
                  "err": bool(e.get("is_error")), "args": e.get("arguments") or e.get("input"),
                  "result": str(e.get("result"))} for e in ran.events if e.get("type") == "tool_call"]
        RUNS[question] = {"run_s": round(time.monotonic() - t, 2), "calls": calls,
                          "usage": {k2: v for k2, v in (ran.usage or {}).items()
                                    if isinstance(v, (int, float, str, bool, dict)) and k2 != "result"},
                          "unverified": len(ran.unverified), "stopped": ran.stopped,
                          # ASK6 11-23 (spec 12.8): where an answer's seconds went, so speed
                          # is told from the model: how the session started, tool seconds
                          # (the calls' own), model seconds (the API's), the check's
                          "timing": {"session_start": (ran.usage or {}).get("session_start"),
                                     "spare_miss": (ran.usage or {}).get("spare_miss"),
                                     "tool_s": round(sum((c.get("ms") or 0) for c in calls) / 1000, 2),
                                     "model_s": round(((ran.usage or {}).get("duration_api_ms") or 0) / 1000, 2),
                                     "check_s": ((ran.check or {}).get("seconds") if isinstance(getattr(ran, "check", None), dict) else None)}}
        return ran
    sa.run = run   # results kept whole (M2, ASK4 11-23; was cut to 2,500 chars): the judge checks facts against what was read


def _files_out(backend, recs, dest):
    """The files each answer kept, written beside its answer (ROOT/runs/held/files/<id>/): the run's
    upload desk keeps them in its own made store, in memory, gone when the bench ends (12-15)."""
    desk = getattr(backend, "instruct_uploads", None)
    store = getattr(desk, "store", None)
    for rec in recs:
        for doc in rec.get("documents") or ():
            fid = str(doc.get("download_url") or "").rsplit("/", 1)[-1]
            data = store.file_bytes_by_id(fid) if store is not None and fid else None
            if data is None:
                print("file not written:", doc.get("name"), "(not in the run's store)", flush=True)
                continue
            dest.mkdir(parents=True, exist_ok=True)
            (dest / Path(str(doc.get("name") or fid)).name).write_bytes(data)


def _broken_log(root):
    import logging
    h = logging.FileHandler(os.path.join(root, "broken.log"))
    h.setLevel(logging.WARNING)
    h.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))
    lg = logging.getLogger("operator_api.ask")
    lg.addHandler(h)


def _attached(path):
    """An item's attachment: relative paths are under BENCH_DATA (the staged eval data)."""
    full = path if os.path.isabs(path) else os.path.join(os.environ["BENCH_DATA"], path)
    with open(full, "rb") as fh:
        return fh.read()


def main():
    capture()
    if os.environ.get("PROFILE") == "1":
        profile()
    api_args, mint, link, root = sys.argv[1:5]
    ids = sys.argv[5].split(",") if len(sys.argv) > 5 and sys.argv[5] else None
    out = Path(root) / "runs" / "held"; out.mkdir(parents=True, exist_ok=True)
    _broken_log(root)
    items = json.load(open(os.environ["BENCH_ITEMS"]))["items"]
    if ids:
        items = [i for i in items if i["id"] in ids or i["id"][3:] in ids]
    conc = int(os.environ.get("CONC", "2"))
    email = str(json.loads(os.environ.get("PLX_EVAL_READER") or "{}").get("email") or "")
    state = os.environ.get(lo.real_state_env())
    eg.reader_cleared(email, os.environ, Path(state) if state else None)

    def work(backend, auth):
        from operator_api import models as m
        from scripts.eval_ask_general import answer_text
        # files the Ask keeps go to the run's own folder (copied back with OUT), never the
        # Spark's read-only state copy: run_set.sh names it (PLX_BENCH_UPLOAD_DIR)
        up = os.environ.get("PLX_BENCH_UPLOAD_DIR")
        if up:
            from operating import instruct_files
            Path(up).mkdir(parents=True, exist_ok=True)
            backend.instruct_uploads = instruct_files.UploadDesk(Path(up))
        session = eg.Session(auth, shlex.split(mint), Path(link).expanduser())
        session.login(0)
        if str(getattr(session.reader(), "email", "")).lower() != email.lower():
            raise SystemExit("signed-in reader is not the cleared reader")
        lock = threading.Lock()
        # ASK6 11-23 (spec 14.3 T6): production's ready sessions come from page visits; the
        # bench has none, so the first CONC questions started cold (first words 15-19 s).
        # Make as many ready sessions as the run's concurrency (PLX_ASK_SPARES, at most 4)
        # before the first question, as a page visit does, and wait for them.
        try:
            import operator_api.simple_ask as _sa
            _asker = backend.agent_ask
            for _ in range(min(4, conc)):
                # with the person's own app tools bound, as the live page's warm-up binds
                # them (``simple_ask.ready``): without them a question taken by a warm
                # session had no plx.build_file, plx.skill or plx-give (12-15: no page kept)
                _sa.WARM.prepare(_asker, session.reader().session,
                                 tools=_sa.ask_tools(backend, session.reader()), wait=True)
            print("warmed", _sa.WARM.ready_count(), flush=True)
        except Exception as e:  # noqa: BLE001 - a bench that cannot warm runs cold, said
            print("warm failed:", type(e).__name__, e, flush=True)

        def one(item):
            p = out / f"{item['id']}.json"
            if p.exists():
                return
            single = not item.get("turns")
            turns = [item["question"]] if single else item["turns"]
            conv = f"hx-{item['id']}-{int(time.monotonic()*1000)%10**9}"
            history = list(item.get("seed") or []); recs = []
            for ti, q in enumerate(turns):
                t0 = time.monotonic(); T0["t"] = t0; first = None; final = None; err = None; events = []
                try:
                    with lock:
                        reader = session.reader()
                    att = [m.AskAttachment(name=os.path.basename(a), data=base64.b64encode(_attached(a)).decode())
                           for a in (item.get("attach") or ())] if ti == 0 else []
                    req = m.AskRequest(question=q, conversation_id=conv, attachments=att,
                                       history=[m.HistoryTurn(role=h["role"], text=h["text"][:4000]) for h in history[-12:]])
                    for event, payload in backend.ask(reader, req):
                        dt = round(time.monotonic() - t0, 2)
                        pl = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else payload
                        if event == "token" and first is None and str(pl.get("text") or "").strip():
                            first = dt
                        if event == "answer":
                            final = pl
                        elif event != "token":
                            events.append({"t": dt, "event": event, "msg": (pl or {}).get("message") if isinstance(pl, dict) else None})
                except Exception as e:  # noqa: BLE001 - recorded on the answer as its error, counted by run.sh
                    err = f"{type(e).__name__}: {e}"
                if final is None and err is None:
                    err = "no answer event"
                total = round(time.monotonic() - t0, 2)
                text = answer_text(final) if final else ""
                rec = dict(final or {})
                rec.update({"turn": ti + 1, "question": q, "answered_at": time.strftime("%Y-%m-%d %H:%M"), "run": RUNS.get(q), "first_words_s": first, "total_s": total,
                            "error": err, "events": events, "text": text})
                recs.append(rec)
                history += [{"role": "user", "text": q}, {"role": "assistant", "text": text or "(no answer)"}]
                print(item["id"], ti + 1, first, total, err, flush=True)
            _files_out(backend, recs, out / "files" / item["id"])
            if single:
                rec = recs[0]; rec.pop("turn"); rec.pop("question")
                p.write_text(json.dumps(rec, indent=1, default=str))
            else:
                p.write_text(json.dumps({"id": item["id"], "turns": recs}, indent=1, default=str))

        with ThreadPoolExecutor(conc) as ex:
            list(ex.map(one, items))
        return len(items)
    print(eg.in_process(shlex.split(api_args), work))


if __name__ == "__main__":
    main()
