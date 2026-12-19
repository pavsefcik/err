#!/usr/bin/env python3
"""err — explain, ask and session engine for the err launcher.

Stdlib-only, single file, python3.9 compatible. The version lives in VERSION,
not here: one copy, read by the engine and `err version`.
"""

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# ── config ──────────────────────────────────────────────────────────


def conf_path() -> str:
    """The one config file: $ERR_CONF, else the live copy in state, else the
    repo template. The engine seeds and reads the same file."""
    explicit = os.environ.get("ERR_CONF")
    if explicit:
        return explicit
    state = os.path.abspath(os.path.expanduser(
        os.environ.get("ERR_STATE_DIR") or "~/.cache/err"))
    live = os.path.join(state, "err.conf")
    return live if os.path.isfile(live) else os.path.join(SCRIPT_DIR, "err.conf")


def load_config() -> dict:
    cfg = {}
    conf_path_ = conf_path()
    if not os.path.isfile(conf_path_):
        print(f"err: config not found: {conf_path_}", file=sys.stderr)
        sys.exit(1)
    with open(conf_path_) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if key and value:
                cfg[key] = value
    return cfg


CFG = load_config()

PORT = CFG.get("port", "8080")
MLX_HOST = f"http://127.0.0.1:{PORT}"
# Everything err writes lives under one root and one uid: a fixed
# /tmp/err_shellconfig is world-readable and lets another user pre-create it.
_STATE = None


def _state_root() -> str:
    global _STATE
    if _STATE is None:
        _STATE = os.path.abspath(os.path.expanduser(
            os.environ.get("ERR_STATE_DIR") or "~/.cache/err"))
        os.makedirs(_STATE, exist_ok=True)
    return _STATE


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return float(default)


def _cfg_str(key: str, default: str = "") -> str:
    """The config value of `key`, or `default` when the key is absent/empty."""
    value = CFG.get(key)
    return default if value is None else str(value).strip()


def _cfg_bool(key: str, default: bool = False) -> bool:
    raw = _cfg_str(key).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "enabled")


def _cfg_float(key: str, default: float) -> float:
    """A float from the one config file, or `default` when absent/garbage."""
    raw = _cfg_str(key)
    try:
        return float(raw) if raw else float(default)
    except (TypeError, ValueError):
        return float(default)


def _cfg_int(key: str, default: int) -> int:
    """An int from the one config file, or `default` when absent/garbage."""
    raw = _cfg_str(key)
    try:
        return int(float(raw)) if raw else int(default)
    except (TypeError, ValueError):
        return int(default)


# Spellings of "never stop": 0 because that is the historical value, the words
# because a config file should be readable.
_NEVER = ("0", "0.0", "off", "never", "keep", "continuous")


def idle_budget_minutes():
    """How long a server err started may idle, in minutes. 0 = never stop.

    err.conf is the ONLY source: `continuous_run = on` means never, otherwise
    `idle_timeout_minutes`. `err run --idle N` / `--keep` are per-launch
    overrides and arrive as arguments, so this file carries no second copy of
    the number — the shipped err.conf states it once.

    Returns None (after one line on stderr) when err.conf cannot be read as a
    budget: reaping a model on a guess is worse than sparing it.
    """
    if _cfg_bool("continuous_run"):
        return 0.0
    raw = _cfg_str("idle_timeout_minutes").lower()
    if raw in _NEVER:
        return 0.0
    if not raw:
        print("err: %s has no idle_timeout_minutes — add it (minutes, or 0/off\n"
              "     to run continuously, or set continuous_run = on)"
              % conf_path(), file=sys.stderr)
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        print("err: idle_timeout_minutes = '%s' in %s is not a number\n"
              "     (use minutes, or 0/off for continuous run)"
              % (raw, conf_path()), file=sys.stderr)
        return None


# The MLX endpoint is a contract: `backend = mlx` in err.py, the pi extension and
# every other client read the same port. err.conf states it (`mlx_port`); the
# default lives here and in `_ERR_MLX_PORT` in the engine, one per language,
# because the two are separate processes and neither can read the other's.
MLX_PORT = _cfg_int("mlx_port", 11500)


def mlx_origin() -> str:
    """`http://127.0.0.1:<mlx_port>` — the endpoint err starts and talks to."""
    return "http://127.0.0.1:%d" % MLX_PORT


# How often the idle watchdog wakes up, and how much CPU a server must have
# burned between two polls to count as "busy". ERR_WATCHDOG_POLL exists for the
# tests, which cannot wait 20 seconds per tick.
WATCHDOG_POLL = max(0.05, _env_float("ERR_WATCHDOG_POLL", 20))
WATCHDOG_CPU_DELTA = 0.25

# A connection counts as activity for this long after it APPEARS, and no
# longer. A pooled keep-alive socket an app has held open for an hour is not
# use, and without this bound one such client pins a model forever — the
# server's own CPU (generation) and err's heartbeat are the real signals.
# 0 = connections never count on their own. Read at arm time, like the budget:
# a reaper keeps what err.conf said when it started.
def socket_grace_seconds() -> float:
    return max(0.0, _env_float(
        "ERR_SOCKET_GRACE", _cfg_float("idle_socket_grace_seconds", 60.0)))


# Under macOS memory pressure an idle server is dropped this much sooner: the
# weights are the first thing worth giving back, and a cold start beats a swap
# storm. 0 disables the override.
def pressure_timeout_minutes() -> float:
    return max(0.0, _env_float(
        "ERR_IDLE_PRESSURE_MIN",
        _cfg_float("idle_timeout_pressure_minutes", 1.0)))


def heartbeat_file(port=None) -> str:
    """Activity stamp for one server.

    fm keeps its historical unattributed `fm_heartbeat`; every MLX server gets
    its own per-port stamp, so a chat on :11501 never keeps the model on :11500
    alive (and vice versa).
    """
    if port is None:
        return os.path.join(_state_root(), "fm_heartbeat")
    return os.path.join(_state_root(), "mlx_heartbeat-%s" % port)


def fm_log_path() -> str:
    path = os.path.join(_state_root(), "logs")
    os.makedirs(path, exist_ok=True)
    return os.path.join(path, "fm.log")


def shell_config_cache_path() -> str:
    return os.path.join(_state_root(), "shellconfig.json")
SHELL_CONFIG_MARKER = "@@FUNCTIONS@@"
FUNC_BODY_LIMIT = 300

SESSION_MAX_AGE = 7 * 24 * 60 * 60
SESSION_MAX_COUNT = 50
# A session is saved, and offered by `err resume`, as soon as it has this many
# answers. An empty conversation has nothing to resume and is never written.
SESSION_MIN_TURNS = 1
SUGGEST_BYTE_LIMIT = 400

# ── help ────────────────────────────────────────────────────────────


# ── fm server management ────────────────────────────────────────


def health_ok(base_url: str = MLX_HOST) -> bool:
    try:
        req = urllib.request.Request(f"{base_url}/v1/models", method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_COLORS = (45, 51, 87, 123, 129, 165, 201, 207, 214, 220)


class Spinner:
    """One-line progress that animates only on a terminal.

    Piped output (`err hi | pbcopy`, tests, CI) gets the message once and a
    plain final line instead of carriage returns, so capture stays readable.
    """

    def __init__(self, message, stream=None):
        self.message = message
        self.stream = stream if stream is not None else sys.stderr
        try:
            self.tty = bool(self.stream.isatty())
        except Exception:
            self.tty = False
        self.frame = 0
        self.active = False

    def announce(self):
        if self.tty:
            self.tick()
        else:
            print(self.message, file=self.stream)

    def tick(self):
        if not self.tty:
            return
        idx = self.frame % len(SPINNER_FRAMES)
        frame = SPINNER_FRAMES[idx]
        color = SPINNER_COLORS[idx % len(SPINNER_COLORS)]
        self.stream.write("\r\033[K\033[38;5;%dm%s\033[0m %s" % (color, frame, self.message))
        self.stream.flush()
        self.frame += 1
        self.active = True

    def stop(self, final=None):
        if self.tty and self.active:
            self.stream.write("\r\033[K")
            self.stream.flush()
            self.active = False
        if final:
            self.stream.write(final + "\n")
            self.stream.flush()


# The model's voice. `arr //` is err's own separator (the help screen and the
# version line carry it too), and the colour is the one accent nothing else
# claims: menu chrome is 1;35 magenta, the prompts are 1;36 cyan, 212 pink is
# the catalog headers and launch status. Amber keeps the answer out of all
# three lanes while staying warm enough to read as "this is the reply".
# Escapes are emitted only for a terminal: `err "<q>" | pbcopy`, CI and the
# tests get plain text.
ANSWER_PREFIX = "arr // "
_ANSWER_ACCENT = "\033[1;38;5;214m"
# The human's voice in a replayed conversation. Cyan is the prompt colour, so
# `err //` reads as input while the model's `arr //` stays amber; the two must
# never be mistaken for each other when `err resume` rebuilds a session.
QUESTION_PREFIX = "err // "
_QUESTION_ACCENT = "\033[1;36m"
_RESET = "\033[0m"


def _prefix(text: str, accent: str) -> str:
    """Colour an introducer only when stdout is a terminal."""
    if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
        return text
    return accent + text.rstrip() + _RESET + " "


def answer_prefix() -> str:
    """The `arr // ` introducer, coloured only when stdout is a terminal."""
    return _prefix(ANSWER_PREFIX, _ANSWER_ACCENT)


def question_prefix() -> str:
    """The `err // ` introducer for the human's turns in a replay."""
    return _prefix(QUESTION_PREFIX, _QUESTION_ACCENT)


def mlx_health(base_url: str):
    """Parsed /health body, or None when the server has no health endpoint."""
    try:
        req = urllib.request.Request(f"{base_url}/health", method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def mlx_preload_failure(data) -> str:
    """The first startup-preload error in a /health body, or "".

    mlx-vlm keeps serving after a preload failure (the model is simply not
    there), so /v1/models still answers 200. Without this distinction the
    caller polls a server that can never become ready.
    """
    if not isinstance(data, dict):
        return ""
    failures = data.get("preload_failures")
    if not isinstance(failures, dict) or not failures:
        return ""
    for item in failures.values():
        if isinstance(item, dict) and item.get("error"):
            return str(item["error"])
    return "startup preload failed"


def mlx_state(base_url: str) -> tuple:
    """(ready, failure) for a server. failure is "" while it is still loading."""
    data = mlx_health(base_url)
    if data is None:
        return health_ok(base_url), ""
    failure = mlx_preload_failure(data)
    if failure:
        return False, failure
    if "model_ready" in data:
        return bool(data.get("model_ready")), ""
    return True, ""


def mlx_ready(base_url: str) -> bool:
    """True once the server can answer a chat request, not merely listen.

    mlx-vlm serves /v1/models while its startup preload is still running and
    rejects the first chat request with 503 `model_loading`. /health exposes
    the real state; a server without /health (fm, another OpenAI server)
    falls back to plain liveness so this never becomes a false negative.
    """
    return mlx_state(base_url)[0]


# A newer model than the installed mlx-vlm is the common cause of a preload
# failure ("Model type inkling2_loop not supported" / a missing mlx_vlm
# module). Name the one command that fixes it instead of making the user
# infer it from a traceback.
MLX_UNSUPPORTED_RE = re.compile(
    r"(model type .*not supported|unsupported (model|architecture)|"
    r"no module named ['\"]?mlx_vlm)",
    re.IGNORECASE,
)


def mlx_upgrade_hint(failure: str) -> None:
    if failure and MLX_UNSUPPORTED_RE.search(failure):
        print("err: this model needs a newer mlx-vlm — update it: err update --deps",
              file=sys.stderr)


def wait_mlx_ready(base_url: str, model: str, timeout: float = 900.0) -> bool:
    """Wait out mlx-vlm's startup preload instead of failing on it."""
    ready, failure = mlx_state(base_url)
    if ready:
        return True
    if failure:
        print("err: %s failed to load — %s" % (model, failure), file=sys.stderr)
        mlx_upgrade_hint(failure)
        return False
    spinner = Spinner("starting %s on %s" % (model, base_url))
    spinner.announce()
    deadline = time.time() + timeout
    while time.time() < deadline:
        spinner.tick()
        time.sleep(0.5)
        ready, failure = mlx_state(base_url)
        if ready:
            spinner.stop("ready %s on %s" % (model, base_url))
            return True
        if failure:
            spinner.stop()
            print("err: %s failed to load — %s" % (model, failure), file=sys.stderr)
            mlx_upgrade_hint(failure)
            return False
    spinner.stop()
    return False


def touch_heartbeat(port=None) -> None:
    try:
        with open(heartbeat_file(port), "w") as f:
            f.write(str(time.time()))
    except OSError:
        pass


def touch_heartbeat_if_armed(port) -> None:
    """Stamp a port's heartbeat only if a model err started lives there.

    err talks to servers it did not start too (a remote base URL, someone
    else's server); it must not leave heartbeat files for those.
    """
    if port is not None and os.path.isfile(heartbeat_file(port)):
        touch_heartbeat(port)


def url_port(url: str, default=None):
    """Port of an OpenAI base URL, as an int, or `default` (the MLX port)."""
    if default is None:
        default = MLX_PORT
    try:
        port = urllib.parse.urlsplit(url).port
    except ValueError:
        port = None
    return port if port else default


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _proc_start(pid: int):
    """`ps -o lstart=` for `pid`, or None.

    The watchdog is armed with a bare pid. Between launch and reap that pid can
    be recycled, and SIGTERM would then hit an unrelated process; macOS has no
    /proc, so the process start time is the cheap identity check.
    """
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-o", "lstart=", "-p", str(pid)],
            stderr=subprocess.DEVNULL,
        ).decode("ascii", "replace").strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return out or None


def _server_label(pid: int) -> str:
    """Best-effort model id of `pid`: err renames the server to its model."""
    try:
        cmd = subprocess.check_output(
            ["/bin/ps", "-o", "command=", "-p", str(pid)],
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", "replace").strip()
    except (OSError, subprocess.CalledProcessError):
        return ""
    if not cmd:
        return ""
    if "--model " in cmd:
        return cmd.split("--model ", 1)[1].split(" ", 1)[0]
    return cmd.split(" ", 1)[0]


def memory_pressure() -> bool:
    """True while macOS reports memory pressure (warning or critical).

    `kern.memorystatus_vm_pressure_level` is 1 normal, 2 warning, 4 critical.
    ERR_MEMORY_PRESSURE forces the answer for tests; an unreadable level means
    "no pressure", because reaping on doubt is worse than sparing a model.
    """
    forced = os.environ.get("ERR_MEMORY_PRESSURE", "").strip().lower()
    if forced in ("1", "true", "yes", "on"):
        return True
    if forced in ("0", "false", "no", "off"):
        return False
    try:
        out = subprocess.check_output(
            ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
            stderr=subprocess.DEVNULL,
        ).decode("ascii", "replace").strip()
    except (OSError, subprocess.CalledProcessError):
        return False
    return _safe_int(out, 1) >= 2


def _cpu_seconds(pid: int):
    """Cumulative CPU time of `pid` in seconds, or None.

    os.times() is process-wide, not per pid, so `ps -o time=` is the only
    stdlib-reachable source. Generations and model loads always burn CPU; a
    server sitting on a loaded model does not.
    """
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-o", "time=", "-p", str(pid)],
            stderr=subprocess.DEVNULL,
        ).decode("ascii", "replace").strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    if not out:
        return None
    days = 0
    if "-" in out:
        head, _, out = out.partition("-")
        try:
            days = int(head)
        except ValueError:
            return None
    total = float(days) * 86400.0
    try:
        for part in out.split(":"):
            total = total * 60.0 + float(part)
    except ValueError:
        return None
    return total


def _port_busy(port: int) -> bool:
    """True while any client still holds a connection to `port`."""
    try:
        out = subprocess.check_output(
            ["lsof", "-nP", "-iTCP:%d" % port, "-sTCP:ESTABLISHED", "-t"],
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return False
    return bool(out.strip())


def _cpu_delta_threshold() -> float:
    """CPU seconds between two polls that count as work.

    Scaled to the poll interval: with the production 20 s tick a busy server
    burns far more than 0.25 s, while a lowered poll (tests) would otherwise
    never reach an absolute threshold and reap a working server.
    """
    return max(0.01, min(WATCHDOG_CPU_DELTA, WATCHDOG_POLL * 0.25))


def watchdog_log(message: str) -> None:
    """Append one breadcrumb to state/logs/watchdog.log.

    A model that vanishes silently is indistinguishable from a crash, and the
    user's only evidence would be a port that stopped answering.
    """
    try:
        path = os.path.join(_state_root(), "logs")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "watchdog.log"), "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), message))
    except OSError:
        pass


def watchdog_loop(pid: int, port=None, idle_minutes=None) -> None:
    """SIGTERM `pid` after the server has been idle for `idle_minutes`.

    Activity, in the order it maps to real use:

    * the heartbeat err's own requests stamp (`mlx_heartbeat-<port>`),
    * CPU burned since the last poll — generation by ANY client, including an
      app that stamps nothing and keeps no socket open (an OpenAI SDK),
    * a connection that has just appeared, for `idle_socket_grace_seconds`.
      Not "any open socket": a pooled keep-alive connection would otherwise
      pin a model forever.

    `idle_minutes` is the launch override (`err run --idle 45m` / `--keep`).
    With no override the budget comes from `idle_budget_minutes()`, i.e. from
    err.conf alone (`continuous_run`, else `idle_timeout_minutes`). Under
    memory pressure the limit drops to `idle_timeout_pressure_minutes`.
    """
    hb = heartbeat_file(port)
    if idle_minutes is None:
        idle_minutes = idle_budget_minutes()
        if idle_minutes is None:
            return              # unreadable config: never reap on a guess
    if float(idle_minutes) <= 0:
        return                  # 0 = never stop (also what `--keep` means)
    timeout = max(0.02, float(idle_minutes) * 60.0)
    # Captured at arm time, like the budget: a reaper keeps what err.conf said
    # when it started, so an edit cannot change the rule mid-flight.
    grace = socket_grace_seconds()
    pressure_limit = pressure_timeout_minutes()
    cpu_delta = _cpu_delta_threshold()
    cpu_prev = _cpu_seconds(pid)
    ident = _proc_start(pid)
    last = time.time()          # grace: never reap right after arming
    grace_until = last
    busy_prev = False
    while True:
        time.sleep(WATCHDOG_POLL)
        if not _pid_alive(pid):
            return
        now = time.time()
        if ident is not None:
            fresh = _proc_start(pid)
            if fresh is not None and fresh != ident:
                # The original died and the pid was recycled: never SIGTERM a
                # stranger.
                return
        try:
            # Clamped to `now`: a heartbeat with a future mtime (clock skew,
            # a restored file) must not pin the server awake forever.
            last = max(last, min(os.path.getmtime(hb), now))
        except OSError:
            pass
        if port is not None:
            cpu = _cpu_seconds(pid)
            if cpu is not None and cpu_prev is not None \
                    and cpu - cpu_prev >= cpu_delta:
                last = now
            cpu_prev = cpu
            busy = _port_busy(port)
            if busy and not busy_prev:
                grace_until = now + grace         # a client just showed up
            busy_prev = busy
            if busy and now <= grace_until:
                last = now
        limit = timeout
        pressure = memory_pressure()
        if pressure and pressure_limit > 0:
            limit = min(limit, pressure_limit * 60.0)
        if now - last >= limit:
            _reap(pid, port, hb, now - last, pressure)
            return


def _reap(pid: int, port, hb: str, idle_seconds: float, pressure: bool) -> None:
    """Stop an idle server and leave a breadcrumb saying why."""
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    label = _server_label(pid) or ("pid %d" % pid)
    where = (":%s" % port) if port is not None else ""
    if idle_seconds >= 60:
        why = "idle %.0fm" % (idle_seconds / 60.0)
    else:
        why = "idle %.0fs" % idle_seconds
    if pressure:
        why += ", memory pressure"
    watchdog_log("stopped %s on %s after %s" % (label, where or "the server", why))
    # Drop the heartbeat: a file left behind would let a later err adopt (and
    # reap) a server on this port that it did not start.
    try:
        os.unlink(hb)
    except OSError:
        pass


def spawn_idle_watchdog(server_pid: int, port=None, idle_minutes=None) -> None:
    """Arm a detached idle watchdog for a server err started.

    Both start paths call this: err.py's own `ensure_running` (fm) and the
    engine's `_err_headless_launch` (the MLX model on :11500).
    """
    cmd = [sys.executable, os.path.abspath(__file__), "--watchdog-run",
           str(server_pid)]
    if port is not None:
        cmd += ["--port", str(port)]
    if idle_minutes is not None:
        cmd += ["--idle", str(idle_minutes)]
    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def ensure_running() -> bool:
    if health_ok():
        touch_heartbeat()
        if not os.path.isfile(shell_config_cache_path()):
            build_shell_config_cache()
        return True

    spinner = Spinner("starting apple-fm on %s" % MLX_HOST)
    spinner.announce()
    log_path = fm_log_path()
    log = open(log_path, "w")

    cmd = [
        "fm", "serve",
        "--host", "127.0.0.1",
        "--port", PORT,
    ]

    proc = subprocess.Popen(cmd, stdout=log, stderr=log, start_new_session=True)

    for _ in range(120):
        spinner.tick()
        time.sleep(0.5)
        if health_ok():
            spinner.stop("ready apple-fm on %s" % MLX_HOST)
            touch_heartbeat()
            build_shell_config_cache()
            spawn_idle_watchdog(proc.pid)
            return True

    spinner.stop()
    print(f"err: fm server failed to start. Check {log_path}", file=sys.stderr)
    return False


# ── backend selection ──────────────────────────────────────────────


FM_MODEL_IDS = ("apple-fm", "system", "pcc")


def last_model_id() -> str:
    """The model the user last ran or swapped to (empty if none)."""
    try:
        with open(os.path.join(state_dir(), "last-model")) as f:
            return f.readline().strip()
    except OSError:
        return ""


def backend_name() -> str:
    """Which backend answers, following the model the user selected.

    `last-model` is the selection (the engine writes it on every run/swap), so
    it wins over a stale `backend` line: an apple-fm last-model must answer
    through fm even if err.conf still says mlx, and an MLX last-model must use
    :11500 even if the file still says fm. `backend = pcc` is the one fm flavor
    last-model cannot express, so it survives an apple-fm selection.
    """
    env = (os.environ.get("ERR_BACKEND") or "").strip().lower()
    if env:
        return env
    explicit_mlx = (os.environ.get("ERR_MLX_MODEL") or CFG.get("mlx_model") or "").strip()
    if explicit_mlx:
        return "mlx"
    configured = (CFG.get("backend", "fm") or "fm").strip().lower()
    selected = last_model_id()
    if selected in FM_MODEL_IDS:
        return "pcc" if configured == "pcc" else "fm"
    if selected:
        return "mlx"
    return configured or "fm"


def mlx_base_url() -> str:
    url = os.environ.get("ERR_BASE_URL") or _cfg_str("mlx_base_url", mlx_origin())
    return url.strip().rstrip("/")


def mlx_model_id() -> str:
    """The model id the :11500 server is serving.

    err.conf's `model_id` (`system` / `pcc`) belongs to the fm backend. Sending
    it to the MLX server makes mlx-vlm try to load a HuggingFace repo called
    "system" and fail with Repository Not Found. The model manager records what
    it started in `last-model`.
    """
    explicit = (os.environ.get("ERR_MLX_MODEL") or CFG.get("mlx_model") or "").strip()
    if explicit:
        return explicit
    model = last_model_id()
    return "" if model in FM_MODEL_IDS else model


def autostart_enabled() -> bool:
    v = (os.environ.get("ERR_MLX_AUTOSTART") or CFG.get("mlx_autostart", "on"))
    return v.strip().lower() not in ("0", "off", "false", "no")


def autostart_mlx(base: str, model: str) -> bool:
    """Bring :11500 up by asking the engine, so a question never needs `err run`.

    Launching lives in err-models.zsh (weights, flags, APC, MoE); err.py only
    asks for it. The engine stops whatever else is on :11500 first, and waits
    for the weights — which is why there is no timeout here.
    """
    engine = os.path.join(SCRIPT_DIR, "err-models.zsh")
    if not os.path.isfile(engine):
        print(f"err: engine missing: {engine} — re-run install.sh", file=sys.stderr)
        return False
    # The engine prints the one startup line ("Starting <model> on <url>");
    # repeating it here made every autostart read as two different events.
    # Data on stdout is err's contract: the engine's chatter goes to stderr.
    # A real stderr fd keeps it live during a multi-minute load; without one
    # (embedded callers) drop it rather than crashing.
    chatter = sys.stderr
    try:
        chatter.fileno()
    except Exception:
        chatter = subprocess.DEVNULL
    try:
        rc = subprocess.call(
            ["zsh", engine, "ensure", model],
            stdout=chatter,
            stderr=chatter,
        )
    except OSError as exc:
        print(f"err: could not run the engine: {exc}", file=sys.stderr)
        return False
    if rc != 0:
        print(f"err: starting {model} failed (exit {rc})", file=sys.stderr)
        return False
    # `ensure` already waits for the model to become ready. Do not gate success
    # on a second, instantaneous health probe: a transient reconnect between
    # ensure's return and this probe used to report a false "server not
    # reachable". prepare_backend() performs the bounded readiness wait next.
    return True


def prepare_backend() -> tuple:
    """Return (base_url, model_id) for the configured backend."""
    backend = backend_name()
    if backend == "mlx":
        base = mlx_base_url()
        model = mlx_model_id()
        if not model:
            print(
                "err: no MLX model selected — run: err run <model>",
                file=sys.stderr,
            )
            sys.exit(1)
        # Never start fm for the mlx backend. When :11500 is down, start the
        # chosen model instead of telling the user to run `err run` first; the
        # engine swaps out a different model if one is already serving.
        if not health_ok(base):
            if not (autostart_enabled() and autostart_mlx(base, model)):
                print(
                    f"err: mlx server not reachable at {base} — start it with: err run {model}",
                    file=sys.stderr,
                )
                sys.exit(1)
            model = mlx_model_id() or model
        # /v1/models answers throughout mlx-vlm's startup preload, so a server
        # that looks up can still 503 the first request. Wait for the real
        # readiness signal rather than making the user re-run the question.
        if not wait_mlx_ready(base, model):
            print(
                f"err: {model} never became ready on {base} — see the log in {os.path.join(_state_root(), 'logs')}",
                file=sys.stderr,
            )
            sys.exit(1)
        touch_heartbeat_if_armed(url_port(base))
        return base, model

    # fm and pcc both use the on-device fm server.
    if not ensure_running():
        sys.exit(1)
    model_id = "pcc" if backend == "pcc" else CFG.get("model_id", "system")
    return MLX_HOST, model_id


# ── shell-config cache ──────────────────────────────────────────────
# Dumped once when the fm server starts; looked up per call.


def _strip_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def parse_shell_config(dump: str) -> tuple:
    aliases = {}
    functions = {}
    if SHELL_CONFIG_MARKER in dump:
        alias_part, _, func_part = dump.partition(SHELL_CONFIG_MARKER)
    else:
        alias_part, func_part = dump, ""

    for line in alias_part.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip()
        if name:
            aliases[name] = _strip_quotes(value)

    func_name = None
    body = []
    for line in func_part.splitlines():
        stripped = line.strip()
        m = re.match(r"^(?:function\s+)?(\S+)\s*\(\s*\)\s*\{?\s*$", stripped)
        if m:
            if func_name:
                functions[func_name] = " ".join(body)[:FUNC_BODY_LIMIT]
            func_name = m.group(1)
            body = []
        elif func_name is not None:
            body.append(stripped)
    if func_name:
        functions[func_name] = " ".join(body)[:FUNC_BODY_LIMIT]

    return aliases, functions


def build_shell_config_cache() -> None:
    """Dump the shell's aliases and functions into the cache file."""
    try:
        dump = subprocess.run(
            ["zsh", "-ic", f'alias; print -r -- "{SHELL_CONFIG_MARKER}"; functions'],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return
    aliases, functions = parse_shell_config(dump)
    try:
        with open(shell_config_cache_path(), "w") as f:
            json.dump({"aliases": aliases, "functions": functions}, f)
    except OSError:
        pass


def load_shell_config() -> dict:
    try:
        with open(shell_config_cache_path()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


SHELL_CONFIG_TTL = 3600  # seconds; also rebuilt when ~/.zshrc is newer


def ensure_shell_config_cache() -> None:
    """Make sure the alias/function dump exists and is not stale.

    It used to be built only when err started the fm server, so with
    `backend = mlx` it was never built at all and err explained the user's
    aliases as if they were unrelated commands (`ports` -> "MacPorts").
    """
    path = shell_config_cache_path()
    try:
        built_at = os.path.getmtime(path)
    except OSError:
        built_at = 0.0
    newest_rc = 0.0
    for rc in ("~/.zshrc", "~/.zshenv", "~/.zprofile", "~/.bashrc", "~/.bash_profile"):
        try:
            newest_rc = max(newest_rc, os.path.getmtime(os.path.expanduser(rc)))
        except OSError:
            pass
    fresh = built_at > 0         and (time.time() - built_at) < SHELL_CONFIG_TTL         and built_at >= newest_rc
    if not fresh:
        build_shell_config_cache()


def shell_defn(cmd: str) -> str:
    first = cmd.split()[0] if cmd.split() else cmd
    ensure_shell_config_cache()
    cfg = load_shell_config()
    aliases = cfg.get("aliases", {})
    functions = cfg.get("functions", {})
    if first in aliases:
        return f"alias: {aliases[first]}"
    if first in functions:
        return f"function: {functions[first]}"
    return ""


# ── sessions ─────────────────────────────────────────────────────────


def state_dir() -> str:
    return os.path.abspath(
        os.path.expanduser(os.environ.get("ERR_STATE_DIR") or "~/.cache/err")
    )


def sessions_dir() -> str:
    return os.path.join(state_dir(), "sessions")


def drafts_dir() -> str:
    """Legacy home for a not-yet-resumable session (older err versions).

    One-answer conversations are saved sessions now. This directory is still
    read for those old files, and `prune_sessions` ages them out, but nothing
    writes here any more.
    """
    return os.path.join(state_dir(), "drafts")


def session_path(sid: str) -> str:
    return os.path.join(sessions_dir(), f"{sid}.json")


def draft_path(sid: str) -> str:
    return os.path.join(drafts_dir(), f"{sid}.json")


def valid_session_id(sid: str) -> bool:
    try:
        uuid.UUID(sid)
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def current_session_id() -> str:
    sid = os.environ.get("_ERR_SESSION_ID", "").strip()
    if sid and valid_session_id(sid):
        return sid
    return str(uuid.uuid4())


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def session_context_tokens(sess: dict) -> int:
    """The most recent request's total = the conversation's current size.

    `sess["tokens"]` is cumulative usage: every request re-sends the history,
    so adding those totals counts the same prompt again on each turn. The
    prompt counter wants what the *next* request will carry, which is the last
    turn's `tokens`. Session files written before `context_tokens` existed
    derive it from their last turn.
    """
    if "context_tokens" in sess:
        return _safe_int(sess.get("context_tokens", 0))
    turns = sess.get("turns") or []
    if turns:
        return _safe_int(turns[-1].get("tokens", 0))
    return 0


def default_session(sid: str) -> dict:
    now = int(time.time())
    return {
        "id": sid,
        "created_at": now,
        "last_used": now,
        "pid": os.getppid(),
        "tty": current_tty(),
        "cwd": os.getcwd(),
        "title": "",
        "turns": [],
        # Cumulative usage: every request's prompt+completion added up.
        "tokens": 0,
        # The most recent request's total, i.e. the size of the conversation
        # the next turn will carry. This is what the RPROMPT shows.
        "context_tokens": 0,
    }


def current_tty() -> str:
    try:
        if sys.stdin.isatty():
            return os.path.basename(os.ttyname(sys.stdin.fileno()))
    except (OSError, ValueError, AttributeError):
        pass
    return os.environ.get("TTY", "") or "?"


def load_session(sid: str):
    for path in (session_path(sid), draft_path(sid)):
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        data.setdefault("id", sid)
        data.setdefault("created_at", 0)
        data.setdefault("last_used", 0)
        data.setdefault("pid", 0)
        data.setdefault("tty", "?")
        data.setdefault("cwd", "")
        data.setdefault("title", "")
        data.setdefault("turns", [])
        data.setdefault("tokens", 0)
        data.setdefault("context_tokens", session_context_tokens(data))
        return data
    return None


def _write_session_file(path: str, sess: dict) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    payload = json.dumps(sess, ensure_ascii=False)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(payload)
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _remove_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def save_session(sess: dict) -> None:
    """Persist a session once it has an answer.

    One answer is enough to make a conversation worth resuming, so it goes
    straight to `sessions/` and `err resume` lists it. An empty session leaves
    no file at all. A legacy one-answer draft from an older err is removed on
    its first save here, promoting that conversation.
    """
    sid = sess["id"]
    turns = sess.get("turns") or []
    if len(turns) >= SESSION_MIN_TURNS:
        _write_session_file(session_path(sid), sess)
        _remove_file(draft_path(sid))
        return
    _remove_file(session_path(sid))
    _remove_file(draft_path(sid))


def session_files() -> list:
    d = sessions_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return []
    return [os.path.join(d, n) for n in names if n.endswith(".json")]


def load_all_sessions() -> list:
    sessions = []
    for path in session_files():
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        # A live file from an older err may still hold an empty conversation;
        # it is not something `err resume` should offer.
        if len(data.get("turns") or []) < SESSION_MIN_TURNS:
            continue
        # Promote the old cumulative-only shape: `resume` saves this dict, so
        # the next reader gets the explicit context value too.
        data.setdefault("context_tokens", session_context_tokens(data))
        sessions.append(data)
    return sessions


def prune_sessions() -> None:
    """Drop empty, old or excess sessions; legacy drafts are aged out too."""
    entries = []
    for path in session_files():
        try:
            with open(path) as f:
                data = json.load(f)
            last_used = _safe_int(data.get("last_used", 0))
            turns = len(data.get("turns") or [])
        except (OSError, json.JSONDecodeError, AttributeError):
            last_used = 0
            turns = 0
        # Clean up empty leftovers (`err resume` already hides these).
        if turns < SESSION_MIN_TURNS:
            _remove_file(path)
            continue
        entries.append((path, last_used))
    entries.sort(key=lambda item: item[1], reverse=True)
    now = int(time.time())
    for index, (path, last_used) in enumerate(entries):
        expired = last_used <= 0 or now - last_used > SESSION_MAX_AGE
        if index >= SESSION_MAX_COUNT or expired:
            _remove_file(path)
    # Legacy one-answer drafts from older err are no longer written; the same
    # age/count bounds keep one dead shell from leaking one.
    try:
        names = os.listdir(drafts_dir())
    except OSError:
        names = []
    drafts = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(drafts_dir(), name)
        try:
            with open(path) as f:
                last_used = _safe_int(json.load(f).get("last_used", 0))
        except (OSError, json.JSONDecodeError, AttributeError):
            last_used = 0
        drafts.append((path, last_used))
    drafts.sort(key=lambda item: item[1], reverse=True)
    for index, (path, last_used) in enumerate(drafts):
        expired = last_used <= 0 or now - last_used > SESSION_MAX_AGE
        if index >= SESSION_MAX_COUNT or expired:
            _remove_file(path)


def write_counter_file(env_name: str, total: int) -> None:
    path = os.environ.get(env_name)
    if not path:
        return
    try:
        with open(path, "w") as f:
            f.write(f"{total}\n")
    except OSError:
        pass


def write_tokens_file(total: int) -> None:
    write_counter_file("_ERR_TOKENS_FILE", total)


def write_turns_file(total: int) -> None:
    write_counter_file("_ERR_TURNS_FILE", total)


def publish_session_state(sess: dict) -> None:
    """Mirror the current conversation's counters to the shell's files.

    The launcher cannot see a session dict, so the RPROMPT counter is driven by
    these two files. The token value is the current context size (the latest
    request's total), not the cumulative usage: re-counting the re-sent history
    made the prompt grow far faster than the conversation. `new` / `clear`
    publish 0/0 and `resume` adopts the resumed session's own numbers.
    """
    write_tokens_file(session_context_tokens(sess))
    write_turns_file(len(sess.get("turns") or []))


# ── redaction ───────────────────────────────────────────────────────

REDACTION_PATTERNS = [
    (
        re.compile(r"([A-Z_]*(?:KEY|TOKEN|SECRET|PASSWORD)[A-Z_]*=)\S*"),
        r"\1«redacted»",
    ),
    (re.compile(r"\bghp_[A-Za-z0-9]+"), "«redacted»"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]+"), "«redacted»"),
    (re.compile(r"(Bearer\s+)\S+"), r"\1«redacted»"),
]


def redact(text: str) -> str:
    if not text:
        return text
    for pattern, replacement in REDACTION_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# ── conversation window ─────────────────────────────────────────────


def history_turn_limit() -> int:
    return max(0, _safe_int(CFG.get("history_turns", "6"), 6))


def conversation_messages(system_prompt: str, sid: str, user_content: str) -> list:
    sess = load_session(sid) or default_session(sid)
    prior = sess.get("turns", [])[-history_turn_limit():] if history_turn_limit() else []
    messages = [{"role": "system", "content": system_prompt}]
    for turn in prior:
        if turn.get("q"):
            messages.append({"role": "user", "content": turn["q"]})
        if turn.get("a"):
            messages.append({"role": "assistant", "content": turn["a"]})
    messages.append({"role": "user", "content": user_content})
    return messages


def single_line(text: str) -> str:
    """One line for menus, rows and titles: every line break becomes one space.

    A session title can come from a multi-line question or an older session
    file. `err resume` prints one row per session, so a raw newline there splits
    a row in half and the next row parses as part of the title.
    """
    return re.sub(r"[\r\n]+", " ", text or "").strip()


def quoted_title(title: str) -> str:
    """Always single-quote a resume title, even when it needs no quoting.

    `shlex.quote` leaves a plain word bare, but the menu wants a visible
    boundary around the title: `err resume 1  5m  'hi'`.
    """
    return "'" + title.replace("'", "'\\''") + "'"


def _session_title(user_content: str, command: str) -> str:
    """One readable line for `err resume`.

    An explain turn has no question, so its "user content" is the whole
    `Command: … / Exit code: … / <prompt>` block; the command is the useful
    part. Either way the title is collapsed to a single line.
    """
    command = " ".join((command or "").split())
    if command:
        return ("explain: " + command)[:60]
    return " ".join((user_content or "").split())[:60]


def record_turn(sid: str, user_content: str, answer: str, cmd: str, exit_code: int, tokens: int,
                title: str = "") -> None:
    sess = load_session(sid) or default_session(sid)
    q = redact(user_content)
    a = redact(answer)
    c = redact(cmd)
    if not sess.get("turns") and not sess.get("title"):
        # `title` is caller-supplied from the RAW command/question (see the
        # callers), so it must go through the same redaction as the turn.
        sess["title"] = single_line(redact(title or _session_title(user_content, c)))[:60]
    sess["turns"].append({"q": q, "a": a, "cmd": c, "exit": exit_code, "tokens": tokens})
    sess["tokens"] = _safe_int(sess.get("tokens", 0)) + tokens
    sess["context_tokens"] = _safe_int(tokens)
    sess["last_used"] = int(time.time())
    save_session(sess)
    publish_session_state(sess)


# ── suggested command ───────────────────────────────────────────────

FENCED_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)


def _first_line_of_block(block: str):
    for line in block.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return None


def first_fenced_line(text: str):
    match = FENCED_BLOCK_RE.search(text or "")
    if not match:
        return None
    return _first_line_of_block(match.group(1))


def last_fenced_line(text: str):
    """The suggestion is the *last* block: the prompt asks the model to end
    its answer with it, so an earlier example cannot shadow the real command.
    """
    match = None
    for match in FENCED_BLOCK_RE.finditer(text or ""):
        pass
    if match is None:
        return None
    return _first_line_of_block(match.group(1))


def zsh_safe_command(command: str) -> str:
    """Make a suggested command safe for an interactive zsh.

    History expansion fires on `!` outside single quotes: inside double quotes
    it eats the closing quote (the `dquote>` trap), unquoted it aborts with
    "event not found". A literal double-quoted span can simply become single
    quoted (the nicer answer); otherwise `!` is escaped, which zsh undoes.
    """
    out = []
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch == "'":
            end = command.find("'", i + 1)
            end = n - 1 if end < 0 else end
            out.append(command[i:end + 1])
            i = end + 1
            continue
        if ch == '"':
            raw, escaped, j = [], [], i + 1
            while j < n:
                cur = command[j]
                if cur == "\\" and j + 1 < n:
                    raw.append(command[j:j + 2])
                    escaped.append(command[j:j + 2])
                    j += 2
                    continue
                if cur == '"':
                    break
                if cur == "!":
                    escaped.append("\\!")
                else:
                    escaped.append(cur)
                raw.append(cur)
                j += 1
            inner, fixed = "".join(raw), "".join(escaped)
            if "!" in inner and not any(c in inner for c in "'$`\\"):
                out.append("'" + inner + "'")
            else:
                out.append('"' + fixed + '"')
            if j < n:
                j += 1
            i = j
            continue
        if ch == "!":
            prev = command[i - 1] if i else ""
            nxt = command[i + 1] if i + 1 < n else ""
            # `! cmd` is history negation, not an expansion
            if (not prev or prev in " \t\n;|&(") and (not nxt or nxt in " \t\n"):
                out.append("!")
            else:
                out.append("\\!")
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(command[i:i + 2])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def suggest_mode() -> str:
    return (os.environ.get("ERR_SUGGEST") or CFG.get("suggest", "history")).strip().lower()


def clear_suggest_file() -> None:
    if suggest_mode() == "off":
        return
    path = os.environ.get("_ERR_SUGGEST_FILE")
    if not path:
        return
    try:
        with open(path, "w"):
            pass
    except OSError:
        pass


def write_suggest_file(text: str) -> None:
    if suggest_mode() == "off":
        return
    path = os.environ.get("_ERR_SUGGEST_FILE")
    if not path:
        return
    command = last_fenced_line(text)
    if not command:
        return
    command = zsh_safe_command(command)
    data = command.encode("utf-8")[:SUGGEST_BYTE_LIMIT].decode("utf-8", "ignore")
    try:
        with open(path, "w") as f:
            f.write(data)
    except OSError:
        pass


# ── LLM helpers ───────────────────────────────────────────────────


def strip_thinking(text: str) -> str:
    """Safety fallback: remove any <think> blocks that slip through."""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def http_error_detail(body: str) -> tuple:
    """(code, message) from an OpenAI/FastAPI error body.

    mlx-vlm answers 503 with {"detail": {"code": "model_loading", …}} while
    FastAPI 4xx bodies put the message in "detail"; OpenAI-shaped servers use
    {"error": {…}}. One parser keeps the printed error a sentence.
    """
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return "", body
    detail = parsed.get("error", parsed.get("detail", parsed))
    if isinstance(detail, dict):
        return str(detail.get("code", "")), str(detail.get("message") or detail)
    return "", str(detail)


# How long a chat request keeps retrying while the model is still preloading.
MODEL_LOAD_RETRY_SECONDS = 600


def stream_chat(messages: list, base_url: str, model_id: str,
                emit: bool = True) -> tuple:
    """Stream one chat completion. Returns (text, tokens); text is None on failure.

    `emit=False` buffers the answer instead of writing it to stdout, so the
    look path can inspect it before deciding whether it is for the user.
    """
    payload = json.dumps(
        {
            "model": model_id,
            "max_tokens": _cfg_int("max_tokens", 2048),
            "temperature": _cfg_float("temperature", 0.7),
            "top_p": 0.8,
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": messages,
        }
    ).encode()

    req = urllib.request.Request(
        f"{base_url}/v1/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    collected = []
    usage_total = None
    started = False
    loading_until = None
    spinner = None
    # A request in flight is activity: it keeps the idle watchdog off the
    # server that is answering this very question.
    touch_heartbeat_if_armed(url_port(base_url))
    while True:
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                started = True
                if spinner is not None:
                    # The retry spinner owned the current line; hand it back.
                    spinner.stop("ready %s on %s" % (model_id, base_url))
                    spinner = None
                if emit:
                    print(answer_prefix(), end="", flush=True)
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data: "):
                        continue
                    data = line[6:]
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    usage = chunk.get("usage")
                    if isinstance(usage, dict):
                        usage_total = _safe_int(usage.get("total_tokens"), usage_total or 0)
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta", {}).get("content", "")
                    if delta:
                        collected.append(delta)
                        if emit:
                            print(delta, end="", flush=True)

            full = "".join(collected)
            cleaned = strip_thinking(full)
            if emit:
                if cleaned != full:
                    # reprint cleaned version
                    print("\r\033[K" + answer_prefix() + cleaned, end="")
                print()
            tokens = usage_total if usage_total is not None else len(cleaned) // 4
            return cleaned, tokens
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            code, err_msg = http_error_detail(body)
            # A model that is still preloading is not a failure: wait it out.
            if e.code == 503 and code == "model_loading":
                if loading_until is None:
                    loading_until = time.time() + MODEL_LOAD_RETRY_SECONDS
                    spinner = Spinner("starting %s on %s" % (model_id, base_url))
                    spinner.announce()
                if time.time() < loading_until:
                    spinner.tick()
                    time.sleep(0.5)
                    continue
                spinner.stop()
            nl = "\n" if started else ""
            print(f"{nl}err: server error ({e.code}): {err_msg}", file=sys.stderr)
            return None, None
        except urllib.error.URLError as e:
            nl = "\n" if started else ""
            print(f"{nl}err: connection failed: {e.reason}", file=sys.stderr)
            return None, None


# ── command explanation ───────────────────────────────────────────

# One prompt, one source: these are the defaults, err.conf only overrides them.
# The explain prompt must not ask for a code block — err feeds the first fenced
# line to the suggestion channel, and `err wtf` must not put a command in your
# history behind your back. The question prompt *is* that contract, on purpose.
# The general prompt (`erq`) asks for plain prose in the positive — small models
# follow "explain in prose" better than a list of prohibitions — and that path
# never writes the suggestion channel at all.
def effective_prompt(kind: str) -> tuple:
    """(origin, text) of the system prompt for `kind`.

    The prompts live only in err.conf (`err config` edits them; `err reset`
    restores the shipped ones). There is no built-in copy: a missing or empty
    key stops err rather than answering with a prompt nobody chose.
    """
    if kind == "explain":
        key = "explain_system_prompt"
    elif kind == "question":
        key = "question_system_prompt"
    elif kind == "general":
        key = "general_system_prompt"
    elif kind == "look":
        key = "look_prompt"
    else:
        raise ValueError("unknown prompt kind: %s" % kind)
    text = CFG.get(key, "").strip()
    if not text:
        print("err: %s is missing or empty in %s" % (key, conf_path()), file=sys.stderr)
        print("     run `err reset` to restore the shipped config, or `err config` to edit it",
              file=sys.stderr)
        sys.exit(1)
    return "conf", text


# ── captured output ─────────────────────────────────────────────────
# The launcher does not redirect command output: an optional PTY relay records
# it without changing fd 1's TTY status. err gets output from the capture file
# (_ERR_STDOUT_FILE). It is bounded:
# the model needs the shape of the output, not a log dump.
OUTPUT_LINES = max(1, _cfg_int("output_lines", 40))
OUTPUT_CHARS = 3000
STDIN_MAX_BYTES = 65536


def _flag(name: str) -> bool:
    """Truthy env flag; "0"/"false"/"no"/"off" are false (ERR_DEBUG rule)."""
    value = (os.environ.get(name) or "").strip().lower()
    return value not in ("", "0", "false", "no", "off")


ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-_])"
)


def tail_output(text: str, max_lines: int = OUTPUT_LINES,
                max_chars: int = OUTPUT_CHARS) -> str:
    """Last `max_lines` lines of `text`, capped at `max_chars`."""
    if not text:
        return ""
    text = ANSI_RE.sub("", text)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    out = "\n".join(lines[-max_lines:]).strip()
    if len(out) > max_chars:
        out = "…" + out[-max_chars:]
    return out


def read_capture_file(name: str) -> str:
    """The TAIL of a capture file.

    A capture file can hold everything a command printed, which for `find /` can be
    far more than a model should see. Read the last STDIN_MAX_BYTES so what
    survives the line bound below is the end of the output, not its start.
    """
    path = os.environ.get(name, "")
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - STDIN_MAX_BYTES))
            text = f.read(STDIN_MAX_BYTES).decode("utf-8", "replace")
        text = ANSI_RE.sub("", text)
        lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
        while lines and (not lines[-1].strip() or lines[-1].strip() in ("%", "#")):
            lines.pop()
        return "\n".join(lines)
    except OSError:
        return ""


def captured_output() -> str:
    """The last command's output, from the capture file."""
    return read_capture_file("_ERR_STDOUT_FILE")


# ── attached context (err -f / err -g) ─────────────────────────────
# Deterministic, bounded context the *user* asks err to attach with -f <file>
# or -g/--git. No model output is involved: the shell-side request decides
# what is read, and every source is capped so a question cannot turn into a
# log dump. This is the honest alternative to a tool loop.
CONTEXT_FILE_CHARS = 4000
CONTEXT_TOTAL_CHARS = 8000
CONTEXT_GIT_PART_CHARS = 2500
GIT_TIMEOUT_SECONDS = 5


def truncate_context(text: str, max_chars: int) -> str:
    """Bound one context block with a visible truncation marker."""
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "\n… (truncated)"


def read_context_file(path: str) -> str:
    """Contents of a user-named file, bounded and safe for a binary blob."""
    expanded = os.path.expanduser(path)
    with open(expanded, "rb") as f:
        data = f.read(CONTEXT_FILE_CHARS * 4 + 1)
    if b"\x00" in data[:4096]:
        return "(binary file omitted)"
    text = data.decode("utf-8", "replace")
    return truncate_context(text.strip(), CONTEXT_FILE_CHARS)


def _run_git_readonly(argv: list, cwd: str) -> str:
    """Run one read-only git command; returns combined output or ''."""
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"   # status must not refresh/write .git/index
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    try:
        proc = subprocess.run(
            argv, cwd=cwd, env=env, capture_output=True, text=True,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    out = (proc.stdout or "") + (proc.stderr or "")
    return out.strip()


def collect_git_context(cwd: str = "") -> str:
    """A small, deterministic snapshot of the repository for one question.

    status + diff --stat + diff + the last few commits, each bounded. Returns
    '' when the directory is not a git work tree (the caller turns that into a
    loud error: the user explicitly asked for git context).
    """
    cwd = cwd or os.getcwd()
    status = _run_git_readonly(
        ["git", "--no-pager", "status", "--short", "--branch"], cwd)
    if not status or "fatal:" in status.lower():
        return ""
    parts = [("git status", status, CONTEXT_GIT_PART_CHARS)]
    for label, argv in (
        ("git diff --stat", ["git", "--no-pager", "diff", "--stat"]),
        ("git diff", ["git", "--no-pager", "diff", "--no-color"]),
        ("recent commits", ["git", "--no-pager", "log", "-n", "5", "--oneline"]),
    ):
        out = _run_git_readonly(argv, cwd)
        if out:
            parts.append((label, out, CONTEXT_GIT_PART_CHARS))
    chunks = []
    for label, text, cap in parts:
        chunks.append("%s:\n%s" % (label, truncate_context(text, cap)))
    return truncate_context("\n\n".join(chunks), CONTEXT_TOTAL_CHARS)


def collect_attached_context(files: list, use_git: bool, cwd: str = "") -> str:
    """Build the attached context block, or raise ValueError on a bad source."""
    cwd = cwd or os.getcwd()
    chunks = []
    for path in files:
        try:
            body = read_context_file(path)
        except OSError as exc:
            raise ValueError("cannot read %s: %s" % (path, exc.strerror or exc))
        chunks.append("File: %s\n%s" % (path, body))
    if use_git:
        git = collect_git_context(cwd)
        if not git:
            raise ValueError("not a git repository (or git is not available)")
        chunks.append(git)
    return truncate_context("\n\n".join(chunks), CONTEXT_TOTAL_CHARS)


# ── bounded look (tools = look) ────────────────────────────────────
# One model-initiated read-only inspection, max depth 1. The allowlist is
# closed and parsed by err.py (never a shell string): ls, cat, git status,
# git diff [--stat|--name-only], git log. Paths are confined to $PWD and
# common secret files are refused. The model's output is data, not commands.
LOOK_MAX_CHARS = 4000
LOOK_MAX_LINES = 80
LOOK_MAX_BYTES = 65536
LOOK_TIMEOUT_SECONDS = 5
LOOK_DENY_NAMES = (".env", ".npmrc", ".netrc", ".git-credentials")
LOOK_DENY_DIRS = (".ssh", ".aws", ".gnupg")
LOOK_DENY_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def look_mode() -> str:
    """`err.conf` → tools: off (default) or look. Unknown values are loud."""
    raw = _cfg_str("tools", "off").lower()
    if raw in ("", "off", "none", "no", "0", "false"):
        return "off"
    if raw == "look":
        return "look"
    print("err: tools = '%s' in %s is not supported (use off or look)"
          % (raw, conf_path()), file=sys.stderr)
    sys.exit(2)


def parse_look_request(text: str):
    """The spec from a one-line `LOOK: <command>` reply, else None."""
    stripped = (text or "").strip()
    if not stripped:
        return None
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) != 1:
        return None
    match = re.match(r"^LOOK:\s*(.+)$", lines[0])
    if not match:
        return None
    return match.group(1).strip()


def _look_path(raw: str, cwd: str):
    """(realpath, None) when `raw` stays inside `cwd` and is not a secret."""
    if not raw or raw.startswith("-"):
        return None, "path missing or starts with '-'"
    expanded = os.path.expanduser(raw)
    candidate = expanded if os.path.isabs(expanded) else os.path.join(cwd, expanded)
    root = os.path.realpath(cwd)
    real = os.path.realpath(candidate)
    if real != root and not real.startswith(root + os.sep):
        return None, "path must stay inside the current directory"
    rel = os.path.relpath(real, root)
    parts = [] if rel == "." else rel.split(os.sep)
    base = parts[-1] if parts else ""
    if any(part in LOOK_DENY_DIRS for part in parts):
        return None, "path is in a denied directory"
    if base in LOOK_DENY_NAMES or base.startswith(".env.") \
            or base.endswith(LOOK_DENY_SUFFIXES) or base.startswith("id_rsa"):
        return None, "path looks like a secret file"
    return real, None


def bound_look_output(text: str) -> str:
    text = ANSI_RE.sub("", text or "")
    lines = text.splitlines()
    truncated = False
    if len(lines) > LOOK_MAX_LINES:
        lines = lines[:LOOK_MAX_LINES]
        truncated = True
    out = "\n".join(lines).strip()
    if len(out) > LOOK_MAX_CHARS:
        out = out[:LOOK_MAX_CHARS].rstrip()
        truncated = True
    if truncated:
        out += "\n… (truncated)"
    return out


def _run_look_argv(argv: list, cwd: str):
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    try:
        proc = subprocess.run(
            argv, cwd=cwd, env=env, capture_output=True, text=True,
            timeout=LOOK_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        return False, "command not found: %s" % argv[0]
    except subprocess.TimeoutExpired:
        return False, "command timed out"
    except OSError as exc:
        return False, "command failed: %s" % exc
    out = (proc.stdout or "") + (proc.stderr or "")
    out = bound_look_output(out)
    if not out:
        out = "(no output)" if proc.returncode == 0 else "(exit %d)" % proc.returncode
    return True, out


def run_look(spec: str, cwd: str = "") -> tuple:
    """Execute one allowlisted read-only lookup. Returns (ok, text/refusal)."""
    cwd = cwd or os.getcwd()
    if len(spec) > 400:
        return False, "command too long"
    try:
        tokens = shlex.split(spec, posix=True)
    except ValueError as exc:
        return False, "cannot parse command: %s" % exc
    if not tokens:
        return False, "empty command"
    if "\n" in spec or "\r" in spec:
        return False, "command must be one line"
    cmd = tokens[0]

    if cmd == "ls":
        if len(tokens) > 2:
            return False, "ls takes at most one path"
        raw = tokens[1] if len(tokens) == 2 else "."
        real, err = _look_path(raw, cwd)
        if err:
            return False, err
        return _run_look_argv(["ls", "-la", real], cwd)

    if cmd == "cat":
        if len(tokens) != 2:
            return False, "cat takes exactly one path"
        real, err = _look_path(tokens[1], cwd)
        if err:
            return False, err
        if not os.path.isfile(real):
            return False, "not a regular file"
        try:
            with open(real, "rb") as f:
                data = f.read(LOOK_MAX_BYTES)
        except OSError as exc:
            return False, "cannot read file: %s" % (exc.strerror or exc)
        if b"\x00" in data[:4096]:
            return True, "(binary file omitted)"
        text = data.decode("utf-8", "replace")
        if len(data) >= LOOK_MAX_BYTES:
            text += "\n… (truncated)"
        return True, bound_look_output(text)

    if cmd == "git":
        if len(tokens) < 2:
            return False, "git lookup needs status, diff or log"
        sub = tokens[1]
        if sub == "status" and len(tokens) == 2:
            argv = ["git", "--no-pager", "status", "--short", "--branch"]
        elif sub == "diff" and len(tokens) in (2, 3) \
                and (len(tokens) == 2 or tokens[2] in ("--stat", "--name-only")):
            argv = ["git", "--no-pager", "diff", "--no-color"] + tokens[2:]
        elif sub == "log" and len(tokens) == 2:
            argv = ["git", "--no-pager", "log", "-n", "10", "--oneline"]
        else:
            return False, "allowed git lookups: status, diff [--stat|--name-only], log"
        return _run_look_argv(argv, cwd)

    return False, "allowed commands: ls, cat, git status|diff|log"


def cmd_record() -> None:
    """Print the shell command/output currently available to err, without a model."""
    command = os.environ.get("_ERR_LAST_CMD", "")
    if not command:
        print("err: no command recorded yet.", file=sys.stderr)
        sys.exit(1)
    exit_code = _safe_int(os.environ.get("_ERR_LAST_EXIT", "-1"), -1)
    print("Command: " + command)
    if exit_code < 0:
        print("Exit code: unknown")
    else:
        print("Exit code: %d" % exit_code)
    output = tail_output(captured_output())
    if output:
        print("Output (last lines):")
        print(output)
    else:
        print("Output: (none captured)")


def build_explain_user(cmd: str, exit_code: int, stderr_content: str,
                       output_content: str = "") -> str:
    first = cmd.split()[0] if cmd.split() else cmd
    defn = shell_defn(cmd)
    output = tail_output(output_content)

    lines = [f"Command: {cmd}"]
    if defn:
        kind, _, expansion = defn.partition(": ")
        lines.append(f"Shell {kind} ({first}) expands to: {expansion}")

    if exit_code == 0:
        lines.append("Exit code: 0 (success)")
    elif exit_code < 0:
        lines.append("Exit code: unknown")
    else:
        lines.append(f"Exit code: {exit_code} (failure)")

    if output:
        lines.append("Output (last lines):")
        lines.append(output)

    if exit_code > 0:
        if stderr_content.strip():
            lines.append(f"Error output: {stderr_content.strip()[:300]}")
        else:
            lines.append("Error output: none")

    lines.append("")
    if exit_code == 0:
        instruction = CFG.get("prompt_success",
                              "Explain in one short sentence what running it did.")
        if output:
            instruction += (" Use the output above: say what it shows and whether"
                            " it looks normal.")
        lines.append(instruction)
    elif exit_code < 0:
        instruction = CFG.get("prompt_unknown", "")
        if output:
            instruction += (" Use the output above: say what it shows and"
                            " whether anything looks wrong.")
        lines.append(instruction)
    elif exit_code == 127:
        lines.append(CFG.get("prompt_not_found")
                     or CFG.get("prompt_fail")
                     or "In one or two short sentences, explain what went wrong.")
    else:
        lines.append(CFG.get("prompt_fail")
                     or "In one or two short sentences, explain what went wrong.")

    return "\n".join(lines)


def run_explain() -> None:
    effective_prompt("explain")  # fail before any model is started
    cmd = os.environ.get("_ERR_LAST_CMD", "")
    exit_code_str = os.environ.get("_ERR_LAST_EXIT", "0")

    if not cmd:
        print("err: no command recorded yet.", file=sys.stderr)
        sys.exit(1)

    exit_code = int(exit_code_str)

    if exit_code == 0:
        print(f"{cmd} (exit 0)")
    elif exit_code < 0:
        print(f"{cmd} (exit unknown)")
    else:
        print(f"{cmd} (exit {exit_code})")

    base_url, model_id = prepare_backend()

    stderr_content = ""
    stderr_file = os.environ.get("_ERR_STDERR_FILE", "")
    if exit_code > 0 and os.path.isfile(stderr_file) and os.path.getsize(stderr_file) > 0:
        with open(stderr_file) as f:
            stderr_content = f.read()

    sid = current_session_id()
    user_content = build_explain_user(cmd, exit_code, stderr_content,
                                      captured_output())
    system_prompt = effective_prompt("explain")[1]
    messages = conversation_messages(system_prompt, sid, user_content)

    clear_suggest_file()
    answer, tokens = stream_chat(messages, base_url, model_id)
    if answer is None:
        sys.exit(1)
    write_suggest_file(answer)
    record_turn(sid, user_content, answer, cmd, exit_code, tokens, title=cmd)


# ── freeform question ─────────────────────────────────────────────


def build_ask_user(question: str, cmd: str = "", exit_code: int = -1,
                   output_content: str = "", attached_context: str = "") -> str:
    """The question, carrying the command just run as context when there is one.

    Without it a follow-up like "what is going on?" answers from nothing: the
    launcher exports the last command for exactly this reason. Attached file
    or repository context (`err -f` / `err -g`) is appended separately.
    """
    if not cmd and not attached_context:
        return question
    lines = []
    if cmd:
        lines = ["Context — the command I just ran:", "Command: " + cmd]
        if exit_code == 0:
            lines.append("Exit code: 0 (success)")
        elif exit_code > 0:
            lines.append(f"Exit code: {exit_code} (failure)")
        else:
            lines.append("Exit code: unknown")
        output = tail_output(output_content)
        if output:
            lines.append("Output (last lines):")
            lines.append(output)
    if attached_context:
        if lines:
            lines.append("")
        lines.append("Attached context (requested for this question):")
        lines.append(attached_context)
    lines.append("")
    lines.append("Question: " + question)
    return "\n".join(lines)


def run_ask(question: str, general: bool = False, files: list = None,
            use_git: bool = False) -> None:
    """Answer a freeform question. `general` is `erq`'s mode.

    Same session, same backend, different system prompt — and one hard rule:
    the general path NEVER writes the suggestion channel. A general answer must
    not arm a command in the shell, so `erq` clears the file and leaves it
    empty even if the model prints a fenced block anyway.
    """
    kind = "general" if general else "question"
    effective_prompt(kind)  # fail before any model is started

    attached = ""
    if not general and (files or use_git):
        try:
            attached = collect_attached_context(files or [], use_git)
        except ValueError as exc:
            print("err: %s" % exc, file=sys.stderr)
            sys.exit(1)

    tools = "off" if general else look_mode()
    look_prompt = ""
    if tools == "look":
        look_prompt = _cfg_str("look_prompt")
        if not look_prompt:
            print("err: look_prompt is missing or empty in %s (required when tools = look)"
                  % conf_path(), file=sys.stderr)
            print("     run `err reset` to restore the shipped config, or `err config` to edit it",
                  file=sys.stderr)
            sys.exit(1)

    base_url, model_id = prepare_backend()

    # Only a command that literally just ran is context; after an err call the
    # launcher clears the flag, so back-to-back questions don't re-attach it.
    cmd = os.environ.get("_ERR_LAST_CMD", "")
    fresh = _flag("_ERR_LAST_FRESH")
    exit_code = -1
    if fresh:
        exit_code = _safe_int(os.environ.get("_ERR_LAST_EXIT", "-1"), -1)
    output_content = captured_output() if fresh else ""
    user_content = build_ask_user(question, cmd if fresh else "", exit_code,
                                  output_content, attached)

    sid = current_session_id()
    system_prompt = effective_prompt(kind)[1]
    if look_prompt:
        system_prompt = system_prompt + "\n\n" + look_prompt
    messages = conversation_messages(system_prompt, sid, user_content)

    clear_suggest_file()
    if tools == "look":
        # Buffer the first reply: if it is a LOOK request it must never be
        # printed as an answer. Depth is one — the follow-up is final.
        answer, tokens = stream_chat(messages, base_url, model_id, emit=False)
        if answer is None:
            sys.exit(1)
        spec = parse_look_request(answer)
        if spec:
            ok_look, result = run_look(spec)
            if ok_look:
                note = "Look result for `%s`:\n%s" % (spec, result)
            else:
                print("err: refused look: %s" % result, file=sys.stderr)
                note = "Look refused: %s" % result
            messages.append({"role": "assistant", "content": answer})
            messages.append({"role": "user", "content": note})
            answer, tokens = stream_chat(messages, base_url, model_id)
            if answer is None:
                sys.exit(1)
        else:
            print(answer_prefix() + answer)
    else:
        answer, tokens = stream_chat(messages, base_url, model_id)
        if answer is None:
            sys.exit(1)
    if not general:
        write_suggest_file(answer)
    suggested = "" if general else (last_fenced_line(answer) or "")
    record_turn(sid, user_content, answer, suggested, 0, tokens, title=question)


# ── session verbs ───────────────────────────────────────────────────


def emit_session_id(sid: str) -> None:
    path = os.environ.get("_ERR_SESSION_ID_FILE")
    if path:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(f"{sid}\n")
            return
        except OSError:
            pass
    # No _ERR_SESSION_ID_FILE (e.g. a direct `python3 err.py new` run): print the
    # id on stdout so the caller can export _ERR_SESSION_ID itself.
    print(sid)


def cmd_new(quiet: bool = False) -> None:
    sid = str(uuid.uuid4())
    sess = default_session(sid)
    save_session(sess)
    publish_session_state(sess)
    emit_session_id(sid)
    # The launcher sets _ERR_SESSION_ID_FILE; without it this is the internal
    # "mint an id and print it" mode, whose stdout must stay a bare id.
    if os.environ.get("_ERR_SESSION_ID_FILE") and not quiet:
        # A fresh session starts at the top of a fresh screen. Only a real
        # terminal is cleared: piped output (tests, scripts) stays parseable.
        if sys.stdout.isatty():
            sys.stdout.write("\033[H\033[2J\033[3J")
            sys.stdout.flush()
        print(answer_prefix() + "new session")


def cmd_clear() -> None:
    sid = current_session_id()
    sess = load_session(sid) or default_session(sid)
    sess["turns"] = []
    sess["title"] = ""
    sess["tokens"] = 0
    sess["context_tokens"] = 0
    sess["last_used"] = int(time.time())
    save_session(sess)
    publish_session_state(sess)


def human_age(seconds: int) -> str:
    seconds = max(0, seconds)
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def fit_columns(text: str, width: int) -> str:
    """Cut text to at most `width` terminal columns.

    The picker counts the lines it paints to move the cursor back on the next
    frame. A row wider than the window wraps onto a second physical line, the
    count stops matching, and on a narrow terminal the menu smears instead of
    clearing. Wide East-Asian characters take two columns, combining marks none.
    """
    if width <= 0:
        return ""
    out = []
    used = 0
    for ch in text:
        if unicodedata.combining(ch):
            width_ch = 0
        elif unicodedata.east_asian_width(ch) in ("W", "F"):
            width_ch = 2
        else:
            width_ch = 1
        if used + width_ch > width:
            break
        out.append(ch)
        used += width_ch
    return "".join(out)


def pick_row(rows: list) -> int:
    """Arrow-key picker with err's look; returns the index, or -1 to cancel.

    err's menus are drawn by the zsh engine, but sessions belong to err.py, so
    the same look is painted here: `arr //` on the cursor row, 7-column indent
    for the rest, a blank line, then the key hints. Anything without a terminal
    (a pipe, a script, EOF) returns -1 so the caller prints the list instead.
    """
    if not rows or not sys.stdin.isatty() or not sys.stderr.isatty():
        return -1
    try:
        import select
        import termios
        import tty
    except ImportError:
        return -1

    fd = sys.stdin.fileno()
    try:
        old = termios.tcgetattr(fd)
    except (termios.error, OSError):
        return -1
    try:
        size = os.get_terminal_size(fd)
        lines, columns = size.lines, size.columns
    except OSError:
        lines, columns = 24, 80
    if lines < 8:
        lines = 24
    # Never inflate a narrow window to 80: rows are truncated below, but at 80
    # columns each line would wrap and the repaint count would be wrong.
    if columns < 20:
        columns = 20

    footer = "←↓↑→ navigate • esc return • enter submit"
    vis = max(3, min(len(rows), lines - 4))
    cursor = 0
    scroll = 0
    drawn = 0
    nlines = 0
    err = sys.stderr

    def paint():
        nonlocal drawn, nlines
        # 7-column prefix, one spare column: each painted line is one row.
        room = max(1, columns - 8)
        out = []
        for index in range(scroll, min(scroll + vis, len(rows))):
            text = fit_columns(rows[index], room)
            if index == cursor:
                out.append("\x1b[1;36marr // " + text + "\x1b[0m")
            else:
                out.append("       " + text)
        out.append("")
        out.append("\x1b[2m" + footer[:max(0, columns - 1)] + "\x1b[0m")
        if drawn:
            err.write("\x1b[%dA\x1b[J" % nlines)
        err.write("\x1b[?25l")
        for line in out:
            err.write(line + "\x1b[K\n")
        nlines = len(out)
        drawn = 1
        err.flush()

    def clear():
        if drawn:
            err.write("\x1b[%dA\x1b[J" % nlines)
        err.write("\x1b[?25h")
        err.flush()

    def read_key():
        """One keypress; escape sequences come back whole: b'\\x1b[A' etc."""
        first = os.read(fd, 1)
        if first != b"\x1b":
            return first
        seq = b""
        while len(seq) < 5:
            ready, _, _ = select.select([fd], [], [], 0.05)
            if not ready:
                break
            seq += os.read(fd, 1)
            if seq[-1:] in b"~ABCDHF":
                break
        return b"\x1b" + seq

    try:
        tty.setcbreak(fd)
        paint()
        while True:
            key = read_key()
            if key in (b"\r", b"\n"):
                return cursor
            if key in (b"k", b"K"):
                cursor = max(0, cursor - 1)
            elif key in (b"j", b"J"):
                cursor = min(len(rows) - 1, cursor + 1)
            elif key.startswith(b"\x1b"):
                tail = key[1:]
                if not tail:
                    return -1
                if tail in (b"[A", b"OA"):
                    cursor = max(0, cursor - 1)
                elif tail in (b"[B", b"OB"):
                    cursor = min(len(rows) - 1, cursor + 1)
                elif tail in (b"[H", b"[1~", b"OH"):
                    cursor = 0
                elif tail in (b"[F", b"[4~", b"OF"):
                    cursor = len(rows) - 1
                elif tail == b"[5~":
                    cursor = max(0, cursor - (vis - 1))
                elif tail == b"[6~":
                    cursor = min(len(rows) - 1, cursor + (vis - 1))
            if cursor < scroll:
                scroll = cursor
            elif cursor >= scroll + vis:
                scroll = cursor - vis + 1
            paint()
    finally:
        clear()
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def session_question(turn: dict) -> str:
    """The human question in a stored turn, without the context block.

    Ask turns may be `Context … / Command … / Question: …`; explain turns have
    no question at all, so the command they explained is the readable stand-in.
    """
    q = (turn.get("q") or "").strip()
    marker = "\nQuestion: "
    if marker in q:
        return q.split(marker, 1)[1].strip()
    if q.startswith("Context — the command I just ran:"):
        for line in q.splitlines():
            if line.startswith("Command: "):
                return "explain " + line[len("Command: "):].strip()
    return q


def replay_session(sess: dict) -> None:
    """Put the resumed conversation back on screen.

    Only the turns the next request will actually carry (the configured
    history window) are shown; older turns stay in the session file but are
    not part of what the model remembers, so showing them would lie.
    """
    turns = sess.get("turns") or []
    if not turns:
        return
    limit = history_turn_limit()
    shown = turns[-limit:] if limit else list(turns)
    omitted = len(turns) - len(shown)
    title = single_line(sess.get("title") or "") or "(untitled)"
    print()
    print(answer_prefix() + "resumed: " + title)
    if omitted > 0:
        print("       (%d earlier turn(s) not in the context window)" % omitted)
    for turn in shown:
        question = session_question(turn)
        answer = (turn.get("a") or "").strip()
        if question:
            print(question_prefix() + question)
        if answer:
            print(answer_prefix() + answer)


def cmd_resume(args: list) -> None:
    sessions = load_all_sessions()
    sessions.sort(key=lambda s: _safe_int(s.get("last_used", 0)), reverse=True)

    if not args:
        if not sessions:
            print("No sessions.")
            return
        now = int(time.time())
        rows = []
        for index, sess in enumerate(sessions, 1):
            age = human_age(now - _safe_int(sess.get("last_used", 0)))
            title = single_line(sess.get("title") or "") or "(untitled)"
            # The row stays a command: `err resume 3` is what you would type.
            # tty and cwd are still stored, but they are noise in the menu;
            # only the age and the quoted title help you tell sessions apart.
            rows.append(f"err resume {index}  {age}  {quoted_title(title)}")
        picked = pick_row(rows)
        if picked < 0:
            # Off a terminal (a pipe, a script) the list itself is the answer.
            # On one, Esc is a plain cancel: the picker already erased its
            # frame, so printing the rows would leave the history hanging.
            if not (sys.stdin.isatty() and sys.stderr.isatty()):
                for row in rows:
                    print(row)
            return
        args = [str(picked + 1)]

    if len(args) != 1 or not args[0].isdigit():
        print("usage: err resume [n]", file=sys.stderr)
        sys.exit(2)

    choice = int(args[0])
    if choice < 1 or choice > len(sessions):
        print(f"err: no session {choice}.", file=sys.stderr)
        sys.exit(1)

    sess = sessions[choice - 1]
    sid = sess.get("id")
    if not sid:
        print("err: session has no id.", file=sys.stderr)
        sys.exit(1)
    sess["last_used"] = int(time.time())
    save_session(sess)
    publish_session_state(sess)
    # Rebuild the conversation on screen for a human; a pipe (script, test,
    # `err resume 1 | …`) keeps its old, silent behavior.
    if sys.stdout.isatty():
        replay_session(sess)
    emit_session_id(sid)


def cmd_delete() -> None:
    files = session_files()
    if not files:
        print("No sessions.")
        return
    print(f"Delete {len(files)} session(s)? [y/N] ", end="", file=sys.stderr, flush=True)
    answer = sys.stdin.readline().strip().lower()
    if answer not in ("y", "yes"):
        print("Cancelled.")
        return
    removed = 0
    for path in files:
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
    print(f"Deleted {removed} session(s).")


# ── main ────────────────────────────────────────────────────────────


def main() -> None:
    args = sys.argv[1:]

    # Internal: display the shell's current record without contacting a model.
    if args and args[0] == "--record":
        cmd_record()
        return

    # Internal: arm / run the idle watchdog. `--watchdog <pid> [--port N]
    # [--idle MIN]` arms a detached one; `--watchdog-run` is that detached
    # process itself. Called by err.py itself (fm) and by the engine's
    # `_err_headless_launch` (MLX), so a model err started never outlives its
    # usefulness. Bare positionals are still accepted (pid, then port).
    if args and args[0] in ("--watchdog", "--watchdog-run"):
        pid = None
        port = None
        idle = None
        rest = list(args[1:])
        while rest:
            item = rest.pop(0)
            if item == "--port":
                port = _safe_int(rest.pop(0) if rest else "", None)
            elif item == "--idle":
                try:
                    idle = float(rest.pop(0)) if rest else None
                except ValueError:
                    idle = None
            else:
                value = _safe_int(item, None)
                if value is None:
                    continue
                if pid is None:
                    pid = value
                elif port is None:
                    port = value
        if pid is None:
            return
        if args[0] == "--watchdog-run":
            watchdog_loop(pid, port, idle)
        else:
            # Validate before spawning: a detached loop writes its stderr to
            # /dev/null, so a misconfigured budget would vanish there.
            if idle is None and idle_budget_minutes() is None:
                sys.exit(2)
            spawn_idle_watchdog(pid, port, idle)
        return

    # Internal: the resolved idle budget, for `err doctor` (and anything else
    # that must not keep its own copy of the number). One line: `never` when
    # servers run continuously, else minutes.
    if args and args[0] == "--idle-budget":
        minutes = idle_budget_minutes()
        if minutes is None:
            sys.exit(2)
        print("never" if minutes <= 0 else ("%g" % minutes))
        return

    # Internal: the resolved MLX endpoint (`mlx_base_url`, else derived from
    # `mlx_port`), so `err doctor` cannot disagree with what err.py will call.
    if args and args[0] == "--mlx-base-url":
        print(mlx_base_url())
        return

    if args and args[0] == "--prompt":
        # Internal: `origin<TAB>text` of the system prompt in force, so
        # `err doctor` can show what is actually answering instead of guessing
        # from err.conf (which may override nothing at all).
        kind = args[1] if len(args) > 1 else "explain"
        if kind not in ("explain", "question", "general", "look"):
            print("usage: err.py --prompt explain|question|general|look", file=sys.stderr)
            sys.exit(2)
        origin, text = effective_prompt(kind)
        print("%s\t%s" % (origin, text))
        return

    if args and args[0] in ("-h", "--help"):
        # The launcher owns the help screen; err.py is internal.
        print("err: run `err -h` for the command list (err.py is explain/ask, not the CLI)")
        return

    prune_sessions()

    if not args:
        run_explain()
        return

    verb = args[0]
    if verb == "new":
        cmd_new()
        return
    if verb == "--reset-session":
        # Internal: the launcher calls this after `err stop` so the next
        # conversation starts clean. Silent on purpose.
        cmd_new(quiet=True)
        return
    if verb in ("clear", "-c"):
        cmd_clear()
        return
    if verb == "resume":
        cmd_resume(args[1:])
        return
    if verb == "delete":
        cmd_delete()
        return

    files = []
    use_git = False
    if verb == "--ask":
        rest = args[1:]
        i = 0
        while i < len(rest):
            item = rest[i]
            if item == "--":
                i += 1
                break
            if item in ("-f", "--file"):
                if i + 1 >= len(rest):
                    print("usage: err [-f <file>]... [-g] <question>", file=sys.stderr)
                    sys.exit(2)
                files.append(rest[i + 1])
                i += 2
                continue
            if item.startswith("--file="):
                value = item.split("=", 1)[1]
                if not value:
                    print("usage: err [-f <file>]... [-g] <question>", file=sys.stderr)
                    sys.exit(2)
                files.append(value)
                i += 1
                continue
            if item in ("-g", "--git"):
                use_git = True
                i += 1
                continue
            break
        question = " ".join(rest[i:])
    elif verb == "--general":
        question = " ".join(args[1:])
    else:
        question = " ".join(args)

    if not question:
        print("usage: err <question> | erq <question>", file=sys.stderr)
        sys.exit(2)

    run_ask(question, general=(verb == "--general"), files=files, use_git=use_git)


if __name__ == "__main__":
    main()
