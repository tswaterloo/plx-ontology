"""The box <-> Spark job protocol (docs/spark-protocol.md): one versioned, signed envelope for
every job the box sends a Spark, a published JSON Schema per job type, validation on both ends.

Wire: the box opens ``ssh <host> python3 -I ~/plx-job/b-<code>/spark_job.py`` (the only
command a job ever puts on an ssh command line) and writes the envelope first on its stdin,
framed (``frame``: a header line ``plx-spark-job/1 <bytes>``, that many bytes of JSON, a
newline), so the Spark reads exactly the envelope and a streaming job's own bytes that follow
stay unread for its worker; there is no size limit. The Spark (``spark_job.py``) refuses, never
guesses: an unknown protocol, job type or schema version, an envelope or inputs that do not
match their schema, a bad or missing signature, a job past its start deadline or one it has
already started (replay) never runs. Its last stderr line is the result envelope
(``RESULT_MARK`` + JSON), which the box validates against the job type's result schema
before it trusts any of it (``find_result``).

Signing: ed25519 through OpenSSH's own signature format (``ssh-keygen -Y sign`` / ``-Y
verify``, namespace ``NAMESPACE``): the transport's tool on both ends, no new dependency. The
private key stays on the box; its PATH comes from the box's protocol config (``config``),
never from code or a test. The Spark holds only the public key in an allowed-signers file
named by its own config. No config, no key: refused.

Code by content hash: the handler scripts travel as one bundle (``BUNDLE``) staged at
``~/plx-job/b-<sha256 of its manifest>``; the envelope names that hash (``code``) and the
Spark refuses a job whose bundle on disk does not hash to it. A run in flight keeps its own
(older) folder, so a switch of protocol or handlers happens between runs.

Stdlib only: this file runs on the box and, inside the bundle, on each Spark (python3 -I).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

PROTOCOL = "plx-spark-job/1"
KNOWN_PROTOCOLS = (PROTOCOL,)
NAMESPACE = "plx-spark-job"
RESULT_MARK = "plx-job-result "
EXIT_REFUSED = 93          # the Spark refused the job (its result says why); never the job's own code
EXIT_PROTOCOL = 97         # the box could not send a job or validate its result (setup failure)
TTL_S = 600                # a job must START within this of its signing
MAX_TTL_S = 900
CLOCK_SKEW_S = 300
CONFIG_ENV = "PLX_SPARK_PROTOCOL_CONFIG"
JOB_DIR = "plx-job"        # under the Spark login's home
HERE = Path(__file__).resolve().parent
SCHEMAS = HERE / "protocol"
_ID = re.compile(r"^[0-9a-f]{32}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class Refused(Exception):
    """The envelope or result is not one this end accepts (the message says why)."""


class StageFailed(OSError):
    """The bundle could not be staged; ``code`` is ssh's exit (255: not reached)."""

    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


class SchemaError(Exception):
    """A schema file uses something this validator does not implement: fail closed."""


# --- the bundle: every file a Spark job runs, by content hash ---------------------------------

# (path in the repository, name in the bundle). The schemas are added from SCHEMAS.
BUNDLE = (
    ("deploy/spark/spark_job.py", "spark_job.py"),
    ("deploy/spark/spark_protocol.py", "spark_protocol.py"),
    ("deploy/spark/spark_run_remote.py", "spark_run_remote.py"),
    ("deploy/spark/standby_guard.py", "standby_guard.py"),
    ("deploy/spark/pathmap.c", "pathmap.c"),
    ("deploy/spark/spark_test_remote.sh", "spark_test_remote.sh"),
    ("deploy/spark/spark_capacity.sh", "spark_capacity.sh"),
    ("deploy/spark/land_shard.py", "land_shard.py"),
    ("tools/run_cache.py", "run_cache.py"),
    ("deploy/spark/spark_app_remote.sh", "spark_app_remote.sh"),
    ("deploy/spark/walarch_prune.py", "walarch_prune.py"),
    ("deploy/spark/units_probe.sh", "units_probe.sh"),
    ("operating/embed/remote_worker.py", "remote_worker.py"),
    ("integrations/image_ocr_gpu_worker.py", "image_ocr_gpu_worker.py"),
)
MANIFEST = "MANIFEST.json"


def repo_root() -> Path:
    return HERE.parents[1]


def bundle_sources(root: Optional[Path] = None) -> list[tuple[Path, str]]:
    root = root or repo_root()
    files = [(root / src, name) for src, name in BUNDLE]
    for schema in sorted((root / "deploy/spark/protocol").rglob("*.json")):
        files.append((schema, "protocol/" + schema.relative_to(root / "deploy/spark/protocol").as_posix()))
    return files


def manifest_of(files: Iterable[tuple[Path, str]]) -> dict[str, str]:
    return {name: hashlib.sha256(path.read_bytes()).hexdigest() for path, name in files}


def code_hash(manifest: Mapping[str, str]) -> str:
    return hashlib.sha256(canonical(dict(manifest))).hexdigest()


def bundle_tar(root: Optional[Path] = None) -> tuple[str, bytes]:
    files = bundle_sources(root)
    manifest = manifest_of(files)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path, name in [*files, (None, MANIFEST)]:
            data = path.read_bytes() if path is not None else canonical(manifest)
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644 if not name.endswith(".sh") else 0o755, 0
            tar.addfile(info, io.BytesIO(data))
    return code_hash(manifest), buf.getvalue()


def installed_code(folder: Path) -> str:
    """The hash of the bundle in ``folder`` as it is ON DISK (every file re-read), or Refused
    when a file is missing, extra or changed against its manifest."""
    try:
        manifest = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"bundle manifest unreadable ({type(exc).__name__})") from exc
    if not isinstance(manifest, dict):
        raise Refused("bundle manifest is not an object")
    for name, digest in manifest.items():
        try:
            got = hashlib.sha256((folder / name).read_bytes()).hexdigest()
        except OSError:
            raise Refused(f"bundle file missing: {name}") from None
        if got != digest:
            raise Refused(f"bundle file changed: {name}")
    return code_hash(manifest)


def remote_command(code: str) -> str:
    """The one command line a job puts on ssh."""
    if not _HEX64.match(code):
        raise ValueError("code is a sha256")
    return f"exec python3 -I ~/{JOB_DIR}/b-{code}/spark_job.py"


_staged: dict[tuple[str, str], bool] = {}


def stage(host: str, ssh: Sequence[str], *, run: Callable[..., Any] = subprocess.run,
          root: Optional[Path] = None, env: Optional[Mapping[str, str]] = None) -> str:
    """The bundle on ``host`` (once per content: an existing folder is kept), its code hash.
    Copied whole to a temporary folder and renamed into place, so a reader never sees half of
    one. Raises OSError when it cannot be staged."""
    code, tar = bundle_tar(root)
    if _staged.get((host, code)):
        return code
    folder = f"{JOB_DIR}/b-{code}"
    # a bundle in use is touched on each staging; one untouched for 14 days is removed (a run in
    # flight holds its files open, and none lasts days)
    script = (f"test -s {folder}/{MANIFEST} && {{ touch {folder}; exit 0; }}; mkdir -p {JOB_DIR} && "
              f"find {JOB_DIR} -maxdepth 1 -name 'b-*' -mtime +14 ! -name b-{code} -exec rm -rf {{}} + ; "
              f"t=$(mktemp -d {JOB_DIR}/.stage.XXXXXX) && tar -x -C \"$t\" && chmod -R go-w \"$t\" "
              f"&& {{ mv -T \"$t\" {folder} 2>/dev/null || rm -rf \"$t\"; }} && test -s {folder}/{MANIFEST}")
    done = run([*ssh, host, script], input=tar, capture_output=True, timeout=180,
               **({"env": dict(env)} if env is not None else {}))
    if done.returncode != 0:
        err = done.stderr.decode(errors="replace") if isinstance(done.stderr, bytes) else str(done.stderr or "")
        raise StageFailed(f"staging the job bundle on {host} failed (exit {done.returncode}: {err.strip()[-200:]})",
                          done.returncode)
    _staged[(host, code)] = True
    return code


# --- canonical form, schemas --------------------------------------------------------------------

def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


_ANNOTATIONS = {"$schema", "$id", "$comment", "title", "description", "examples"}
_KEYWORDS = {"type", "properties", "required", "additionalProperties", "items", "enum", "const",
             "pattern", "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems",
             "propertyNames", "anyOf"}


def _is(value: Any, kind: str) -> bool:
    if kind == "null":
        return value is None
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "string":
        return isinstance(value, str)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    raise SchemaError(f"unknown type {kind!r}")


def validate(value: Any, schema: Mapping[str, Any], where: str = "$") -> None:
    """Raise Refused at the first place ``value`` breaks ``schema`` (a JSON Schema subset:
    the keywords in ``_KEYWORDS``; any other keyword is a SchemaError, never skipped)."""
    unknown = set(schema) - _KEYWORDS - _ANNOTATIONS
    if unknown:
        raise SchemaError(f"{where}: unsupported schema keyword(s) {sorted(unknown)}")
    if "anyOf" in schema:
        for option in schema["anyOf"]:
            try:
                validate(value, option, where)
                break
            except Refused:
                continue
        else:
            raise Refused(f"{where}: matches none of its allowed shapes")
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_is(value, k) for k in kinds):
            raise Refused(f"{where}: expected {'/'.join(kinds)}")
    if "const" in schema and (value != schema["const"] or type(value) is not type(schema["const"])):
        raise Refused(f"{where}: must be {schema['const']!r}")
    if "enum" in schema and not any(value == e and type(value) is type(e) for e in schema["enum"]):
        raise Refused(f"{where}: not one of {schema['enum']!r}")
    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise Refused(f"{where}: does not match its pattern")
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", len(value)):
            raise Refused(f"{where}: length out of range")
    if _is(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            raise Refused(f"{where}: below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise Refused(f"{where}: above {schema['maximum']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            raise Refused(f"{where}: item count out of range")
        if "items" in schema:
            for i, item in enumerate(value):
                validate(item, schema["items"], f"{where}[{i}]")
    if isinstance(value, dict):
        for key in schema.get("required", ()):
            if key not in value:
                raise Refused(f"{where}: missing {key!r}")
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if "propertyNames" in schema:
                validate(key, schema["propertyNames"], f"{where}.<key {key[:40]!r}>")
            if key in props:
                validate(item, props[key], f"{where}.{key}")
            elif extra is False:
                raise Refused(f"{where}: unexpected {key[:40]!r}")
            elif isinstance(extra, dict):
                validate(item, extra, f"{where}.{key}")


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SchemaError(f"schema {path.name} unreadable ({type(exc).__name__})") from exc


def envelope_schema() -> dict:
    return _load(SCHEMAS / "envelope.v1.json")


def result_schema() -> dict:
    return _load(SCHEMAS / "result.v1.json")


def job_types() -> dict[tuple[str, int], dict]:
    """Every published (job type, schema version) -> its schema file."""
    out = {}
    for path in sorted((SCHEMAS / "jobs").glob("*.json")):
        doc = _load(path)
        key = (doc.get("job_type"), doc.get("schema_version"))
        if not isinstance(key[0], str) or not isinstance(key[1], int) or key in out:
            raise SchemaError(f"{path.name}: job_type/schema_version missing or duplicated")
        if path.name != f"{key[0]}.v{key[1]}.json":
            raise SchemaError(f"{path.name}: named unlike its job type and version")
        out[key] = doc
    return out


def latest_version(job_type: str) -> int:
    versions = [v for (t, v) in job_types() if t == job_type]
    if not versions:
        raise Refused(f"unknown job type {job_type!r}")
    return max(versions)


# --- configuration and signing ------------------------------------------------------------------

def config_path(environ: Mapping[str, str] = os.environ) -> Path:
    return Path(environ.get(CONFIG_ENV) or Path.home() / ".config/plx/spark-protocol.json")


def config(environ: Mapping[str, str] = os.environ) -> dict:
    """This end's protocol settings: the box's ``{"signing_key": path, "signer": name}``, a
    Spark's ``{"allowed_signers": path}``. Missing or unreadable: Refused (never a default)."""
    path = config_path(environ)
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Refused(f"no protocol config at {path}") from None
    except (OSError, ValueError) as exc:
        raise Refused(f"protocol config {path} unreadable ({type(exc).__name__})") from exc
    if not isinstance(got, dict):
        raise Refused(f"protocol config {path} is not an object")
    return got


def _signer(cfg: Mapping[str, Any]) -> tuple[str, str]:
    key, name = cfg.get("signing_key"), cfg.get("signer")
    if not isinstance(key, str) or not key or not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._@-]+", name):
        raise Refused("the protocol config names no signing_key and signer: jobs cannot be signed")
    st = os.stat(key) if os.path.exists(key) else None
    if st is None:
        raise Refused("the configured signing key does not exist")
    if st.st_mode & 0o077:
        raise Refused("the configured signing key is readable by others: refused")
    return key, name


def signed_bytes(envelope: Mapping[str, Any]) -> bytes:
    return canonical({k: v for k, v in envelope.items() if k != "signature"})


def sign(data: bytes, key: str) -> str:
    done = subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", key, "-n", NAMESPACE],
                          input=data, capture_output=True, timeout=30)
    if done.returncode != 0 or b"BEGIN SSH SIGNATURE" not in done.stdout:
        raise Refused(f"signing failed (ssh-keygen exit {done.returncode})")
    return done.stdout.decode("ascii")


def verify(data: bytes, signature: str, signer: str, allowed_signers: str) -> None:
    with tempfile.TemporaryDirectory(prefix="plx-job-sig-") as tmp:
        sig = Path(tmp) / "sig"
        sig.write_text(signature, encoding="ascii")
        done = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", allowed_signers, "-I", signer,
                               "-n", NAMESPACE, "-s", str(sig)], input=data, capture_output=True,
                              timeout=30)
    if done.returncode != 0:
        raise Refused("bad signature")


# --- the envelope ------------------------------------------------------------------------------

def frame(envelope: Mapping[str, Any]) -> bytes:
    """The envelope as it goes on the wire."""
    body = json.dumps(envelope).encode("utf-8")
    return f"{PROTOCOL} {len(body)}\n".encode("ascii") + body + b"\n"


def make_envelope(job_type: str, inputs: Mapping[str, Any], *, code: str,
                  job_id: Optional[str] = None, ttl: int = TTL_S, now: Optional[float] = None,
                  environ: Mapping[str, str] = os.environ) -> dict:
    """A signed envelope for ``job_type``; ``inputs`` are validated against its schema first
    (the box never sends a job the Spark would refuse for its shape)."""
    version = latest_version(job_type)
    validate(dict(inputs), job_types()[(job_type, version)]["inputs"], "inputs")
    key, signer = _signer(config(environ))
    issued = int(now if now is not None else time.time())
    env = {"protocol": PROTOCOL, "job_id": job_id or os.urandom(16).hex(), "job_type": job_type,
           "schema_version": version, "issued_at": issued, "expires_at": issued + ttl,
           "signer": signer, "code": code, "inputs": dict(inputs)}
    validate(env, envelope_schema(), "envelope")
    env["signature"] = sign(signed_bytes(env), key)
    return env


def open_envelope(line: str, *, code: str, seen: Optional[Path], now: Optional[float] = None,
                  environ: Mapping[str, str] = os.environ) -> dict:
    """The Spark's checks, in order, each a refusal: JSON, known protocol, envelope schema,
    known job type and version, its inputs schema, this bundle, start deadline, signature
    (against the configured allowed signers), replay. Returns the envelope."""
    try:
        env = json.loads(line)
    except ValueError:
        raise Refused("the first line is not JSON") from None
    if not isinstance(env, dict):
        raise Refused("the envelope is not an object")
    if env.get("protocol") not in KNOWN_PROTOCOLS:
        raise Refused(f"unknown protocol {str(env.get('protocol'))[:40]!r}")
    validate(env, envelope_schema(), "envelope")
    schema = job_types().get((env["job_type"], env["schema_version"]))
    if schema is None:
        raise Refused(f"unknown job type or version {env['job_type']!r} v{env['schema_version']}")
    validate(env["inputs"], schema["inputs"], "inputs")
    if env["code"] != code:
        raise Refused("the job names another code bundle than the one it reached")
    t = time.time() if now is None else now
    if env["expires_at"] - env["issued_at"] > MAX_TTL_S or env["expires_at"] < env["issued_at"]:
        raise Refused("start deadline out of range")
    if t > env["expires_at"]:
        raise Refused("expired: past its start deadline")
    if env["issued_at"] > t + CLOCK_SKEW_S:
        raise Refused("issued in the future")
    if not isinstance(env.get("signature"), str):
        raise Refused("unsigned")
    allowed = config(environ).get("allowed_signers")
    if not isinstance(allowed, str) or not os.path.isfile(allowed):
        raise Refused("no allowed-signers file configured on this Spark: every job is refused")
    verify(signed_bytes(env), env["signature"], env["signer"], allowed)
    if seen is not None:
        remember(seen, env["job_id"], t)
    return env


def remember(seen: Path, job_id: str, now: float) -> None:
    """Refuse a job id this Spark already started (a replayed envelope); ids older than a day
    are forgotten (their envelopes expired long before)."""
    seen.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(seen / job_id, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise Refused("replayed: this job id already ran here") from None
    os.close(fd)
    for old in seen.iterdir():
        try:
            if now - old.stat().st_mtime > 86400:
                old.unlink()
        except OSError:
            pass


# --- the result -------------------------------------------------------------------------------

def make_result(env: Mapping[str, Any], *, status: str, exit_code: int, started: float,
                ended: float, result: Optional[Mapping[str, Any]], error: Optional[str]) -> dict:
    return {"protocol": PROTOCOL, "job_id": env.get("job_id", ""), "job_type": env.get("job_type", ""),
            "schema_version": env.get("schema_version", 0), "status": status, "exit_code": exit_code,
            "started_at": round(started, 3), "ended_at": round(ended, 3),
            "result": dict(result) if result is not None else None, "error": error}


def check_result(res: Any, env: Mapping[str, Any]) -> dict:
    """The box's checks of a result line: its schema, the job it answers, and (status ok) the
    job type's result schema."""
    validate(res, result_schema(), "result")
    if res["job_id"] != env["job_id"] or res["job_type"] != env["job_type"] \
            or res["schema_version"] != env["schema_version"]:
        raise Refused("the result answers another job")
    if res["status"] == "ok":
        if res["result"] is None:
            raise Refused("an ok result without its result")
        validate(res["result"], job_types()[(env["job_type"], env["schema_version"])]["result"], "result.result")
    return res


def find_result(text: str, env: Mapping[str, Any]) -> dict:
    """The (last) result line for ``env`` in ``text``, checked; Refused when there is none."""
    found = None
    for line in text.splitlines():
        if line.startswith(RESULT_MARK):
            try:
                got = json.loads(line[len(RESULT_MARK):])
            except ValueError:
                continue
            if isinstance(got, dict) and got.get("job_id") == env["job_id"]:
                found = got
    if found is None:
        raise Refused(f"no result came back for job {env['job_id'][:12]} ({env['job_type']})")
    return check_result(found, env)


# --- one call (query jobs and streaming jobs) ---------------------------------------------------

def ssh_base(config_file: Optional[str], extra: Sequence[str] = ()) -> list[str]:
    return ["ssh", *(["-F", config_file] if config_file else []), "-o", "BatchMode=yes", *extra]


class JobFailed(Exception):
    def __init__(self, message: str, code: int, result: Optional[dict] = None):
        super().__init__(message)
        self.code, self.result = code, result


def call(host: str, job_type: str, inputs: Mapping[str, Any], *, ssh: Sequence[str],
         timeout: float, run: Callable[..., Any] = subprocess.run,
         env: Optional[Mapping[str, str]] = None) -> dict:
    """A query job on ``host``: stage, sign, send, read and check its result. Returns the
    checked result envelope (``status`` ok or failed); JobFailed when the Spark refused it,
    the connection failed or no valid result came back."""
    try:
        code = stage(host, ssh, run=run, env=env)
        job = make_envelope(job_type, inputs, code=code)
    except StageFailed as exc:
        raise JobFailed(f"{job_type} on {host} not sent: {exc}", 255 if exc.code == 255 else EXIT_PROTOCOL) from exc
    except (OSError, Refused, SchemaError, subprocess.SubprocessError) as exc:
        raise JobFailed(f"{job_type} on {host} not sent: {exc}", EXIT_PROTOCOL) from exc
    done = run([*ssh, host, remote_command(code)], input=frame(job),
               capture_output=True, timeout=timeout, **({"env": dict(env)} if env is not None else {}))
    err = done.stderr.decode(errors="replace") if isinstance(done.stderr, bytes) else str(done.stderr or "")
    if done.returncode == 255:
        raise JobFailed(f"{job_type} on {host}: ssh failed ({err.strip()[-200:]})", 255)
    try:
        res = find_result(err, job)
    except (Refused, SchemaError) as exc:
        said = [l for l in err.splitlines() if l.strip() and not l.startswith(RESULT_MARK)][-1:]
        raise JobFailed(f"{job_type} on {host}: {exc} (exit {done.returncode}"
                        f"{': ' + said[0][-200:] if said else ''})", EXIT_PROTOCOL) from exc
    if res["status"] == "refused":
        raise JobFailed(f"{job_type} refused on {host}: {res['error']}", EXIT_REFUSED, res)
    if res["exit_code"] != done.returncode:
        raise JobFailed(f"{job_type} on {host}: result says exit {res['exit_code']}, ssh {done.returncode}",
                        EXIT_PROTOCOL, res)
    return res


def prepared(host: str, job_type: str, inputs: Mapping[str, Any], *, ssh: Sequence[str],
             env: Optional[Mapping[str, str]] = None) -> tuple[list[str], bytes]:
    """For a pipe worker (embed_worker, ocr_worker, doc_worker): the ssh argv and the envelope
    line to write first on its stdin; the worker's own frames follow. Raises OSError, Refused
    or SchemaError when the job cannot be sent."""
    code = stage(host, ssh, env=env)
    envelope = make_envelope(job_type, inputs, code=code)
    return [*ssh, host, remote_command(code)], frame(envelope)


def stream(host: str, job_type: str, inputs: Mapping[str, Any], *, ssh: Sequence[str],
           result_file: Optional[str] = None) -> int:
    """A streaming job (run, test, app_test): its stdout and stderr pass through as they come;
    the exit code is the job's when its result is valid, else EXIT_PROTOCOL / EXIT_REFUSED
    (said on stderr). ``result_file``: the checked result envelope is written there."""
    try:
        code = stage(host, ssh)
        env = make_envelope(job_type, inputs, code=code)
    except (OSError, Refused, SchemaError, subprocess.SubprocessError) as exc:
        print(f"spark job: {job_type} on {host} not sent: {exc}", file=sys.stderr)
        return 255 if isinstance(exc, StageFailed) and exc.code == 255 else EXIT_PROTOCOL
    proc = subprocess.Popen([*ssh, host, remote_command(code)], stdin=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    assert proc.stdin is not None and proc.stderr is not None
    try:
        proc.stdin.write(frame(env))
        proc.stdin.close()
    except OSError:
        pass
    found = None
    for raw in proc.stderr:
        line = raw.decode(errors="replace")
        if line.startswith(RESULT_MARK):
            try:
                got = json.loads(line[len(RESULT_MARK):])
                if isinstance(got, dict) and got.get("job_id") == env["job_id"]:
                    found = got
                    continue
            except ValueError:
                pass
        sys.stderr.write(line)
        sys.stderr.flush()
    rc = proc.wait()
    if rc == 255 and found is None:
        return rc
    try:
        if found is None:
            raise Refused(f"no result came back for job {env['job_id'][:12]} ({job_type}), ssh exit {rc}")
        res = check_result(found, env)
    except (Refused, SchemaError) as exc:
        print(f"spark job: {exc}", file=sys.stderr)
        return EXIT_PROTOCOL
    if result_file:
        Path(result_file).write_text(json.dumps(res), encoding="utf-8")
    if res["status"] == "refused":
        print(f"spark job: {job_type} refused on {host}: {res['error']}", file=sys.stderr)
        return EXIT_REFUSED
    if res["exit_code"] != rc:
        print(f"spark job: {job_type} result says exit {res['exit_code']}, ssh {rc}", file=sys.stderr)
        return EXIT_PROTOCOL
    return rc


# --- run outputs: what came back is what the Spark wrote ----------------------------------------

def out_manifest_name(job_id: str) -> str:
    return f".plx-job-{job_id}.manifest.json"


def folder_manifest(folder: Path, skip: str) -> dict[str, dict[str, Any]]:
    out = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file() and not path.is_symlink() and path.name != skip:
            data = path.read_bytes()
            out[path.relative_to(folder).as_posix()] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return out


def check_outs(res: Mapping[str, Any], *, root: str = "") -> list[str]:
    """After a run's --out folders came back: each listed folder's manifest (hash in the
    result) is there and every file it names is there with its size and hash. Problems found
    (empty: all good); the manifests are removed."""
    problems = []
    for out in (res.get("result") or {}).get("outs", []):
        folder = Path(root + out["path"])
        man = folder / out_manifest_name(res["job_id"])
        try:
            raw = man.read_bytes()
        except OSError:
            problems.append(f"{out['path']}: its manifest did not come back")
            continue
        try:
            if hashlib.sha256(raw).hexdigest() != out["manifest_sha256"]:
                problems.append(f"{out['path']}: its manifest is not the one the Spark wrote")
                continue
            listed = json.loads(raw)
            for name, want in listed.items():
                p = folder / name
                try:
                    data = p.read_bytes()
                except OSError:
                    problems.append(f"{out['path']}/{name}: did not come back")
                    continue
                if len(data) != want["bytes"] or hashlib.sha256(data).hexdigest() != want["sha256"]:
                    problems.append(f"{out['path']}/{name}: differs from what the Spark wrote")
        finally:
            man.unlink(missing_ok=True)
    return problems


# --- CLI (bash callers) ---------------------------------------------------------------------------

def _cli(argv: Sequence[str]) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="spark_protocol.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("call", help="a query job: prints its checked result (or --get fields)")
    s = sub.add_parser("stream", help="a streaming job: output passes through; exit = the job's")
    for q in (c, s):
        q.add_argument("host")
        q.add_argument("job_type")
        q.add_argument("inputs", help="the inputs as JSON; - reads them from stdin (a run's variables "
                       "can hold a token: never on a command line)")
        q.add_argument("--ssh", required=True, help="the ssh command and options, before the host")
    c.add_argument("--get", nargs="*", help="print these result fields, space separated")
    c.add_argument("--timeout", type=float, default=120)
    s.add_argument("--result-file")
    o = sub.add_parser("check-outs", help="after copy-back: the run's --out folders as the Spark wrote them")
    o.add_argument("result_file")
    k = sub.add_parser("keygen", help="create the box's signing key at its configured path; print the public line")
    a = sub.add_parser("allowed-signers-line", help="the allowed-signers line for the configured key")
    del k, a
    args = p.parse_args(argv)
    try:
        if args.cmd in ("call", "stream"):
            if not re.fullmatch(r"[A-Za-z0-9._-]+", args.host):
                raise Refused("host is a plain alias")
            inputs = json.loads(sys.stdin.readline() if args.inputs == "-" else args.inputs)
            ssh = shlex.split(args.ssh)
            if args.cmd == "stream":
                return stream(args.host, args.job_type, inputs, ssh=ssh, result_file=args.result_file)
            res = call(args.host, args.job_type, inputs, ssh=ssh, timeout=args.timeout)
            if args.get:
                vals = [res["result"].get(f) if res["result"] else None for f in args.get]
                print(" ".join("" if v is None else str(int(v)) if isinstance(v, bool)
                               else json.dumps(v) if isinstance(v, (list, dict)) else str(v) for v in vals))
            else:
                print(json.dumps(res))
            return 0 if res["status"] == "ok" else (res["exit_code"] or 1)
        if args.cmd == "check-outs":
            res = json.loads(Path(args.result_file).read_text(encoding="utf-8"))
            problems = check_outs(res)
            for line in problems:
                print(f"spark_run: {line}", file=sys.stderr)
            return EXIT_PROTOCOL if problems else 0
        cfg = config()
        key = cfg.get("signing_key")
        if not isinstance(key, str) or not key:
            raise Refused("the protocol config names no signing_key")
        if args.cmd == "keygen" and not os.path.exists(key):
            os.makedirs(os.path.dirname(key), mode=0o700, exist_ok=True)
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "plx-spark-job",
                            "-f", key], check=True, stdin=subprocess.DEVNULL)
        _, signer = _signer(cfg)
        pub = Path(key + ".pub").read_text(encoding="ascii").split()
        print(f'{signer} namespaces="{NAMESPACE}" {pub[0]} {pub[1]}')
        return 0
    except JobFailed as exc:
        print(f"spark job: {exc}", file=sys.stderr)
        return exc.code
    except (Refused, SchemaError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"spark job: {exc}", file=sys.stderr)
        return EXIT_PROTOCOL


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
