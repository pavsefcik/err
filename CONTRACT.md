# err v0.604.0 — internal contract

Single source of truth for the seams between the three layers. Read before editing
`err-launcher.zsh`, `err.py`, or `err-models.zsh`.

```
.zshrc ──► err-launcher.zsh        interactive shim (hooks, dispatch, facts)
                │
                ├─ free text ─────────────► err.py          explain / ask / sessions
                ├─ session verbs ─────────► err.py          new · clear · resume · delete
                └─ model verbs + help ────► err-models.zsh  ported marv-mlx engine
                                                 │
                                                 └─ mlx_vlm.server on :11500
```

## Files

| File | Role | Public surface |
|---|---|---|
| `err-launcher.zsh` | sourced by `.zshrc` | `err`, hooks, menu entry point |
| `err.py` | explain / ask / sessions | `python3 err.py [args]` |
| `err-models.zsh` | ported marv-mlx engine, run as a subprocess | `zsh err-models.zsh <verb> [args]` |
| `lib/err-helpers.zsh` | engine helpers (sourced by `err-models.zsh` only) | `_err_*` |
| `$ERR_STATE_DIR/err.conf` | the one config (seeded from the repo `err.conf`; `err config` opens it) | key = value |
| `VERSION` | `0.604.0` | |

`ERR_STATE_DIR` defaults to `$HOME/.cache/err`. `~/.cache/marv` is the marv
harness's and is never written by err; a first-run migration copies err's own
files (`sessions/`, catalog) out of the old shared
`~/.cache/marv/mlx` and leaves apc/logs/venvs behind. Sessions live in
`$ERR_STATE_DIR/sessions/`.

## Dispatch

`err` is a zsh function; the first word decides the path. **A reserved verb
wins only when the rest of the line is something that verb takes** — the verb
alone, its documented flags, or (for `run`/`swap`/`download`/`remove`) a model
id. Anything else keeps the whole line as the question, so `err new command
didn't work` asks about `new command didn't work`; it does not start a session.

| Invocation | Goes to |
|---|---|
| `err` · `-h` `--help` `help` | `err-models.zsh helpmenu` (the interactive menu; rows printed off a TTY) |
| `err wtf` | `err.py` (explain last command) |
| `err <anything else>` | `err.py --ask "<text>"` |
| `err -f <file> <question>` · `err -g <question>` | `err.py --ask` (attached file/git context, built before any model starts) |
| `err new` · `resume [n]` | `err.py` (session verbs) |
| `err run` `swap` `stop` `list` `info` `download` `remove` `config` `cleanup` `update` `uninstall` `doctor` `version` (`ls`/`rm` aliases) | `err-models.zsh` (same verb, same args) |
| `ensure <model>` | `err-models.zsh`, **hidden** — called by err.py, never by a user |
| `err version` `-v` `--version` | launcher prints `VERSION` |

After a successful `err stop` the launcher also runs `err.py --reset-session`
(hidden): the conversation ends with the server, so the next start begins at
`0t 0` with a fresh session id.

`err wtf` only explains when it stands alone: `err wtf did that fail` is a
question. The same rule gates every verb: `new` only without an argument,
`resume` only with a numeric index, `list`/`info`/`update`/`reset`/`cleanup`
only with their flags/kinds, `config`/`doctor`/`uninstall` only alone, and
`stop` with `--all`, `apple-fm` or an `org/model` id. `_err_engine_accepts` in
the launcher is the single decision point; `err run this thing` is still a
`run`, because a model id cannot be told apart from prose.

**The menu.** The engine owns both the rows (`_err_help_rows`) and the pickers.
A pick returns `<verb>\t<rest>` on stdout; the launcher re-dispatches that
through the `err` function — never `eval` — so a menu row and the typed command
are the same code path. Off a terminal the engine prints the
rows instead, which is what scripts and the tests consume.

**Output reaches the model through the PTY proxy only.** A pipeline ending in
`| err …` is not recorded at all. With `capture = pty`, the first-line `.zshrc` bootstrap in
`lib/err-pty-startup.zsh` replaces the interactive shell with the stdlib proxy
in `lib/err-pty-proxy.py`; the proxy starts a child shell on a PTY, relays bytes
to the user's terminal, and captures bytes between tokenized OSC markers from
`preexec`/`precmd`. Captures are capped at 64 KiB per command and skipped for
alternate-screen TUIs. The question path attaches the last captured output for
exactly one turn. `err record` displays the current command, exit code and
captured output locally without consuming that fresh context. Legacy
`capture = on` is ignored.

## Prompts — one definition, in err.conf

Three system prompts (`explain_system_prompt`, `question_system_prompt`,
`general_system_prompt`) live only in `$ERR_STATE_DIR/err.conf`. `err config`
edits them; `err reset` restores the shipped text. `err.py` has no copy: a
missing or empty key makes err refuse to answer. `err doctor` shows the prompt
in force by asking `python3 err.py --prompt explain|question|general`, which
emits `origin<TAB>text` — the lookup lives in one place (`effective_prompt`),
so the engine never re-implements it.

```
explain_system_prompt  = …   `err wtf`      in err.conf (err config edits it)
question_system_prompt = …   `err <q>`      in err.conf (err config edits it)
general_system_prompt  = …   `erq <q>`      in err.conf (err config edits it)
look_prompt            = …   appended to the question prompt only when
                              `tools = look`; required then, also in err.conf
```

`erq` is a second entry point into the same ask path (`err.py --general`), not
a second engine: same session, same backend, same history — only the system
prompt differs. It is a *typed* command, like `err wtf`: it is shown in the
menu header and is never a picker row, so the menu protocol stays
`<verb>\t<rest>` re-dispatched through `err`.

The general path never writes `_ERR_SUGGEST_FILE`, so a general answer cannot
arm a command in the shell even if the model prints a fenced block; its prompt
asks for plain prose (written in the positive: small models follow "explain
in prose" better than prohibitions). `erq` also sends no last-command context and leaves
`_err_fresh` untouched, so it cannot consume the record `err wtf` explains.
`_err_is_ours` covers both names, or an `erq` call would become "the last
command".

The split is not cosmetic: the *question* prompt asks for one example command
in a fenced block because `last_fenced_line()` feeds `_ERR_SUGGEST_FILE`, and
that is what makes `suggest = history|ask` useful. The prompt asks the model
to end its answer with that block; a user-supplied prompt must keep the
contract or suggestions stop reaching history. The *explain* prompt must do
the opposite — it says "Do not include a code block" — or `err wtf` could put
a command into your history. Keep a prompt (or a prompt override) on the right
side of that line: the task differs, not the topic.

The prompt is advice, not a guarantee, so the fenced line goes through
`zsh_safe_command()` before it reaches `_ERR_SUGGEST_FILE`: a literal
double-quoted span containing `!` becomes single quoted, anything else gets
`!` escaped (`\!`), and `! cmd` history negation is left alone. No suggestion
may leave an interactive zsh at `dquote>` or evaluate as an event reference.

`err.conf` → `prompt_success` / `prompt_not_found` / `prompt_fail` /
`prompt_unknown` are **not** system prompts: `build_explain_user` appends one of
them to the user message depending on the exit code.

## Context and the bounded look

Two kinds of extra context exist for the question path, and both are explicit:

- **Attached context (`err -f <file>`, `err -g`).** Deterministic and gathered
  by err.py *before* any model/server starts. `-f`/`--file` may repeat and reads
  at most `CONTEXT_FILE_CHARS` (4000) per file (binary files are noted and
  skipped); `-g`/`--git` runs read-only `git status --short --branch`, `diff
  --stat`, `diff --no-color` and `log -n 5 --oneline`, each bounded, with
  `GIT_OPTIONAL_LOCKS=0` so status never writes the index. Total attached
  context is capped at `CONTEXT_TOTAL_CHARS` (8000). Errors (missing file, not
  a repo) exit 1 before the model is contacted. Flags are only parsed before
  the question; `--` ends them. `erq` does not take these flags.
- **Bounded look (`tools = look` in err.conf, off by default).** One optional
  model-initiated read-only request, max depth 1. The model must reply with
  exactly one line `LOOK: <command>` (buffered before printing; any other reply
  is printed normally). `run_look` parses it with `shlex.split`, never a shell,
  against a closed allowlist: `ls [path]`, `cat <path>`, `git status`,
  `git diff [--stat|--name-only]`, `git log`. Paths are resolved to their real
  path and confined to `$PWD`; `.env*`, `.npmrc`, `.netrc`,
  `.git-credentials`, `.ssh`/`.aws`/`.gnupg`, `*.pem`/`*.key`/`*.p12`, `id_rsa*`
  and binaries are refused. Output is capped (4000 chars / 80 lines, 64 KiB
  read, 5 s timeout). A refusal is printed to stderr and sent to the model as
  text; a second `LOOK:` in the follow-up is treated as prose and never run.
  `look_prompt` is appended to the system prompt for this path only, and a
  missing/empty `look_prompt` makes err refuse to answer. `erq` never enables it.

## Env passed to err.py

| Var | Meaning |
|---|---|
| `_ERR_LAST_CMD` | the command to explain |
| `_ERR_LAST_EXIT` | its exit code (`-1` = unknown) |
| `_ERR_STDERR_FILE` | file holding captured stderr (may not exist) |
| `_ERR_STDOUT_FILE` | last command output: PTY proxy capture file or empty when capture is off; cleared before each command |
| `_ERR_LAST_FRESH` | `1` while the last command has not been explained/asked about |
| `_ERR_SESSION_ID` | uuid, one per shell, minted by the launcher |
| `_ERR_SUGGEST_FILE` | err.py writes the recommended command here (or nothing) |
| `_ERR_TOKENS_FILE` | err.py writes the current context size here: the most recent request's `total_tokens`. It is not cumulative usage — every request re-sends the history, so summing those totals would count the same prompt again every turn. The session file keeps that sum separately in `tokens`. |
| `_ERR_TURNS_FILE` | err.py writes the current session's turn count here; `new`/`clear` publish `0`, `resume` publishes the resumed session's totals |
| `_ERR_SESSION_ID_FILE` | err.py writes the *new* id here after `new` / `resume N` (a child cannot mutate the shell), one line; the launcher reads it back |

Test/CI overrides: `ERR_CONF` (alternate err.conf, honoured by all three layers),
`ERR_HUB_DIR` (alternate HuggingFace hub), plus the following — never needed
interactively: `ERR_BACKEND`, `ERR_BASE_URL`,
`ERR_SUGGEST` override the matching `err.conf` values so `tests/test_err.py` can
point at a mock server with no `fm` and no network. `ERR_MLX_AUTOSTART`
(`on`/`off`) overrides `err.conf` → `mlx_autostart`.

## Starting the server is err.py's job now

With `backend = mlx`, err.py never says "start it with `err run`" while it can
start it itself. When `mlx_base_url` does not answer `/v1/models` it resolves the
model (`mlx_model_id`) and runs `zsh err-models.zsh ensure <model>`, whose stdout
is sent to **stderr** — stdout belongs to the answer. `ensure` is the swap rule:
nothing there → start; another model there → stop every err server, start this
one on `:11500`; the same model there → wait for it to finish loading (never
kill and relaunch a multi-minute load). `mlx_autostart = off` (or
`ERR_MLX_AUTOSTART=off`) restores the old instruction instead of loading weights.

The launcher reads `_ERR_SUGGEST_FILE` after the call: if it holds one
non-empty line under 400 bytes, it consumes it per `err.conf` → `suggest`:
`history` (default) → `print -s` (↑ recalls; skipped if already the newest
history entry), `ask` → `print -z` (prompt buffer), `off` → discarded. `_ERR_TOKENS_FILE`
feeds `RPROMPT`.

## Idle shutdown — nothing err starts runs forever (unless you say so)

Every server err starts is detached, so it also has to be able to die on its
own. Each start path arms one idle watchdog: `err.py:ensure_running` (fm) and
the engine's `_err_headless_launch` via `_err_arm_watchdog` (the MLX server on
`:11500`), both through `python3 err.py --watchdog <pid> [--port N]
[--idle MIN]`. `--watchdog-run` is the detached loop. A server is **idle** when
all of these are true:

1. nobody stamped its heartbeat — `$ERR_STATE_DIR/fm_heartbeat` for fm,
   `$ERR_STATE_DIR/mlx_heartbeat-<port>` for MLX (per port on purpose: a client
   on `:11501` must not keep `:11500` awake). The engine creates the file at
   launch and `err.py` restamps it on every request it makes;
2. it has not appeared as a new connection within `idle_socket_grace_seconds`
   (default 60). A connection is evidence of a request; a socket that has been
   open since yesterday is not, and counting it would let one pooled keep-alive
   client pin a model forever;
3. it burned less than 0.25 s of CPU since the previous 20 s poll — the safety
   net for clients err knows nothing about (curl, pi, an OpenAI SDK), because
   a server generating tokens always burns CPU.

The budget has **one source**: err.conf. `idle_budget_minutes()` in err.py is
the only resolver, `err.py --idle-budget` publishes its answer (`never` or the
number) for `err doctor` and the engine, and the engine keeps no copy of the
number. A `_err_conf_get` + `${idle:-10}` pair in the engine used to be a
second source, so doctor promised 10 minutes while the live conf said 30.

```
continuous_run       = off      (on = never stop; wins over the minutes)
idle_timeout_minutes = 10       (0 / off / never → also never)
```

`err run|swap --idle <minutes|Nm|Nh>` overrides the minutes for one launch;
`--keep` (`--idle 0`) arms no reaper at all and creates no heartbeat, so err
will not own — or later adopt and reap — that server. A per-launch flag is
captured when the watchdog is armed; editing err.conf does not change a server
that is already up. A missing or unparseable budget is **not** defaulted:
`--idle-budget` exits 2, the arm path refuses to spawn, and a running loop
never reaps on a guess.

Under macOS memory pressure (`kern.memorystatus_vm_pressure_level` >= 2) the
limit drops to `idle_timeout_pressure_minutes` (default 1): the weights are the
first thing worth giving back. The watchdog SIGTERMs the **listener** pid, logs
one line to `$ERR_STATE_DIR/logs/watchdog.log` (`stopped <model> :<port> after
10m idle`), deletes the heartbeat and exits as soon as the pid is gone. It also
exits without killing if the pid's start time changed (pid reused).

A server err did not start is never adopted: `_err_adopt_watchdog` (called from
`ensure` and `err doctor`) only arms one for a port with an
`mlx_heartbeat-<port>` file, i.e. a server err started whose watchdog is
missing. `ERR_WATCHDOG_POLL`, `ERR_SOCKET_GRACE`, `ERR_IDLE_PRESSURE_MIN` and
`ERR_MEMORY_PRESSURE` lower/force the knobs for the tests; they are not
user-facing settings. `err info` deliberately does not stamp a heartbeat (it is
polled by clients), so a read-only query can never keep a model alive.

## The on-device model is a selectable row

`apple-fm` is a sentinel id, not an HF repo: it is served by `fm serve` on
`err.conf` → `port` (default 8080) instead of `:11500`, and needs no download.
It is offered by `_err_pick_installed`, `_err_pick_catalog` and
`_err_pick_default_first`, and handled explicitly by `run`, `swap`, `stop` and
`info`. `err list` stays HF-only (machine-readable) and `err info --json` keeps
reporting `:11500` for OpenAI clients. That split is a contract: `apple-fm` is
never an entry in `err list` / `err list --json` (the pi extension and other
clients read it as installed weights), and an empty hub prints no ids on stdout,
only a hint on stderr. It is still a row in `err run` / `err swap`, which is how
a Mac with no downloaded model gets its first one running.

The default is `last-model`: the model you last ran or swapped to. With no
`last-model`, `_err_default_model` derives it from `err.conf`: `backend = fm|pcc`
means the Apple model. There is no `default-model` file any more.

`err run`/`err swap <model>` record the model in `last-model` **and** point the
`backend` line at it (`_err_point_backend_at`), so the shell and the explain
layer cannot drift. err.py also resolves the backend from `last-model` on every
question, which heals a stale line left by an older err: an `apple-fm` selection
answers through fm even when the file still says `mlx`, and an MLX selection
uses `:11500` even when the file says `fm`. `backend = pcc` survives an
`apple-fm` selection because `last-model` cannot express that flavor.

`err swap` is a move across both backends. `_err_current_model` sees either the
MLX server on `:11500` or `apple-fm` on its port (with both up, `last-model`
decides which one err would answer from), and the picker excludes that model.
The target is started first; the other backend is stopped only after it
succeeds, so a failed download/load never takes down the model that works.

## err.conf keys

Existing keys stay. Added:

```
port           = 8080               (the fm server; one parser, `_err_conf_get`)
mlx_port       = 11500              (the MLX endpoint err binds — a contract:
                                    err.py's `backend = mlx`, the pi extension
                                    and every OpenAI client read it)
mlx_base_url   = (optional) full URL; defaults to http://127.0.0.1:<mlx_port>,
                                    so the shipped conf does not restate the
                                    port. Set it only for a remote server.
server_load_timeout_minutes = 20    (bounds the launch wait AND `ensure`'s wait
                                    for an already-loading model)
backend        = fm | mlx | pcc     (managed by `err run`/`err swap`)
idle_timeout_minutes = 10           (0/off = never; --idle/--keep override)
continuous_run = off                (on = never stop a server err started)
idle_timeout_pressure_minutes = 1   (idle limit under macOS memory pressure)
idle_socket_grace_seconds = 60      (how long a new connection counts as use)
mlx_autostart  = on                 (start the saved model when the endpoint is
                                    down; off = print "err run <model>")
explain_system_prompt = …           (required; err refuses to answer without it)
question_system_prompt = …          (required; err refuses to answer without it)
history_turns  = 6                  (verbatim turns kept in the window)
suggest        = ask | history | off (what to do with the recommended command)
tools          = off | look         (bounded read-only look, depth 1; default off)
look_prompt    = …                  (required when tools = look; appended to the
                                     question prompt)
```

Hidden resolver flags (internal, consumed by the engine and `err doctor` — never
by users): `--idle-budget` prints the resolved idle budget (`never` or minutes),
`--mlx-base-url` prints the resolved endpoint, `--prompt kind` prints the system
prompt in force. They exist so a second layer never re-parses a key and invents
its own default; `--idle-budget` also validates (exit 2) instead of guessing.

## Session file

A saved session is `$ERR_STATE_DIR/sessions/<uuid>.json`, mode `600`. It is
written as soon as it has **one answer** (`turns`), so a session is resumable
from its first answer. A conversation with no answer at all is never written.
`$ERR_STATE_DIR/drafts/<uuid>.json` (same shape, mode `600`) is legacy: older
err versions kept a one-answer conversation there, and it is still read for
history and promoted on its next save. Nothing writes there now; the prune pass
ages old drafts out. Empty session files from older versions are hidden from
`err resume` and deleted by the prune pass.

```json
{"id":"…","created_at":0,"last_used":0,"pid":0,"tty":"…","cwd":"…",
 "title":"…","turns":[{"q":"…","a":"…","cmd":"…","exit":0,"tokens":0}],
 "tokens":0,"context_tokens":0}
```

* `tokens` — cumulative usage: every request's `total_tokens` added up.
  `context_tokens` — the most recent request's total, i.e. the conversation
  size the next turn carries. `RPROMPT` shows `context_tokens`; session files
  written before this field existed derive it from `turns[-1].tokens`.
* `title` — first line of the session, redacted, truncated to 60 chars, shown by
  `err resume`. For an explain turn it is `explain: <command>`; for an ask turn
  it is the question. (`turns[].q` follows the same split: the question for ask
  turns, the whole `Command: … / Exit code: … / <prompt>` block for explain
  turns.) The title is redacted like every other persisted field.
* `turns` — written **only** after a redaction pass (`[A-Z_]*(KEY|TOKEN|SECRET|PASSWORD)[A-Z_]*=`,
  `ghp_…`, `sk-…`, `Bearer …` → `«redacted»`).
* `err resume` lists sessions as `err resume <n>  <age>  '<title>'` (the row is
  the command you would type). `tty` and `cwd` stay in the file but are not
  shown: the quoted title is what tells two sessions apart. On a terminal, Esc
  cancels silently after erasing the menu; off a terminal the rows are printed
  for scripts.
* `err resume` rebuilds the conversation on screen after a successful pick: it
  prints the title and the last `history_turns` turns (the same window the next
  request carries). The human's turns carry `err // ` in cyan and the model's
  answers `arr // ` in amber, so the two voices never blur together. Only a TTY
  gets the replay; piped output stays silent (and uncoloured).
* Pruned: > 7 days old or > 50 sessions, oldest first (legacy drafts follow the
  same bounds, so a dead shell cannot leak one).

Exit codes: `0` ok, `1` runtime failure, `2` usage error. Data on stdout,
diagnostics on stderr — the engine and err.py must stay pipe-friendly.
