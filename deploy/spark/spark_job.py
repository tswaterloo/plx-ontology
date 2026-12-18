"""Runs ON a Spark: the one entry for every job the box sends (docs/spark-protocol.md).

``python3 -I ~/plx-job/b-<code>/spark_job.py``; the first stdin line is the job's envelope.
It is checked (spark_protocol.open_envelope: protocol, schemas, this bundle on disk, start
deadline, the box's signature against this Spark's allowed signers, replay) and only then is
its job type's handler run, with nothing but the envelope's validated inputs. A refusal runs
nothing and exits EXIT_REFUSED. Whatever happens, the last stderr line is the result envelope
(``plx-job-result {...}``) for the box to check.

The envelope is read from fd 0 exactly as framed (its header line, then its stated length), so
a streaming job's own bytes after it (embed_worker, ocr_worker, doc_worker) stay unread for the
worker it starts. Nothing of the envelope (a run's
variables can hold an access token) is written to disk or printed.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import spark_protocol as sp  # noqa: E402

HOME = Path.home()
TESTS = HOME / "plx-tests"
RUN_FILES = HOME / "plx-run" / "files"
SEEN = HOME / sp.JOB_DIR / "seen"


class Failed(Exception):
    """The handler could not produce its result (said in the result's error)."""


def read_envelope(fd: int = 0) -> str:
    """The framed envelope on fd (``spark_protocol.frame``), read exactly: its header line one
    byte at a time, then its stated length in large reads, so nothing after it is consumed.
    A missing or unknown header, or an envelope cut short, is Refused."""
    head = bytearray()
    while len(head) < 80:
        b = os.read(fd, 1)
        if not b or b == b"\n":
            break
        head += b
    proto, _, size = head.decode("ascii", errors="replace").partition(" ")
    if proto not in sp.KNOWN_PROTOCOLS:
        raise sp.Refused(f"no envelope: unknown protocol header {proto[:40]!r}")
    if not size.isdigit():
        raise sp.Refused("no envelope: its length is not a number")
    want, body = int(size), bytearray()
    while len(body) < want:
        got = os.read(fd, min(want - len(body), 1 << 20))
        if not got:
            raise sp.Refused("envelope cut short")
        body += got
    if os.read(fd, 1) != b"\n":
        raise sp.Refused("envelope not followed by its newline")
    return body.decode("utf-8", errors="replace")


def child(argv: list[str], *, stdin: Any = None, env: Optional[dict] = None, cwd: Optional[str] = None,
          stdout: Any = None, stderr: Any = None, feed: Optional[bytes] = None) -> int:
    """Run argv to its end, passing TERM/INT/HUP on to it (the box ending a run)."""
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE if feed is not None else stdin, env=env,
                            cwd=cwd, stdout=stdout, stderr=stderr)
    forwarded = {}
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        forwarded[sig] = signal.signal(sig, lambda s, _f: proc.send_signal(s))
    try:
        if feed is not None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(feed)
                proc.stdin.close()
            except OSError:
                pass
        rc = proc.wait()
    finally:
        for sig, old in forwarded.items():
            signal.signal(sig, old)
    return rc if rc >= 0 else 128 - rc


def mem_available_gb() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1048576
    raise Failed("MemAvailable unreadable")


def scope_works() -> bool:
    try:
        return subprocess.run(["systemd-run", "--user", "--scope", "-q", "true"], capture_output=True,
                              timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# --- handlers: (inputs, envelope) -> (exit code, result) ----------------------------------------

def scope_limits(mem_gb: int, reserve_gb: int, cap_gb: Optional[int], high_percent: int) -> tuple[int, int]:
    """A run's MemoryMax and MemoryHigh (GB): what is available less the reserve, at most the
    caller's cap, at least 4; MemoryHigh 85% of it, or the caller's 85/90% when the full cap fits;
    at least 3."""
    cap = mem_gb - reserve_gb
    if cap_gb is not None and cap > cap_gb:
        cap = cap_gb
    cap = max(cap, 4)
    pct = high_percent if cap == cap_gb else 85
    return cap, max(cap * pct // 100, 3)


def h_run(inp: dict, env: dict) -> tuple[int, dict]:
    sc = inp["scope"]
    cap, high = scope_limits(mem_available_gb(), sc["mem_reserve_gb"], sc["mem_cap_gb"],
                             sc["mem_high_percent"])
    argv = ["systemd-run", "--user", "--scope", "-q", f"--unit={sc['unit']}",
            "-p", f"CPUWeight={sc['cpu_weight']}", "-p", f"MemoryHigh={high}G", "-p", f"MemoryMax={cap}G",
            "-p", f"MemorySwapMax={sc['swap_max']}", "--", "choom", "-n", "800", "--",
            "python3", str(HERE / "spark_run_remote.py")]
    for path in inp["spec"]["out"]:          # a --spark-out folder lives here: made when missing
        _no_dotdot(path)
        Path(str(RUN_FILES) + path).mkdir(mode=0o700, parents=True, exist_ok=True)
    rc = child(argv, feed=(json.dumps(inp["spec"]) + "\n").encode())
    outs = []
    for path in inp["outs_back"]:
        folder = Path(str(RUN_FILES) + path)
        if not folder.is_dir():
            continue
        name = sp.out_manifest_name(env["job_id"])
        listed = sp.folder_manifest(folder, name)
        raw = sp.canonical(listed)
        (folder / name).write_bytes(raw)
        outs.append({"path": path, "manifest_sha256": hashlib.sha256(raw).hexdigest(),
                     "files": len(listed), "bytes": sum(v["bytes"] for v in listed.values())})
    return rc, {"outs": outs}


def h_run_login_check(inp: dict, env: dict) -> tuple[int, dict]:
    bad = []
    for d in inp["profiles"]:
        p = HOME / "plx-ai/home" / d / ".claude/.credentials.json"
        try:
            left = json.loads(p.read_text())["claudeAiOauth"]["expiresAt"] / 1000 - time.time()
        except Exception as e:  # any unreadable login is said, never taken for a good one
            bad.append(f"{d}: unreadable ({type(e).__name__})")
            continue
        if left < 120:
            bad.append(f"{d}: login expired or expiring ({int(left)} s left)")
    return 0, {"bad": bad}


def h_scope_stop(inp: dict, env: dict) -> tuple[int, dict]:
    rc = child(["systemctl", "--user", "stop", inp["unit"]], stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
    if inp["forget_end"]:
        (TESTS / "out" / f"{inp['unit']}.end").unlink(missing_ok=True)
    return 0, {"stopped": rc == 0}


def _no_dotdot(path: str) -> None:
    if any(part == ".." for part in path.split("/")):
        raise Failed("a path with ..")


def h_files_remove(inp: dict, env: dict) -> tuple[int, dict]:
    n = 0
    for path in inp["paths"]:
        _no_dotdot(path)
        target = Path(str(RUN_FILES) + path)
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
            n += 1
        elif target.exists() or target.is_symlink():
            target.unlink()
            n += 1
    return 0, {"removed": n}


def _list_file(ref: Optional[dict]) -> Optional[str]:
    if ref is None:
        return None
    path = TESTS / ref["name"]
    if ref["sha256"] is not None:
        try:
            got = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            raise Failed(f"{ref['name']} is not on this Spark") from None
        if got != ref["sha256"]:
            raise Failed(f"{ref['name']} is not the list the box sent (sha256 differs)")
    elif not path.is_file():
        raise Failed(f"{ref['name']} is not on this Spark")
    return str(path)


def h_test(inp: dict, env: dict) -> tuple[int, dict]:
    run_env = dict(os.environ)
    for k in ("IDS", "SKIP", "SHARD", "SHARE_OUT", "NOSMOKE", "PLX_TEST_SCOPE"):
        run_env.pop(k, None)
    if inp["nosmoke"]:
        run_env["NOSMOKE"] = "1"
    for key in ("ids", "skip"):
        path = _list_file(inp[key])
        if path:
            run_env[key.upper()] = path
    if inp["shard"]:
        run_env["SHARD"] = inp["shard"]
    if inp["share_out"]:
        run_env["SHARE_OUT"] = str(TESTS / inp["share_out"])
    argv = ["bash", str(HERE / "spark_test_remote.sh"), inp["sha"], str(inp["workers"]), *inp["modules"]]
    unit = inp["unit"]
    if unit:
        run_env["PLX_TEST_SCOPE"] = f"{unit}.scope"
        argv = ["systemd-run", "--user", "--scope", "-q", f"--unit={unit}",
                "-p", f"CPUWeight={inp['cpu_weight']}", "-p", f"MemoryHigh={inp['mem_high_mb']}M",
                "-p", f"MemoryMax={inp['mem_max_gb']}G", "-p", "MemorySwapMax=512M", "--",
                "choom", "-n", "800", "--", *argv]
    rc = child(argv, env=run_env, stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    ended = None
    if unit:
        end = TESTS / "out" / f"{unit}.scope.end"
        try:
            ended = end.read_text(errors="replace").strip()[:400] or None
            end.unlink()
        except OSError:
            ended = None
    return rc, {"ended": ended}


def _capacity(action: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(HERE / "spark_capacity.sh"), action], capture_output=True,
                          text=True, timeout=120)


def capacity_of(text: str) -> dict:
    """spark_capacity.sh probe's line "cores load mem-GB scope headroom-GB", typed: any of the
    first four unreadable fails (the box then sizes the host fail-closed); an unreadable
    headroom is null (the box then keeps its old fixed reserve, never a smaller one)."""
    parts = (text.strip().splitlines() or [""])[-1].split()
    try:
        out = {"cores": int(parts[0]), "load": float(parts[1]), "mem_gb": int(parts[2]),
               "scope": int(parts[3])}
    except (ValueError, IndexError):
        raise Failed("capacity probe unreadable") from None
    if out["cores"] < 1 or out["load"] < 0 or out["mem_gb"] < 0 or out["scope"] not in (0, 1):
        raise Failed("capacity probe out of range")
    out["headroom_gb"] = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else None
    return out


def h_test_control(inp: dict, env: dict) -> tuple[int, dict]:
    act = inp["action"]
    names = inp.get("names") or []
    if act == "probe":
        got = _capacity("probe")
        if got.returncode != 0:
            raise Failed(f"capacity probe exit {got.returncode}")
        return 0, capacity_of(got.stdout)
    if act == "preempt":
        got = _capacity("preempt")
        said = (got.stdout.strip().splitlines() or [""])[-1]
        if got.returncode != 0:
            raise Failed(f"preempt exit {got.returncode}: {got.stderr.strip()[-200:]}")
        return 0, {"said": said[:400]}
    if act == "lander_busy":
        got = _capacity("lander-busy")
        if got.returncode not in (0, 1):
            raise Failed(f"lander-busy exit {got.returncode}")
        return 0, {"busy": got.returncode == 0}
    if act == "lander_release":
        (TESTS / "lander.claim").unlink(missing_ok=True)
        return 0, {"removed": 1}
    if act == "share_exists":
        if len(names) != 1:
            raise Failed("share_exists takes one name")
        p = TESTS / names[0]
        return 0, {"exists": p.is_file() and p.stat().st_size > 0}
    n = 0
    for name in names:
        try:
            (TESTS / name).unlink()
            n += 1
        except FileNotFoundError:
            pass
    return 0, {"removed": n}


def h_app_test(inp: dict, env: dict) -> tuple[int, dict]:
    argv = ["bash", str(HERE / "spark_app_remote.sh"), inp["sha"], inp["what"], *inp["files"]]
    if scope_works():
        argv = ["systemd-run", "--user", "--scope", "-q", "-p", "CPUWeight=100", "-p", "MemoryHigh=6G",
                "-p", "MemoryMax=8G", "-p", "MemorySwapMax=512M", "--", "choom", "-n", "800", "--", *argv]
    return child(argv, stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT), {}


def h_host_probe(inp: dict, env: dict) -> tuple[int, dict]:
    disk = os.path.expanduser(inp.get("disk") or "~")
    load1 = float(Path("/proc/loadavg").read_text().split()[0])
    mem = None
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            mem = int(line.split()[1])
    if mem is None:
        raise Failed("MemAvailable unreadable")
    try:
        free = shutil.disk_usage(disk).free // 1024
    except OSError as exc:
        raise Failed(f"free disk on {inp.get('disk') or '~'} unreadable ({type(exc).__name__})") from None
    gpus, gpu_free = 0, []
    if shutil.which("nvidia-smi"):
        got = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=30)
        gpus = sum(1 for l in got.stdout.splitlines() if l.startswith("GPU"))
        got = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=30)
        gpu_free = [l.strip()[:40] for l in got.stdout.splitlines() if l.strip()] if got.returncode == 0 else []
    ready = os.access(TESTS / "pg/bin/pg_ctl", os.X_OK) and (TESTS / "venv").is_dir()
    return 0, {"cpus": len(os.sched_getaffinity(0)), "load1": load1, "mem_avail_kb": mem,
               "disk_free_kb": free, "tests_ready": ready, "gpus": gpus, "gpu_free": gpu_free}


def h_units_probe(inp: dict, env: dict) -> tuple[int, dict]:
    e = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "USER", "LOGNAME", "XDG_RUNTIME_DIR")}
    e.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    got = subprocess.run(["bash", str(HERE / "units_probe.sh"), ",".join(inp["props"])], capture_output=True, text=True,
                         timeout=60, env=e)
    if got.returncode != 0:
        raise Failed(f"unit probe exit {got.returncode}")
    return 0, {"snapshot": got.stdout}


def h_standby_check(inp: dict, env: dict) -> tuple[int, dict]:
    got = subprocess.run(["python3", "-I", str(HERE / "standby_guard.py"), "--max-lag", str(inp["max_lag_s"])],
                         capture_output=True, text=True, timeout=60)
    lines = [x.strip() for x in got.stderr.splitlines() if x.strip()]
    usable = got.returncode == 0 and got.stdout.startswith("PGHOST=")
    why = lines[-1] if lines else f"guard exit {got.returncode}, no message"
    return 0, {"usable": usable, "why": why[:400]}


def h_walarch_prune(inp: dict, env: dict) -> tuple[int, dict]:
    got = subprocess.run(["python3", "-I", str(HERE / "walarch_prune.py"), *(["--apply"] if inp["apply"] else [])],
                         capture_output=True, text=True, timeout=300)
    try:
        report = json.loads(got.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        report = None
    if not isinstance(report, dict):
        tail = (got.stderr.strip().splitlines() or ["no output"])[-1]
        raise Failed(f"retention exit {got.returncode}: {tail[:200]}")
    return got.returncode, {"report": report}


def h_embed_worker(inp: dict, env: dict) -> tuple[int, dict]:
    folder = HOME / inp["folder"]
    e = dict(os.environ, HF_HOME=str(folder / "hf"), HF_HUB_OFFLINE="1")
    argv = ["choom", "-n", "800", "--", str(folder / "venv/bin/python"), str(HERE / "remote_worker.py"),
            "--model", inp["model"], "--precision", inp["precision"], "--batch", str(inp["batch"]),
            "--memory-fraction", str(inp["memory_fraction"])]
    return child(argv, env=e, cwd=str(folder)), {}


def h_ocr_worker(inp: dict, env: dict) -> tuple[int, dict]:
    # HF_HOME: the host's model cache (weights fetched once, offline from then on);
    # C_INCLUDE_PATH: Python headers for Triton's one-time kernel build on the host
    e = dict(os.environ, HF_HOME=str(HOME / inp["hf"]), HF_HUB_OFFLINE="1",
             C_INCLUDE_PATH=str(HOME / inp["include"]), VLLM_ENABLE_V1_MULTIPROCESSING="0")
    argv = ["nice", "-n", str(inp["nice"]), str(HOME / inp["python"]), str(HERE / "image_ocr_gpu_worker.py"),
            "--gpu-memory", str(inp["gpu_memory"]), "--max-seqs", str(inp["max_seqs"])]
    return child(argv, env=e, cwd=str(HOME / inp["folder"])), {}


def h_doc_worker(inp: dict, env: dict) -> tuple[int, dict]:
    code = HOME / inp["code"]
    e = dict(os.environ, PYTHONPATH=".")
    argv = ["nice", "-n", "10", str(HOME / inp["python"]), "-m", "integrations.spark_doc_worker"]
    return child(argv, env=e, cwd=str(code), stderr=subprocess.DEVNULL), {}


_SPOOL_NAME = re.compile(r"^[A-Za-z0-9._-]+\.jsonl$")


def h_spool(inp: dict, env: dict) -> tuple[int, dict]:
    folder = HOME / inp["folder"]
    act = inp["action"]
    lease = inp.get("lease")
    names = [n for n in inp.get("names") or [] if _SPOOL_NAME.match(n)]
    if act == "put_ids":
        queue = Path(re.sub(r"/out/?$", "/queue", str(folder)))
        name = inp.get("ids_name")
        if not name:
            raise Failed("put_ids needs ids_name")
        queue.mkdir(parents=True, exist_ok=True)
        tmp = queue / f".{name}"
        tmp.write_text("".join(i + "\n" for i in inp.get("ids") or []))
        os.replace(tmp, queue / name)
        return 0, {"done": True}
    if not folder.is_dir():
        if act == "names":
            return 0, {"names": []}
        raise Failed("the folder is not on this Spark")
    out: dict[str, Any]
    if act == "names":
        out = {"names": sorted(p.name for p in folder.glob("*.jsonl") if _SPOOL_NAME.match(p.name))}
    elif act == "read":
        files = {}
        for n in names:
            p = folder / n
            try:
                if inp.get("max_bytes") is None or p.stat().st_size <= inp["max_bytes"]:
                    files[n] = p.read_text(errors="replace")
            except OSError:
                continue
        out = {"files": files}
    else:
        if inp.get("bad"):
            (folder / "bad").mkdir(exist_ok=True)
        for n in names:
            try:
                if inp.get("bad"):
                    os.replace(folder / n, folder / "bad" / n)
                else:
                    (folder / n).unlink()
            except FileNotFoundError:
                pass
        out = {"done": True}
    if lease and act in ("names", "drop"):
        (folder / lease).touch()
    return 0, out


def h_file_probe(inp: dict, env: dict) -> tuple[int, dict]:
    files = {}
    for path in inp["paths"]:
        p = Path(os.path.expanduser(path))
        if not (p.exists() or p.is_symlink()):
            files[path] = {"kind": "missing", "head": ""}
        elif not p.is_file():
            files[path] = {"kind": "other", "head": ""}
        else:
            try:
                with open(p, "rb") as fh:
                    files[path] = {"kind": "file", "head": fh.read(4).hex()}
            except PermissionError:
                files[path] = {"kind": "unreadable", "head": ""}
    return 0, {"files": files}


HANDLERS: dict[str, Callable[[dict, dict], tuple[int, dict]]] = {
    "run": h_run, "run_login_check": h_run_login_check, "scope_stop": h_scope_stop,
    "files_remove": h_files_remove, "test": h_test, "test_control": h_test_control,
    "app_test": h_app_test, "host_probe": h_host_probe, "units_probe": h_units_probe,
    "standby_check": h_standby_check, "walarch_prune": h_walarch_prune,
    "embed_worker": h_embed_worker, "ocr_worker": h_ocr_worker, "doc_worker": h_doc_worker,
    "spool": h_spool, "file_probe": h_file_probe,
}


def say(res: dict) -> None:
    try:
        sys.stderr.write(sp.RESULT_MARK + json.dumps(res, separators=(",", ":")) + "\n")
        sys.stderr.flush()
    except OSError:
        pass   # the box went away: nobody to tell


def main() -> int:
    started = time.time()
    env: dict = {}
    line = ""
    try:
        line = read_envelope()
        code = sp.installed_code(HERE)
        env = sp.open_envelope(line, code=code, seen=SEEN)
        handler = HANDLERS.get(env["job_type"])
        if handler is None:
            raise sp.Refused(f"no handler for job type {env['job_type']!r} on this Spark")
    except Exception as exc:  # noqa: BLE001 - any doubt before the handler refuses, said with its type
        if not isinstance(exc, (sp.Refused, sp.SchemaError)):
            exc = sp.Refused(f"unreadable envelope ({type(exc).__name__})")
        print(f"spark job: refused: {exc}", file=sys.stderr)
        if not (isinstance(env, dict) and env.get("job_id")):
            # the envelope was not readable as one: answer the id it claimed, if any (the box
            # still treats a refusal it cannot match as no result)
            try:
                raw = json.loads(line)
                env = {k: raw[k] for k in ("job_id", "job_type", "schema_version") if isinstance(raw, dict) and k in raw}
            except Exception:
                env = {}
        say(sp.make_result(env, status="refused", exit_code=sp.EXIT_REFUSED, started=started,
                           ended=time.time(), result=None, error=str(exc)[:2000]))
        return sp.EXIT_REFUSED
    try:
        rc, result = handler(env["inputs"], env)
        status, error = "ok", None
    except (Failed, OSError, subprocess.SubprocessError, ValueError) as exc:
        rc, result, status, error = 1, None, "failed", f"{type(exc).__name__}: {exc}"[:2000]
        print(f"spark job: {env['job_type']} failed: {error}", file=sys.stderr)
    rc = max(0, min(255, rc))
    say(sp.make_result(env, status=status, exit_code=rc, started=started, ended=time.time(),
                       result=result, error=error))
    return rc


if __name__ == "__main__":
    sys.exit(main())
