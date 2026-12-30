"""Run the live matrix on one Linux host. Adapter output is private by default."""

import argparse
import base64
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
from queue import Empty, Queue
import re
import signal
import struct
import subprocess
import sys
import tempfile
from threading import Thread
import time


ROOT = Path(__file__).resolve().parent
COOLDOWN_S = 300
TRANSFER_TIMEOUT_S = 600
IDLE_S = 5
SAMPLE_INTERVAL_S = 0.2
SIZE_BY_MODE = {"bot": 1_500_000_000, "premium": 3_000_000_000}
MIB = 1 << 20
CLOCK = time.monotonic
CLIENTS = {
    "auragram": ("Auragram", "1.1.0"),
    "gogram": ("gogram", "v2.0.0-beta1 (7222335)"),
    "grammers": ("grammers", "0.12.0"),
    "pyroblack": ("PyroBlack", "3.1.0"),
    "miniproto": ("miniproto", "0.3.0"),
}
DC_HOSTS = {
    1: "149.154.175.53",
    2: "149.154.167.51",
    3: "149.154.175.100",
    4: "149.154.167.91",
    5: "91.108.56.130",
}
RESULT_PREFIX = b"TG_BENCH_RESULT\t"
PEER_PREFIX = b"TG_BENCH_PEER\t"
BOT_SESSION_PREFIX = b"TG_BENCH_BOT_SESSION\t"
READY = b"TG_BENCH_PHASE\tready"
DONE = b"TG_BENCH_PHASE\tdone"
FLOOD = re.compile(rb"\bFLOOD(?:_PREMIUM)?_WAIT_(\d{1,9})\b", re.I)
FLOOD_DELAY = re.compile(rb"\ba wait of (\d{1,9}) seconds? is required\b", re.I)


class SetupError(Exception):
    """Only fixed, non-secret text may be surfaced from setup."""


@dataclass(frozen=True)
class Session:
    dc: int
    user_id: int = field(repr=False)
    key: bytes = field(repr=False)
    portable: str = field(repr=False)


def runtime_env():
    return {
        key: os.environ[key]
        for key in ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE")
        if key in os.environ
    }


@dataclass(frozen=True)
class Credentials:
    api_id: int
    api_hash: str = field(repr=False)
    chat_id: int = field(repr=False)
    sessions: dict = field(repr=False)
    peer_hashes: dict = field(default_factory=dict, repr=False)

    def adapter_env(self, library, mode):
        session = self.sessions[mode]
        env = runtime_env()
        env.update(
            TG_API_ID=str(self.api_id),
            TG_DC_ID=str(session.dc),
            TG_ACCOUNT_ID=str(session.user_id),
            TG_BENCH_CHAT_ID=str(self.chat_id),
            TG_PEER_HASH=str(self.peer_hashes.get(mode, 0)),
        )
        if library in ("gogram", "pyroblack", "miniproto"):
            env["TG_API_HASH"] = self.api_hash
        if library == "gogram":
            env["TG_GOGRAM_SESSION"] = gogram_session(session, self.api_id)
        elif library == "grammers":
            env["TG_AUTH_KEY_HEX"] = session.key.hex()
        else:
            env["TG_SESSION"] = session.portable
        return env


def parse_session(value, api_id, bot):
    if not re.fullmatch(r"[A-Za-z0-9_-]{350,362}={0,2}", value):
        raise ValueError("session encoding")
    data = base64.b64decode(value.rstrip("=") + "=" * (-len(value.rstrip("=")) % 4),
                            altchars=b"-_", validate=True)
    if len(data) == 271:
        # api_id is metadata from the exporting client, not part of the
        # authorization: a session exported under one app stays valid under
        # any other, so only the (dc, key, user) triple is validated here.
        dc, _embedded_api_id, test, key, user_id, is_bot = struct.unpack(">BIB256sQB", data)
    elif len(data) in (263, 267):
        fmt = ">BB256sIB" if len(data) == 263 else ">BB256sQB"
        dc, test, key, user_id, is_bot = struct.unpack(fmt, data)
    else:
        raise ValueError("session length")
    if dc not in DC_HOSTS or test != 0 or is_bot != int(bot) or not any(key):
        raise ValueError("session flags")
    if not 0 < user_id < 1 << 63:
        raise ValueError("session identity")
    portable = base64.urlsafe_b64encode(
        struct.pack(">BI?256sQ?", dc, api_id, False, key, user_id, bot),
    ).decode("ascii").rstrip("=")
    return Session(dc, user_id, key, portable)


def gogram_session(session, api_id):
    data = {
        "key": base64.b64encode(session.key).decode("ascii"),
        "hash": base64.b64encode(hashlib.sha1(session.key).digest()[-8:]).decode("ascii"),
        "dc_id": session.dc,
        "ip_addr": f"{DC_HOSTS[session.dc]}:443",
        "app_id": api_id,
    }
    return "1BvE" + base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def read_credentials(environ):
    try:
        api_id = int(environ["TG_API_ID"])
        api_hash = environ["TG_API_HASH"].strip()
        if not 0 < api_id < 1 << 31 or not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            raise ValueError
    except (KeyError, ValueError):
        raise SetupError("Set TG_API_ID and TG_API_HASH to your Telegram app credentials.") from None
    try:
        premium = parse_session(environ["TG_PREMIUM_SESSION"].strip(), api_id, False)
    except (KeyError, ValueError):
        raise SetupError(
            "TG_PREMIUM_SESSION must be a production PyroBlack/Auragram session for the Premium account."
        ) from None
    try:
        chat_id = int(environ["TG_BENCH_CHAT_ID"])
        if not -(1 << 63) < chat_id < 0 or chat_id == -1_000_000_000_000:
            raise ValueError
    except (KeyError, ValueError):
        raise SetupError("Set TG_BENCH_CHAT_ID to a negative private group ID.") from None
    return Credentials(api_id, api_hash, chat_id, {"premium": premium})


def read_bot_token(environ):
    token = environ.get("TG_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,18}:[A-Za-z0-9_-]{1,128}", token):
        raise SetupError("Set TG_BOT_TOKEN to the bot token from BotFather.")
    bot_id = int(token.split(":", 1)[0])
    if bot_id >= 1 << 63:
        raise SetupError("Set TG_BOT_TOKEN to the bot token from BotFather.")
    return token, bot_id


def py_executable(bin_dir, library):
    return bin_dir / library / "bin" / "python"


def bootstrap_bot(credentials, token, bot_id, bin_dir, work):
    command = [str(py_executable(bin_dir, "pyroblack")), str(ROOT / "bootstrap_bot.py")]
    env = runtime_env()
    env.update(TG_API_ID=str(credentials.api_id), TG_API_HASH=credentials.api_hash)
    try:
        completed = subprocess.run(
            command, cwd=work, env=env, input=token.encode("ascii"),
            capture_output=True, timeout=120, check=True,
        )
        lines = [line[len(BOT_SESSION_PREFIX):] for line in completed.stdout.splitlines()
                 if line.startswith(BOT_SESSION_PREFIX)]
        if len(lines) != 1:
            raise ValueError
        session = parse_session(lines[0].decode("ascii"), credentials.api_id, True)
        if session.user_id != bot_id:
            raise ValueError
    except (OSError, subprocess.SubprocessError, ValueError):
        raise SetupError("Could not sign in the benchmark bot. Check TG_BOT_TOKEN and the Telegram app credentials.") from None
    return replace(credentials, sessions={**credentials.sessions, "bot": session})


def resolve_group(credentials, bin_dir, work):
    hashes = {}
    for mode in SIZE_BY_MODE:
        command = [str(py_executable(bin_dir, "pyroblack")), str(ROOT / "resolve_group.py"), mode]
        try:
            completed = subprocess.run(
                command, cwd=work, env=credentials.adapter_env("pyroblack", mode),
                stdin=subprocess.DEVNULL, capture_output=True, timeout=120, check=True,
            )
            lines = [line[len(PEER_PREFIX):] for line in completed.stdout.splitlines()
                     if line.startswith(PEER_PREFIX)]
            if len(lines) != 1 or not re.fullmatch(rb"-?\d{1,19}", lines[0]):
                raise ValueError
            value = int(lines[0])
            basic = credentials.chat_id > -1_000_000_000_000
            if not -(1 << 63) <= value < 1 << 63 or (basic and value) or (
                    not basic and mode == "premium" and value == 0):
                raise ValueError
            hashes[mode] = value
        except (subprocess.SubprocessError, ValueError):
            raise SetupError(
                f"Could not resolve the benchmark group for {mode}. Check TG_BENCH_CHAT_ID, "
                "the session, and group membership. The Premium account must see the group in its chats.",
            ) from None
    print("Benchmark group resolved for both accounts.", flush=True)
    return replace(credentials, peer_hashes=hashes)


@dataclass(frozen=True)
class Sample:
    at: float
    cpu_s: float
    rss_mib: float


@dataclass(frozen=True)
class PhaseMetrics:
    seconds: float
    cpu_s: float
    cpu_pct: float
    peak_rss_mib: float


def sample_process(pid):
    try:
        # The parenthesized comm field can contain spaces and right parentheses.
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(") ")[2].split()
        ticks = int(fields[11]) + int(fields[12])
        rss = int(fields[21])
        return Sample(CLOCK(), ticks / os.sysconf("SC_CLK_TCK"), rss * os.sysconf("SC_PAGE_SIZE") / MIB)
    except (OSError, IndexError, ValueError):
        return None


class PhaseWindow:
    def __init__(self, initial):
        self.initial = initial
        self.peak = initial.rss_mib if initial is not None else None

    def record(self, sample):
        if sample is not None:
            self.peak = max(self.peak if self.peak is not None else 0, sample.rss_mib)

    def finish(self, final):
        self.record(final)
        if self.initial is None or final is None or final.at <= self.initial.at:
            return None
        seconds = final.at - self.initial.at
        cpu = final.cpu_s - self.initial.cpu_s
        if cpu < 0:
            return None
        return PhaseMetrics(seconds, cpu, 100 * cpu / seconds, self.peak)


@dataclass
class Result:
    library: str
    mode: str
    direction: str
    expected_bytes: int
    status: str = "failed"
    elapsed_s: float | None = None
    process_s: float | None = None
    mib_s: float | None = None
    idle: PhaseMetrics | None = None
    transfer: PhaseMetrics | None = None
    home_dc: int | None = None
    media_dc: int | None = None
    flood_waits: int | None = None
    reported_wait_s: int | None = None
    sha256_verified: bool | None = None


def schedule():
    order = tuple(CLIENTS)
    for mode in SIZE_BY_MODE:
        for library in order if mode == "bot" else reversed(order):
            yield mode, library, "upload"
            yield mode, library, "download"


def sha256_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def make_payload(path, size):
    digest = hashlib.sha256()
    with path.open("xb") as stream:
        for offset in range(0, size, 4 * MIB):
            chunk = os.urandom(min(4 * MIB, size - offset))
            stream.write(chunk)
            digest.update(chunk)
    return digest.hexdigest()


def valid_int(value, low, high):
    return type(value) is int and low <= value <= high


def parse_adapter_output(output, direction, message_id):
    lines = [line[len(RESULT_PREFIX):] for line in output.splitlines() if line.startswith(RESULT_PREFIX)]
    if len(lines) != 1 or len(lines[0]) > 4096:
        raise ValueError
    row = json.loads(lines[0])
    if not isinstance(row, dict):
        raise ValueError
    elapsed = row.get("elapsed_s")
    msg = row.get("message_id")
    waits = row.get("flood_waits")
    dc = row.get("media_dc")
    if (type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed <= 0
            or not valid_int(msg, 1, 2**31 - 1) or (direction == "download" and msg != message_id)
            or (waits is not None and not valid_int(waits, 0, 2**31 - 1))
            or (dc is not None and not valid_int(dc, 1, 1000))):
        raise ValueError
    return float(elapsed), msg, waits, dc


def failure_status(log):
    if FLOOD.search(log) or re.search(rb"\bflood[ _-]?wait\b", log, re.I):
        return "flood_wait"
    log = log.upper()
    if b"BENCHMARK IDENTITY MISMATCH" in log:
        return "account_mismatch"
    if (re.search(rb"\b(?:FILE_PARTS_INVALID|FILE_TOO_BIG|FILE_SIZE_TOO_BIG)\b", log)
            or re.search(rb"EXCEEDS.{0,120}(?:UPLOAD LIMIT|FILE PART)", log)
            or b"TOO MANY PARTS" in log):
        return "size_limit"
    return "failed"


def run_adapter(library, direction, mode, path, message_id, credentials, bin_dir, work, result):
    if library in ("pyroblack", "miniproto"):
        command = [str(py_executable(bin_dir, library)),
                   str(ROOT / "adapters" / f"{library}_adapter.py")]
    else:
        command = [str(bin_dir / f"tgbench-{library}")]
    command += [mode, direction, str(path), str(message_id)]
    start = CLOCK()
    timed_out = False
    transfer = None
    events = Queue()
    protocol_error = False
    saw_done = False
    # Raw subprocess messages can include account data; keep them off stdout and out of artifacts.
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(
            command, cwd=work, env=credentials.adapter_env(library, mode),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True,
        )

        def capture():
            with proc.stdout:
                for line in proc.stdout:
                    log.write(line)
                    phase = line.rstrip(b"\r\n")
                    if phase in (READY, DONE):
                        events.put(phase)
            events.put(None)

        def acknowledge():
            try:
                proc.stdin.write(b"\n")
                proc.stdin.flush()
            except BrokenPipeError:
                return False
            return True

        def kill():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        reader = Thread(target=capture, daemon=True)
        reader.start()
        deadline = start + IDLE_S + TRANSFER_TIMEOUT_S
        try:
            while True:
                remaining = deadline - CLOCK()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, TRANSFER_TIMEOUT_S)
                try:
                    phase = events.get(timeout=min(SAMPLE_INTERVAL_S, remaining))
                except Empty:
                    if transfer is not None and not saw_done:
                        transfer.record(sample_process(proc.pid))
                    continue
                if phase is None:
                    break
                if phase == READY and transfer is None:
                    idle = PhaseWindow(sample_process(proc.pid))
                    idle_end = min(CLOCK() + IDLE_S, deadline)
                    while (remaining := idle_end - CLOCK()) > 0:
                        time.sleep(min(SAMPLE_INTERVAL_S, remaining))
                        idle.record(sample_process(proc.pid))
                    if CLOCK() >= deadline:
                        raise subprocess.TimeoutExpired(command, TRANSFER_TIMEOUT_S)
                    boundary = sample_process(proc.pid)
                    result.idle = idle.finish(boundary)
                    transfer = PhaseWindow(boundary)
                elif phase == DONE and transfer is not None and not saw_done:
                    result.transfer = transfer.finish(sample_process(proc.pid))
                    saw_done = True
                else:
                    protocol_error = True
                    kill()
                    break
                if not acknowledge():
                    protocol_error = True
                    break
            proc.wait(timeout=max(0, deadline - CLOCK()))
        except subprocess.TimeoutExpired:
            timed_out = True
            kill()
            proc.wait()
        finally:
            if proc.poll() is None:
                kill()
                proc.wait()
            proc.stdin.close()
            reader.join()
        log_end = log.seek(0, os.SEEK_END)
        log.seek(max(0, log_end - MIB))
        output = log.read()
    result.process_s = CLOCK() - start
    wait_samples = FLOOD.findall(output) + FLOOD_DELAY.findall(output)
    result.reported_wait_s = max(map(int, wait_samples), default=None)
    if protocol_error or (proc.returncode == 0 and not saw_done):
        result.status = "protocol_error"
    elif proc.returncode == 0 and not timed_out:
        try:
            (result.elapsed_s, message_id, result.flood_waits,
             result.media_dc) = parse_adapter_output(output, direction, message_id)
        except (ValueError, OverflowError, RecursionError):
            result.status = "protocol_error"
        else:
            result.status = "ok"
            return message_id
    else:
        if timed_out:
            result.status = "timeout"
        else:
            result.status = "flood_wait" if wait_samples else failure_status(output)
        if result.status == "flood_wait":
            result.flood_waits = 1
    return None


def execute(credentials, bin_dir, work, run=run_adapter, sleep=time.sleep, sizes=None):
    sizes = SIZE_BY_MODE if sizes is None else sizes
    results = []
    message_ids = {}
    blocked = set()
    next_start = None
    current_mode = None
    payload = work / "tg-bench.bin"
    for mode, library, direction in schedule():
        size = sizes[mode]
        result = Result(library, mode, direction, size, home_dc=credentials.sessions[mode].dc)
        results.append(result)
        if mode in blocked:
            result.status = "skipped_long_flood_wait"
            continue
        message_id = message_ids.get((mode, library), 0)
        if direction == "download" and not message_id:
            result.status = "skipped_no_upload"
            continue
        if current_mode != mode:
            payload.unlink(missing_ok=True)
            expected_digest = make_payload(payload, size)
            current_mode = mode
        if next_start is not None:
            sleep(max(0.0, next_start - CLOCK()))
        print(f"{mode} {library} {direction}", flush=True)
        with tempfile.TemporaryDirectory(prefix="trial-", dir=work) as trial:
            trial = Path(trial)
            path = payload if direction == "upload" else trial / "download.bin"
            new_id = run(library, direction, mode, path, message_id, credentials, bin_dir, trial, result)
            next_start = CLOCK() + COOLDOWN_S
            if result.reported_wait_s and result.reported_wait_s > COOLDOWN_S:
                blocked.add(mode)
            if result.status == "ok":
                if direction == "upload":
                    message_ids[mode, library] = new_id
                else:
                    result.sha256_verified = (path.is_file() and path.stat().st_size == size
                                              and sha256_file(path) == expected_digest)
                    if not result.sha256_verified:
                        result.status = "integrity_error"
                if result.status == "ok":
                    result.mib_s = size / MIB / result.elapsed_s
            print(f"  {result.status}" + (f" ({result.mib_s:.2f} MiB/s)" if result.mib_s else ""),
                  flush=True)
    return results


def run_url():
    slug = os.getenv("GITHUB_REPOSITORY", "")
    run_id = os.getenv("GITHUB_RUN_ID", "")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug) and run_id.isdecimal():
        return f"https://github.com/{slug}/actions/runs/{run_id}"
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        credentials = read_credentials(os.environ)
        bot_token, bot_id = read_bot_token(os.environ)
        if sys.platform != "linux" or not Path("/proc/self/stat").is_file():
            raise SetupError("The live benchmark requires Linux process counters (/proc).")
        bin_dir = args.bin_dir.resolve()
        for name in ("auragram", "gogram", "grammers"):
            if not os.access(bin_dir / f"tgbench-{name}", os.X_OK):
                raise SetupError(f"Missing executable: tgbench-{name}")
        for name in ("pyroblack", "miniproto"):
            if not os.access(py_executable(bin_dir, name), os.X_OK):
                raise SetupError(f"Missing virtual environment: {name}")
        os.umask(0o077)
        with tempfile.TemporaryDirectory(prefix="tg-bench-", dir=os.getenv("RUNNER_TEMP")) as work:
            work = Path(work)
            credentials = bootstrap_bot(credentials, bot_token, bot_id, bin_dir, work)
            credentials = resolve_group(credentials, bin_dir, work)
            results = execute(credentials, bin_dir, work)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps({
            "schema": 2,
            "finished_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "run_url": run_url(),
            "host": {"os": platform.system(), "arch": platform.machine(), "logical_cpus": os.cpu_count()},
            "cooldown_s": COOLDOWN_S,
            "idle_baseline_s": IDLE_S,
            "clients": CLIENTS,
            "results": [asdict(row) for row in results],
        }, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    except SetupError as exc:
        parser.exit(2, f"{exc}\n")
    except (OSError, ValueError, ArithmeticError):
        parser.exit(1, "Benchmark could not complete. Check runner disk space and setup.\n")


if __name__ == "__main__":
    main()
