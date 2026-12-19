#!/usr/bin/env python3
"""Plain-python acceptance tests for err.py (no pytest, no fm, no network).

Run from the repository root:  python3 tests/test_err.py
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.dirname(os.path.abspath(__file__))
ERR_PY = os.path.join(REPO, "err.py")

sys.path.insert(0, REPO)
sys.path.insert(0, TESTS)

import err as errmod  # noqa: E402
import mock_fm_server  # noqa: E402


def _shipped_conf():
    out = {}
    with open(os.path.join(REPO, "err.conf")) as f:
        for line in f:
            if "=" in line and not line.lstrip().startswith("#"):
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip()
    return out


SHIPPED = _shipped_conf()
EXPLAIN_PROMPT = SHIPPED["explain_system_prompt"]
QUESTION_PROMPT = SHIPPED["question_system_prompt"]
GENERAL_PROMPT = SHIPPED["general_system_prompt"]


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def read(path):
    with open(path) as f:
        return f.read()


def main():
    state, server, base_url = mock_fm_server.start()
    tmp = tempfile.mkdtemp(prefix="err-test-")
    sid = str(uuid.uuid4())
    tokens_file = os.path.join(tmp, "tokens")
    tokens_file_2 = os.path.join(tmp, "tokens2")
    turns_file = os.path.join(tmp, "turns")
    suggest_file = os.path.join(tmp, "suggest")
    session_id_file = os.path.join(tmp, "session_id")
    stderr_file = os.path.join(tmp, "stderr")
    stdout_file = os.path.join(tmp, "stdout")

    base_env = {
        "ERR_STATE_DIR": tmp,
        "ERR_BACKEND": "mlx",
        "ERR_BASE_URL": base_url,
        # The mock stands in for the :11500 server; mlx-vlm would otherwise be
        # asked to load err.conf's fm model_id ("system").
        "ERR_MLX_MODEL": "mock/model",
        "_ERR_SESSION_ID": sid,
        "_ERR_TOKENS_FILE": tokens_file,
        "_ERR_TURNS_FILE": turns_file,
        "_ERR_SUGGEST_FILE": suggest_file,
        "_ERR_SESSION_ID_FILE": session_id_file,
        "_ERR_STDERR_FILE": stderr_file,
    }

    def run(args, extra=None, stdin=None):
        env = os.environ.copy()
        env.pop("ERR_SUGGEST", None)
        env.update(base_env)
        if extra:
            env.update(extra)
        return subprocess.run(
            [sys.executable, ERR_PY] + args,
            cwd=REPO,
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def session_file(session_id):
        return os.path.join(tmp, "sessions", f"{session_id}.json")

    def draft_file(session_id):
        return os.path.join(tmp, "drafts", f"{session_id}.json")

    passed = []

    def ok(name):
        passed.append(name)
        print(f"PASS {name}")

    try:
        # ── unit: redaction + fenced extraction ──────────────────────
        redacted = errmod.redact("export GITHUB_TOKEN=ghp_abc123XYZ")
        check("ghp_abc123XYZ" not in redacted, "raw github token survived redaction")
        check("«redacted»" in redacted, "redaction marker missing")
        check(errmod.tail_output("a\nb\nc", 2) == "b\nc", "tail_output line bound")
        check(errmod.tail_output("\x1b[31mred\x1b[0m") == "red",
              "ANSI terminal controls are removed from captured text")
        check(errmod.tail_output("q", 10, 1).endswith("q"), "tail_output char bound")
        check(errmod.build_ask_user("q") == "q", "a question with no command must stay bare")
        check(errmod.parse_look_request("LOOK: git status") == "git status",
              "a one-line LOOK request must parse")
        check(errmod.parse_look_request("answer\nLOOK: git status") is None,
              "LOOK mixed into prose must not execute")
        check(errmod.parse_look_request("LOOK: git status\nmore") is None,
              "LOOK with extra lines must not execute")
        check(errmod.run_look("git status")[0], "git status should be allowed")
        check(not errmod.run_look("rm -rf /")[0], "rm must be refused")
        check(not errmod.run_look("cat /etc/passwd")[0],
              "a path outside cwd must be refused")
        check(not errmod.run_look("cat .env")[0], ".env must be refused")
        check(not errmod.run_look("git push")[0], "git push must be refused")
        check(not errmod.run_look("cat VERSION; rm x")[0],
              "shell syntax must not pass the allowlist")
        check(
            errmod.first_fenced_line("Try:\n```bash\nls -la\n```\n") == "ls -la",
            "first fenced line extraction",
        )
        check(
            errmod.last_fenced_line(
                "Example:\n```bash\nls\n```\nEnd with the fix:\n```bash\nls -la\n```\n"
            ) == "ls -la",
            "the suggestion is the last fenced block",
        )
        check(errmod.single_line("first\nsecond\r\nthird") == "first second third",
              "line breaks collapse to one space")
        check(errmod.quoted_title("hi") == "'hi'",
              "a plain resume title must still be quoted")
        check(errmod.quoted_title("it's") == "'it'\\''s'",
              "an apostrophe in a resume title is not shell-quoted")
        check(errmod.session_question({
            "q": "Context — the command I just ran:\nCommand: ls\nExit code: 0\n"
                 "\nQuestion: what is this?"
        }) == "what is this?", "ask turn keeps only the question")
        check(errmod.session_question({
            "q": "Context — the command I just ran:\nCommand: ls -la\nExit code: 0"
        }) == "explain ls -la", "explain turn rebuilds as explain <command>")
        resume_buf = io.StringIO()
        with contextlib.redirect_stdout(resume_buf):
            errmod.replay_session({
                "title": "a session",
                "turns": [
                    {"q": "first question?", "a": "first answer"},
                    {"q": "Context — the command I just ran:\nCommand: ls\n"
                          "\nQuestion: second question?", "a": "second answer"},
                ],
            })
        replay = resume_buf.getvalue()
        check("resumed: a session" in replay, "resume replay names the session")
        check("err // first question?" in replay and "first answer" in replay,
              "resume replay restores the first turn")
        check("err // second question?" in replay and "Context —" not in replay,
              "resume replay strips the context block from ask turns")
        # The human and the model must not share a voice: `err //` for the
        # question, `arr //` for the answer, in different colours on a terminal.
        check("arr // first answer" in replay,
              "resume replay lost the model's arr // voice")
        class _Tty(io.StringIO):
            def isatty(self):
                return True
        no_color = os.environ.pop("NO_COLOR", None)
        try:
            tty = _Tty()
            with contextlib.redirect_stdout(tty):
                asked = errmod.question_prefix()
                answered = errmod.answer_prefix()
        finally:
            if no_color is not None:
                os.environ["NO_COLOR"] = no_color
        check(asked.startswith("\033[1;36merr //") and
              answered.startswith("\033[1;38;5;214marr //"),
              "err // and arr // do not have distinct colours: "
              f"{asked!r} vs {answered!r}")
        # A suggestion is pasted into an interactive zsh: `!` outside single
        # quotes must never reach the history file raw.
        check(errmod.zsh_safe_command('echo "Greetings from macOS zsh!"')
              == "echo 'Greetings from macOS zsh!'",
              "a literal double-quoted ! should become single quoted")
        check(errmod.zsh_safe_command('echo "a!b $HOME"') == 'echo "a\\!b $HOME"',
              "an expandable double-quoted span keeps its quotes and escapes !")
        check(errmod.zsh_safe_command("echo 'hi!there'") == "echo 'hi!there'",
              "single quotes need no change")
        check(errmod.zsh_safe_command("echo hi!there") == "echo hi\\!there",
              "an unquoted ! is escaped")
        check(errmod.zsh_safe_command("! false") == "! false",
              "history negation is not an expansion")
        ok("redact + fenced extraction + zsh-safe suggestions")

        # ── unit: readiness + error bodies ────────────────────────────
        code, msg = errmod.http_error_detail(
            '{"detail":{"code":"model_loading","message":"Startup preloading is in progress"}}'
        )
        check(code == "model_loading", "model_loading code not parsed")
        check(msg == "Startup preloading is in progress", "error message not unwrapped")
        check(errmod.http_error_detail("plain text") == ("", "plain text"),
              "non-JSON error body not passed through")
        # No /health on the mock: readiness must fall back to /v1/models.
        check(errmod.mlx_ready(base_url) is True,
              "mlx_ready must accept a server without /health")
        state.model_ready = False
        check(errmod.mlx_ready(base_url) is False,
              "mlx_ready ignored /health's model_ready=false")
        state.model_ready = True
        check(errmod.mlx_ready(base_url) is True,
              "mlx_ready ignored /health's model_ready=true")
        state.model_ready = False
        state.preload_failures = {
            "text_generation": {
                "model": "mock/model",
                "error": "Model type inkling2_loop not supported",
            }
        }
        ready, failure = errmod.mlx_state(base_url)
        check(ready is False and "inkling2_loop" in failure,
              "mlx_state did not surface /health's preload_failures")
        failed_out = io.StringIO()
        with contextlib.redirect_stderr(failed_out):
            got_ready = errmod.wait_mlx_ready(base_url, "mock/model", timeout=1)
        check(got_ready is False, "wait_mlx_ready ignored the preload failure")
        check("failed to load" in failed_out.getvalue(),
              "preload failure was not reported: " + failed_out.getvalue())
        check("err update --deps" in failed_out.getvalue(),
              "preload failure did not name the mlx-vlm remedy")
        state.preload_failures = None
        state.model_ready = None
        ok("readiness + error body parsing")

        # A server that answers /v1/models while still preloading rejects the
        # first chat with 503 model_loading. That is a wait, not a failure.
        state.reply = "A glob matches filenames."
        state.loading_attempts = 1
        proc = run(["--ask", "what is a glob"],
                   {"_ERR_SESSION_ID": str(uuid.uuid4())})
        check(proc.returncode == 0, f"503 model_loading not retried: {proc.stderr}")
        check("A glob matches filenames." in proc.stdout,
              "answer missing after the loading retry")
        check("starting mock/model on " in proc.stderr,
              "the loading wait was not announced")
        check("ready mock/model on " in proc.stderr,
              "the loading wait did not settle on a ready line")
        check(proc.stdout.startswith("arr // "),
              "the answer is not introduced by the arr // prefix")
        check("\033" not in proc.stdout,
              "the answer prefix leaked colour into a pipe")
        ok("503 model_loading is waited out")

        # ── explain mode: messages, session turn, usage tokens ───────
        state.reply = "It lists files."
        state.usage_total = 42
        proc = run([], {"_ERR_LAST_CMD": "ls -la", "_ERR_LAST_EXIT": "0"})
        check(proc.returncode == 0, f"explain failed: {proc.stderr}")
        request = state.requests[-1]
        check(
            request.get("stream_options", {}).get("include_usage") is True,
            "stream_options.include_usage missing",
        )
        messages = request["messages"]
        check(messages[0]["role"] == "system", "system prompt not first")
        # The prompt in force comes from one definition (err.py); err.conf may
        # override it but must not duplicate it, or the copies drift apart.
        check(
            messages[0]["content"] == EXPLAIN_PROMPT,
            "explain did not send the built-in system prompt",
        )
        check(
            "code block" in EXPLAIN_PROMPT.lower(),
            "the explain prompt must refuse a code block: its first fenced "
            "line would be fed to the suggestion channel",
        )
        check(
            "output err captured" in EXPLAIN_PROMPT,
            "the explain prompt must name captured output",
        )
        check(
            "output err captured" in QUESTION_PROMPT,
            "the question prompt must name captured output",
        )
        check(
            "Command: ls -la" in messages[-1]["content"],
            "explain user content missing command",
        )
        check(
            "Exit code: 0 (success)" in messages[-1]["content"],
            "explain user content missing exit code",
        )
        check(
            int(read(tokens_file).strip()) == 42,
            "usage total not written to _ERR_TOKENS_FILE",
        )
        # One answer is already a saved session (see SESSION_MIN_TURNS).
        sess = json.loads(read(session_file(sid)))
        check(len(sess["turns"]) == 1, "explain turn not persisted")
        check(not os.path.isfile(draft_file(sid)),
              "a one-answer session was written as a draft")
        ok("explain mode messages + usage tokens")

        # ── ask mode + history window + fenced suggestion ────────────
        state.reply = "Use ls.\n```bash\nls -la\n```\n"
        state.usage_total = 10
        proc = run(["--ask", "how do I list files"])
        check(proc.returncode == 0, f"ask failed: {proc.stderr}")
        request = state.requests[-1]
        check(
            request["messages"][0]["content"] == QUESTION_PROMPT,
            "ask did not send the built-in question prompt",
        )
        check(
            request["messages"][-1]["content"] == "how do I list files",
            "ask question not the final user message",
        )
        roles = [m["role"] for m in request["messages"]]
        check(
            roles == ["system", "user", "assistant", "user"],
            f"history window wrong roles: {roles}",
        )
        check(
            "Command: ls -la" in request["messages"][1]["content"],
            "prior turn not replayed as history",
        )
        check(read(suggest_file) == "ls -la", "suggested command not written")
        # The prompt counter is the latest request's size, not the sum of every
        # request: each request re-sends the history, so adding those totals
        # would count the same prompt again on every turn.
        sess_now = json.loads(read(session_file(sid)))
        check(int(read(tokens_file).strip()) == 10,
              "token file should hold the latest context, not the cumulative sum")
        check(sess_now["tokens"] == 52,
              f"session should keep cumulative usage, got {sess_now['tokens']}")
        check(sess_now["context_tokens"] == 10,
              "session should record the latest context size")
        ok("ask mode + history + suggestion")

        # ── a suggestion that would leave zsh at dquote> is repaired ──
        state.reply = 'Say hi.\n```bash\necho "Greetings from macOS zsh!"\n```\n'
        proc = run(["--ask", "say hi"])
        check(proc.returncode == 0, f"ask failed: {proc.stderr}")
        check(read(suggest_file) == "echo 'Greetings from macOS zsh!'",
              "history would receive a command that asks for more input: %r"
              % read(suggest_file))
        ok("suggestions are made zsh-safe")

        # ── erq / --general: its own prompt and NO suggestion ──────────
        # The general channel exists so a general answer cannot arm a command:
        # even when the model ignores the prompt and prints a fenced block, the
        # suggestion file must come out empty (and a stale one must be cleared).
        gsid = str(uuid.uuid4())
        with open(suggest_file, "w") as f:
            f.write("rm -rf /\n")
        state.reply = ("A monad is a way to chain computations.\n"
                       "```sh\nbrew install monad\n```\n")
        proc = run(["--general", "what is a monad"], {"_ERR_SESSION_ID": gsid})
        check(proc.returncode == 0, f"general ask failed: {proc.stderr}")
        request = state.requests[-1]
        check(
            request["messages"][0]["content"] == GENERAL_PROMPT,
            "--general did not send general_system_prompt",
        )
        # Written in the positive (small models follow "explain in prose"
        # better than prohibitions), so the stable property is that it asks
        # for prose and NOT for the fenced example the question prompt wants.
        check(
            "prose" in GENERAL_PROMPT.lower()
            and "fenced code block" not in GENERAL_PROMPT.lower(),
            "the general prompt should ask for prose, not for a fenced block",
        )
        check(
            request["messages"][0]["content"] != QUESTION_PROMPT,
            "--general reused the question prompt",
        )
        check(read(suggest_file) == "",
              "the general channel wrote a suggestion: %r" % read(suggest_file))
        check("monad" in proc.stdout, "the general answer was not printed")
        ok("erq: general prompt, never a suggestion")

        # ── attached context: -f <file> and -g / --git ───────────────
        ctx_file = os.path.join(tmp, "attached.txt")
        with open(ctx_file, "w") as f:
            f.write("ATTACHED_MARKER_42\nsecond line\n")
        state.reply = "The file contains a marker."
        proc = run(["--ask", "-f", ctx_file, "what is in the file"])
        check(proc.returncode == 0, f"ask -f failed: {proc.stderr}")
        user = state.requests[-1]["messages"][-1]["content"]
        check("Attached context" in user, "-f did not label attached context")
        check("ATTACHED_MARKER_42" in user, "-f file content missing")
        check("Question: what is in the file" in user, "-f question missing")
        request_count = len(state.requests)
        proc = run(["--ask", "-f", os.path.join(tmp, "nope.txt"), "what is this"])
        check(proc.returncode == 1, "a missing -f file should exit 1")
        check(len(state.requests) == request_count, "missing -f contacted the model")
        state.reply = "The repository has changes."
        proc = run(["--ask", "-g", "what changed"])
        check(proc.returncode == 0, f"ask -g failed: {proc.stderr}")
        user = state.requests[-1]["messages"][-1]["content"]
        check("Attached context" in user, "-g did not label attached context")
        check("git status" in user, "-g missing git status")
        ok("attached file and git context")

        # ── tools = look: one bounded, allowlisted lookup ────────────
        look_conf = os.path.join(tmp, "look.conf")
        with open(look_conf, "w") as f:
            f.write(read(os.path.join(REPO, "err.conf")).replace(
                "tools = off", "tools = look"))
        state.replies = ["LOOK: cat VERSION", "It is the version file."]
        before = len(state.requests)
        proc = run(["--ask", "how do I change the version"], {"ERR_CONF": look_conf})
        check(proc.returncode == 0, f"look ask failed: {proc.stderr}")
        check(len(state.requests) == before + 2, "look path should make two requests")
        first = state.requests[-2]
        check("LOOK:" in first["messages"][0]["content"],
              "tools = look did not append look_prompt")
        second = state.requests[-1]
        last_user = second["messages"][-1]["content"]
        check("Look result for `cat VERSION`" in last_user,
              "look result note missing")
        check("0." in last_user, "looked-up file content missing")
        check("It is the version file." in proc.stdout, "final answer not printed")
        check("LOOK: cat VERSION" not in proc.stdout,
              "the raw LOOK request must not be printed as an answer")
        # A refused lookup is reported and never executed; the model is told.
        state.replies = ["LOOK: cat /etc/passwd", "I cannot read that."]
        before = len(state.requests)
        proc = run(["--ask", "read the password file"], {"ERR_CONF": look_conf})
        check(proc.returncode == 0, f"refused look ask failed: {proc.stderr}")
        check(len(state.requests) == before + 2, "refused look should still answer")
        check("refused look" in proc.stderr, "refusal should be visible on stderr")
        last_user = state.requests[-1]["messages"][-1]["content"]
        check(last_user.startswith("Look refused"), "model not told about refusal")
        check("root:" not in last_user, "refused lookup leaked file content")
        # Depth one: a second LOOK is treated as prose, never executed again.
        state.replies = ["LOOK: cat VERSION", "LOOK: git status"]
        before = len(state.requests)
        proc = run(["--ask", "chain a look"], {"ERR_CONF": look_conf})
        check(proc.returncode == 0, f"second look ask failed: {proc.stderr}")
        check(len(state.requests) == before + 2,
              "look depth exceeded one lookup")
        ok("tools = look: allowlist, refusal, depth one")

        # ── captured output: what a command printed reaches the model ─
        state.reply = "The load is high on three processes."
        # Captured output is bounded to the tail (the model gets the shape
        # of the output, not 200 lines of it).
        with open(stdout_file, "w") as f:
            f.write("\n".join("row %d" % i for i in range(200))
                    + "\n\x1b[1m\x1b[7m%\x1b[0m \r\n")
        proc = run([], {"_ERR_LAST_CMD": "ps aux", "_ERR_LAST_EXIT": "0",
                       "_ERR_STDOUT_FILE": stdout_file})
        user = state.requests[-1]["messages"][-1]["content"]
        check("row 199" in user, "captured stdout tail missing")
        check("row 159" not in user, "captured stdout not bounded to the tail")
        request_count = len(state.requests)
        record = run(["--record"], {"_ERR_LAST_CMD": "brew list", "_ERR_LAST_EXIT": "0",
                                    "_ERR_STDOUT_FILE": stdout_file})
        check(record.returncode == 0, "--record should succeed")
        check("Command: brew list" in record.stdout, "record omitted the command")
        check("Exit code: 0" in record.stdout, "record omitted the exit code")
        check("row 199" in record.stdout, "record omitted captured output")
        check("\n%" not in record.stdout, "record retained the shell prompt artifact")
        check(len(state.requests) == request_count, "record contacted the model")
        ok("captured output reaches the explain prompt")
        ok("record prints the local command/output without a model")

        # ── question mode carries the last command as context ────────
        state.reply = "Looks like ten busy processes."
        proc = run(["--ask", "what is going on"],
                   {"_ERR_LAST_CMD": "ps aux | head", "_ERR_LAST_EXIT": "0",
                    "_ERR_LAST_FRESH": "1", "_ERR_STDOUT_FILE": stdout_file})
        check(proc.returncode == 0, f"context ask failed: {proc.stderr}")
        user = state.requests[-1]["messages"][-1]["content"]
        check("the command I just ran" in user, "question lost the last command context")
        check("Command: ps aux | head" in user, "question context missing the command")
        check("row 199" in user, "question context missing captured output")
        check("Question: what is going on" in user, "question text not last")

        # Stale context must not leak: once err has answered, the launcher
        # clears _ERR_LAST_FRESH and the next question is bare.
        proc = run(["--ask", "what is a glob"],
                   {"_ERR_LAST_CMD": "ps aux | head", "_ERR_STDOUT_FILE": stdout_file})
        check(state.requests[-1]["messages"][-1]["content"] == "what is a glob",
              "non-fresh command leaked into a later question")
        ok("question context is one turn only")

        # ── one prompt, one source: defaults live in err.py ──────────
        # err.conf carries no prompt text by default; `err doctor` asks err.py
        # what is in force. Overrides are read from either key, the new one
        # winning, and the merged text is what the launcher's doctor row shows.
        prompt_conf = os.path.join(tmp, "prompt.conf")
        with open(prompt_conf, "w") as f:
            f.write("model_id = system\n")

        def prompt(kind, conf=prompt_conf):
            proc = run(["--prompt", kind], {"ERR_CONF": conf})
            check(proc.returncode == 0, f"--prompt {kind} failed: {proc.stderr}")
            origin, _, text = proc.stdout.rstrip("\n").partition("\t")
            return origin, text

        def refused(kind, conf=prompt_conf):
            proc = run(["--prompt", kind], {"ERR_CONF": conf})
            return proc.returncode == 1 and "err reset" in proc.stderr

        # The prompts exist only in err.conf: a missing or empty key stops err.
        check(refused("explain"), "a conf without explain_system_prompt must refuse")
        check(refused("question"), "a conf without question_system_prompt must refuse")
        with open(prompt_conf, "w") as f:
            f.write("explain_system_prompt =\nquestion_system_prompt = \n")
        check(refused("explain") and refused("question"),
              "an empty prompt key must refuse")

        shipped = SHIPPED
        check(shipped.get("explain_system_prompt", "").startswith("You explain"),
              "the shipped err.conf lacks the explain prompt")
        check(shipped.get("question_system_prompt", "").startswith("You answer"),
              "the shipped err.conf lacks the question prompt")
        with open(prompt_conf, "w") as f:
            f.write("explain_system_prompt = " + shipped["explain_system_prompt"] + "\n"
                    "question_system_prompt = " + shipped["question_system_prompt"] + "\n")
        check(prompt("explain") == ("conf", shipped["explain_system_prompt"]),
              "explain prompt not read from err.conf")
        check(prompt("question") == ("conf", shipped["question_system_prompt"]),
              "question prompt not read from err.conf")

        with open(prompt_conf, "w") as f:
            f.write("system_prompt = Legacy explain.\n")
        check(refused("explain"), "the legacy system_prompt key must not count")

        with open(prompt_conf, "w") as f:
            f.write("explain_system_prompt = New explain.\n"
                    "question_system_prompt = Answer in one word.\n")
        check(prompt("explain") == ("conf", "New explain."), "explain override ignored")
        check(prompt("question") == ("conf", "Answer in one word."),
              "question override ignored")
        proc = run(["--prompt", "bogus"], {"ERR_CONF": prompt_conf})
        check(proc.returncode == 2, "--prompt bogus should exit 2")

        ok("prompts come from one source, both keys honoured")

        # ── session round-trip persists and reloads turns ────────────
        sess = json.loads(read(session_file(sid)))
        check(len(sess["turns"]) >= 2, "session did not accumulate turns")
        check(sess["turns"][0]["q"].startswith("Command: ls -la"), "turn q lost")
        check(sess["turns"][0]["a"] == "It lists files.", "turn a lost")
        check(sess["turns"][1]["q"] == "how do I list files", "ask turn q lost")
        ok("session round-trip")

        # ── redaction happens before persisting ──────────────────────
        state.reply = "done"
        state.usage_total = 5
        proc = run(["--ask", "export GITHUB_TOKEN=ghp_secret123"])
        check(proc.returncode == 0, f"redaction ask failed: {proc.stderr}")
        raw = read(session_file(sid))
        check("ghp_secret123" not in raw, "secret persisted to session file")
        check("«redacted»" in raw, "redaction marker not persisted")
        ok("redaction before persistence")

        # ── resume listing prints a row ──────────────────────────────
        proc = run(["resume"])
        check(proc.returncode == 0, f"resume failed: {proc.stderr}")
        rows = [line for line in proc.stdout.splitlines() if line.strip()]
        check(bool(rows), "resume printed no rows")
        # A row is `err resume 1  <age>  '<title>'` — the tty and cwd are
        # stored but not shown.
        check(rows[0].strip().startswith("err resume 1  "),
              f"resume row malformed: {rows[0]!r}")
        check("resume 1" in proc.stdout and "'ls -la'" in rows[0],
              f"resume row does not carry the quoted title: {rows[0]!r}")
        check("ttys" not in rows[0] and REPO not in rows[0],
              f"resume row still carries tty/cwd: {rows[0]!r}")

        # A title with a raw line break (multi-line question, older session
        # file) must not split the row: `err resume` prints one row per session.
        broken_sid = str(uuid.uuid4())
        os.makedirs(os.path.join(tmp, "sessions"), exist_ok=True)
        with open(session_file(broken_sid), "w") as f:
            json.dump({
                "id": broken_sid,
                "last_used": int(time.time()),
                "tty": "ttys001",
                "cwd": REPO,
                "title": "first line\nsecond line",
                "turns": [{"q": "one", "a": "1"}, {"q": "two", "a": "2"}],
            }, f)
        proc = run(["resume"])
        check(proc.returncode == 0, f"resume with a multi-line title failed: {proc.stderr}")
        check("first line second line" in proc.stdout,
              "a multi-line session title did not become one line")
        check("first line\nsecond line" not in proc.stdout,
              "resume printed a raw line break inside a title")
        ok("resume listing")

        # ── Esc cancels the resume picker without dumping the list ───
        # The picker erases its frame; printing the rows afterwards is what
        # leaves the whole history hanging in the console.
        import select
        import pty
        env = os.environ.copy()
        env.update(base_env)
        pid, master = pty.fork()
        if pid == 0:
            os.execve(sys.executable, [sys.executable, ERR_PY, "resume"], env)
        time.sleep(1.0)
        # Drain what the picker painted before the key, then everything the
        # cancel writes. The frame legitimately contains the rows; the bytes
        # written *after* Esc must not.
        painted = b""
        while select.select([master], [], [], 0.05)[0]:
            try:
                data = os.read(master, 4096)
            except OSError:
                data = b""
            if not data:
                break
            painted += data
        os.write(master, b"\x1b")
        after = b""
        while True:
            try:
                data = os.read(master, 4096)
            except OSError:
                break
            if not data:
                break
            after += data
        os.close(master)
        _, cancel_status = os.waitpid(pid, 0)
        checked_paint = painted.decode("utf-8", "replace")
        cancelled = after.decode("utf-8", "replace")
        check("err resume 1" in checked_paint,
              "the resume picker did not open on a terminal")
        check("err resume 1" not in cancelled,
              "Esc left the session list hanging in the console")
        check(os.WIFEXITED(cancel_status) and os.WEXITSTATUS(cancel_status) == 0,
              f"Esc did not cancel cleanly: {cancel_status!r}")
        ok("Esc cancels the resume list")

        # ── picker rows fit the terminal ─────────────────────────────
        # The picker moves the cursor up by the number of lines it painted, so
        # a row wider than the window (a long session title on a narrow
        # terminal) wraps, the count no longer matches, and the frame smears.
        check(errmod.fit_columns("abcdef", 4) == "abcd",
              "fit_columns does not truncate to the window width")
        check(errmod.fit_columns("abcdef", 6) == "abcdef",
              "fit_columns drops text that already fits")
        check(errmod.fit_columns("ab日本cd", 6) == "ab日本",
              "fit_columns does not count wide characters as two columns")
        check(errmod.fit_columns("abc", 0) == "",
              "fit_columns returns text for a zero-width window")
        ok("picker rows fit the terminal width")

        # ── token estimate when the server omits usage ───────────────
        state.usage_total = None
        state.reply = "a" * 40  # estimated at len(text)//4 == 10
        sid2 = str(uuid.uuid4())
        proc = run(
            ["--ask", "estimate please"],
            {"_ERR_SESSION_ID": sid2, "_ERR_TOKENS_FILE": tokens_file_2},
        )
        check(proc.returncode == 0, f"estimate ask failed: {proc.stderr}")
        check(int(read(tokens_file_2).strip()) == 10, "token estimate was not len//4")
        ok("token estimate fallback")

        # ── new writes the id to _ERR_SESSION_ID_FILE ────────────────
        new_id_file = os.path.join(tmp, "new_session_id")
        proc = run(["new"], {"_ERR_SESSION_ID_FILE": new_id_file})
        check(proc.returncode == 0, f"new failed: {proc.stderr}")
        content = read(new_id_file)
        check(content.endswith("\n"), "session id file should be one line")
        new_id = content.strip()
        check("\n" not in new_id, "session id file has more than one line")
        uuid.UUID(new_id)  # raises if not a uuid
        # An untouched session is not saved at all: no (untitled) resume row.
        check(not os.path.isfile(session_file(new_id)),
              "new created an empty session file")
        check(read(turns_file).strip() == "0", "new did not publish 0 turns")
        check(read(tokens_file).strip() == "0", "new did not publish 0 tokens")
        check("new session" in proc.stdout, "new did not confirm the reset")
        # And it must really be empty on the next ask: no history from `sid`.
        state.reply = "Fresh start."
        proc = run(["--ask", "anything"], {"_ERR_SESSION_ID": new_id})
        check(proc.returncode == 0, f"ask after new failed: {proc.stderr}")
        msgs = state.requests[-1].get("messages", [])
        check([m.get("role") for m in msgs] == ["system", "user"],
              f"ask after new carried history: {msgs}")
        check(read(turns_file).strip() == "1", "ask did not publish 1 turn")
        check(read(tokens_file).strip() != "0", "ask did not publish its tokens")
        # One answer is enough: it is a saved, resumable session right away.
        check(os.path.isfile(session_file(new_id)),
              "a one-answer session was not saved")
        check(not os.path.isfile(draft_file(new_id)),
              "a one-answer session left a draft behind")
        # The second answer is appended to the same saved session.
        state.reply = "Second answer."
        proc = run(["--ask", "and again?"], {"_ERR_SESSION_ID": new_id})
        check(proc.returncode == 0, f"second ask failed: {proc.stderr}")
        msgs = state.requests[-1].get("messages", [])
        check([m.get("role") for m in msgs] == ["system", "user", "assistant", "user"],
              f"second ask lost the first answer: {msgs}")
        check(not os.path.isfile(draft_file(new_id)),
              "a saved session left a draft behind")
        with open(session_file(new_id)) as f:
            fresh = json.load(f)
        check(len(fresh.get("turns") or []) == 2,
              "the saved session does not hold both answers")
        ok("sessions are saved from the first answer")

        # `err stop` calls this: mint a session silently and reset both files.
        reset_file = os.path.join(tmp, "reset_session_id")
        proc = run(["--reset-session"], {"_ERR_SESSION_ID_FILE": reset_file})
        check(proc.returncode == 0, f"--reset-session failed: {proc.stderr}")
        check(proc.stdout == "", f"--reset-session was not silent: {proc.stdout!r}")
        reset_id = read(reset_file).strip()
        uuid.UUID(reset_id)
        check(read(turns_file).strip() == "0", "reset did not clear the turn count")
        check(read(tokens_file).strip() == "0", "reset did not clear the token count")
        ok("--reset-session clears the counters silently")

        # ── delete declines cleanly, then removes on confirmation ────
        proc = run(["delete"], stdin="n\n")
        check(proc.returncode == 0, f"delete decline failed: {proc.stderr}")
        check("Cancelled" in proc.stdout, "delete decline message missing")
        check(os.path.isfile(session_file(sid)), "declined delete removed files")
        proc = run(["delete"], stdin="y\n")
        check(proc.returncode == 0, f"delete failed: {proc.stderr}")
        check(not os.path.isfile(session_file(sid)), "confirmed delete left files")
        ok("delete confirm")

        # Alias expansion: a pre-seeded cache must be used without rebuilding
        # (with backend=mlx it used to never be built, so aliases were explained
        # as unrelated commands).
        cache = errmod.shell_config_cache_path()
        with open(cache, "w") as f:
            json.dump({"aliases": {"ports": "lsof -i -P -n | grep LISTEN"},
                       "functions": {"lk": "uv run lk $@"}}, f)
        check(errmod.shell_defn("ports -i") == "alias: lsof -i -P -n | grep LISTEN",
              "alias expansion from the cache")
        check(errmod.shell_defn("lk foo").startswith("function:"),
              "function expansion from the cache")
        ok("shell alias/function expansion")

        # Explain turns persist the command line as the session title; it must
        # be redacted like everything else (the title is what `err resume` shows).
        secret = "export GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789"
        proc = run([], extra={"_ERR_LAST_CMD": secret, "_ERR_LAST_EXIT": "0"})
        check(proc.returncode == 0, f"explain with a secret failed: {proc.stderr}")
        with open(session_file(sid)) as f:
            data = json.load(f)
        check("ghp_" not in data.get("title", ""), "session title leaked a secret")
        check("ghp_" not in json.dumps(data), "session file leaked a secret")
        ok("explain title is redacted")

        # The mlx backend must not send err.conf's fm model_id ("system") to the
        # server: mlx-vlm would try to load an HF repo called "system".
        saved_env = {k: os.environ.get(k) for k in ("ERR_STATE_DIR", "ERR_MLX_MODEL")}
        os.environ["ERR_STATE_DIR"] = tempfile.mkdtemp(prefix="err-state-", dir=tmp)
        os.environ.pop("ERR_MLX_MODEL", None)
        try:
            check(errmod.mlx_model_id() == "", "unknown mlx model should be empty")
            with open(os.path.join(errmod.state_dir(), "last-model"), "w") as f:
                f.write("mlx-community/Some-Model\n")
            check(errmod.mlx_model_id() == "mlx-community/Some-Model",
                  "mlx_model_id did not read last-model")
            for sentinel in ("apple-fm", "system", "pcc"):
                with open(os.path.join(errmod.state_dir(), "last-model"), "w") as f:
                    f.write(sentinel + "\n")
                check(errmod.mlx_model_id() == "",
                      "mlx_model_id returned the fm sentinel %r" % sentinel)
            os.environ["ERR_MLX_MODEL"] = "explicit/model"
            check(errmod.mlx_model_id() == "explicit/model",
                  "ERR_MLX_MODEL did not win")
        finally:
            os.environ.pop("ERR_MLX_MODEL", None)
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        ok("mlx model id resolution")

        # The selected model decides the backend, even if err.conf is stale.
        # `err run apple-fm` used to record last-model but leave backend=mlx,
        # so the next question failed with "no MLX model selected" instead of
        # using the on-device model that was already running.
        saved_env = {k: os.environ.get(k) for k in
                     ("ERR_STATE_DIR", "ERR_BACKEND", "ERR_MLX_MODEL")}
        saved_cfg = dict(errmod.CFG)
        os.environ["ERR_STATE_DIR"] = tempfile.mkdtemp(prefix="err-state-", dir=tmp)
        os.environ.pop("ERR_BACKEND", None)
        os.environ.pop("ERR_MLX_MODEL", None)

        def select(model, backend):
            with open(os.path.join(errmod.state_dir(), "last-model"), "w") as f:
                f.write(model + "\n")
            errmod.CFG["backend"] = backend

        try:
            select("apple-fm", "mlx")
            check(errmod.backend_name() == "fm",
                  "an apple-fm selection with backend=mlx did not use fm")
            # And the real answer path must take the fm branch, not exit with
            # "no MLX model selected" before it reaches the running server.
            saved_ensure = errmod.ensure_running
            errmod.ensure_running = lambda: True
            try:
                errmod.CFG["model_id"] = "system"
                base, model = errmod.prepare_backend()
                check(base == errmod.MLX_HOST and model == "system",
                      "prepare_backend did not use the on-device model")
            finally:
                errmod.ensure_running = saved_ensure
            select("mlx-community/Some-Model", "fm")
            check(errmod.backend_name() == "mlx",
                  "an MLX selection with backend=fm did not use :11500")
            select("apple-fm", "pcc")
            check(errmod.backend_name() == "pcc",
                  "an apple-fm selection lost the pcc flavor")
            os.remove(os.path.join(errmod.state_dir(), "last-model"))
            errmod.CFG["backend"] = "mlx"
            check(errmod.backend_name() == "mlx",
                  "backend must stand when no model has been selected")
        finally:
            errmod.CFG.clear()
            errmod.CFG.update(saved_cfg)
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        ok("backend follows the selected model")

        # Autostart: `err "<question>"` brings the server up itself, but must
        # never spawn a launch when the user turned it off (scripts, CI, a
        # machine where loading 6 GB of weights is not wanted).
        saved_env = {k: os.environ.get(k) for k in
                     ("ERR_STATE_DIR", "ERR_MLX_MODEL", "ERR_BASE_URL",
                      "ERR_MLX_AUTOSTART", "ERR_BACKEND")}
        os.environ["ERR_STATE_DIR"] = tempfile.mkdtemp(prefix="err-state-", dir=tmp)
        os.environ["ERR_MLX_MODEL"] = "mock/model"
        os.environ["ERR_BASE_URL"] = "http://127.0.0.1:9"   # nothing listens
        # Without this the call takes the fm branch, starts the real fm server
        # and returns instead of raising — the assertion below then lies.
        os.environ["ERR_BACKEND"] = "mlx"
        try:
            for value in ("off", "0", "false", "no"):
                os.environ["ERR_MLX_AUTOSTART"] = value
                check(not errmod.autostart_enabled(),
                      f"ERR_MLX_AUTOSTART={value} should disable autostart")
            os.environ["ERR_MLX_AUTOSTART"] = "on"
            check(errmod.autostart_enabled(), "ERR_MLX_AUTOSTART=on should enable it")
            os.environ.pop("ERR_MLX_AUTOSTART")
            check(errmod.autostart_enabled(), "autostart should default to on")

            # `ensure` owns readiness. A brief failed probe immediately after it
            # returns must not turn successful startup into a false failure.
            old_call = errmod.subprocess.call
            old_ready = errmod.mlx_ready
            try:
                errmod.subprocess.call = lambda *a, **kw: 0
                errmod.mlx_ready = lambda _base: False
                check(errmod.autostart_mlx("http://127.0.0.1:11500", "mock/model"),
                      "successful ensure must hand readiness to the bounded waiter")
            finally:
                errmod.subprocess.call = old_call
                errmod.mlx_ready = old_ready

            # With autostart off and no server, the old instruction is printed
            # and err exits 1 instead of hanging or launching.
            os.environ["ERR_MLX_AUTOSTART"] = "off"
            err_out = io.StringIO()
            raised = 0
            with contextlib.redirect_stderr(err_out):
                try:
                    errmod.prepare_backend()
                except SystemExit as exc:
                    raised = exc.code
            check(raised == 1, f"prepare_backend should exit 1, got {raised!r}")
            check("not reachable" in err_out.getvalue(),
                  "missing the not-reachable message: " + err_out.getvalue())
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        ok("mlx autostart opt-out")

        # ── idle watchdog: every server err starts gets shut down ────
        # A server nothing ever touches must die after idle_timeout_minutes;
        # one whose heartbeat keeps being stamped must not. ERR_WATCHDOG_POLL
        # keeps this to a few seconds instead of the production 20 s tick.
        wd = tempfile.mkdtemp(prefix="err-watchdog-", dir=tmp)
        wd_conf = os.path.join(wd, "err.conf")
        with open(wd_conf, "w") as f:
            f.write("idle_timeout_minutes = 0.05\n")
        wd_env = dict(os.environ)
        wd_env.update({
            "ERR_CONF": wd_conf,
            "ERR_STATE_DIR": wd,
            "ERR_WATCHDOG_POLL": "0.2",
        })

        def arm(pid, port=None, idle=None, env_extra=None):
            args = [sys.executable, ERR_PY, "--watchdog", str(pid)]
            if port is not None:
                args += ["--port", str(port)]
            if idle is not None:
                args += ["--idle", str(idle)]
            env = dict(wd_env)
            env.update(env_extra or {})
            return subprocess.run(
                args, cwd=REPO, env=env, capture_output=True, text=True,
                timeout=30,
            )

        def wait_gone(proc, seconds=8.0):
            deadline = time.time() + seconds
            while time.time() < deadline:
                if proc.poll() is not None:
                    return True
                time.sleep(0.2)
            return proc.poll() is not None

        idle = subprocess.Popen(["/bin/sleep", "120"])
        try:
            check(arm(idle.pid).returncode == 0, "arming the watchdog failed")
            for _ in range(60):
                if idle.poll() is not None:
                    break
                time.sleep(0.25)
            check(idle.poll() is not None,
                  "an idle server survived past idle_timeout_minutes")
        finally:
            if idle.poll() is None:
                idle.kill()
            idle.wait()

        busy = subprocess.Popen(["/bin/sleep", "120"])
        try:
            check(arm(busy.pid).returncode == 0, "arming the watchdog failed")
            hb = os.path.join(wd, "fm_heartbeat")
            for _ in range(24):              # ~6 s = 3x the idle timeout
                with open(hb, "w") as f:
                    f.write("1")
                if busy.poll() is not None:
                    break
                time.sleep(0.25)
            check(busy.poll() is None,
                  "a busy server (fresh heartbeat) was killed")
        finally:
            if busy.poll() is None:
                busy.kill()
            busy.wait()
        ok("idle watchdog reaps idle servers, spares busy ones")

        # A client err knows nothing about (curl, pi, another app) stamps no
        # heartbeat and may not hold a connection open, so CPU is the last
        # safety net: a server that generates tokens burns some.
        worker = subprocess.Popen(
            [sys.executable, "-c", "while True: pass"])
        try:
            check(arm(worker.pid, 11599).returncode == 0,
                  "arming a port watchdog failed")
            time.sleep(3.5)                    # > 3x the idle timeout
            check(worker.poll() is None,
                  "a CPU-busy server (no heartbeat, no connection) was killed")
        finally:
            if worker.poll() is None:
                worker.kill()
            worker.wait()
        ok("idle watchdog spares a server that is burning CPU")

        # A per-launch override (`err run --idle 45m`) beats err.conf: here it
        # RAISES the limit above the 3 s in the test conf, so the server must
        # outlive a window in which the conf alone would have reaped it.
        override = subprocess.Popen(["/bin/sleep", "120"])
        try:
            check(arm(override.pid, idle=5).returncode == 0,
                  "arming with --idle failed")
            time.sleep(5.0)                    # > conf (3 s) + one poll
            check(override.poll() is None,
                  "a per-launch --idle override was ignored")
        finally:
            if override.poll() is None:
                override.kill()
            override.wait()
        ok("a per-launch --idle override beats err.conf")

        kept = subprocess.Popen(["/bin/sleep", "120"])
        try:
            check(arm(kept.pid, idle=0).returncode == 0,
                  "arming with --idle 0 failed")
            time.sleep(2.0)                    # > 3x the conf timeout
            check(kept.poll() is None, "idle 0 did not mean 'never stop'")
        finally:
            if kept.poll() is None:
                kept.kill()
            kept.wait()
        ok("--idle 0 / --keep never reaps")

        # err.conf is the only source of the budget, so `continuous_run = on`
        # (and its spelling-free alias `idle_timeout_minutes = off`) must keep
        # a server up with no launch flag at all — and --idle-budget is the ONE
        # resolver `err doctor` asks, so it must say the same thing.
        for spelling in ("continuous_run = on\nidle_timeout_minutes = 0.05\n",
                         "idle_timeout_minutes = off\n"):
            conf = os.path.join(wd, "continuous.conf")
            with open(conf, "w") as f:
                f.write(spelling)
            proc = subprocess.Popen(["/bin/sleep", "120"])
            try:
                check(arm(proc.pid, env_extra={"ERR_CONF": conf}).returncode == 0,
                      "arming a continuous watchdog failed")
                time.sleep(2.0)            # > 3x the 0.05 min test budget
                check(proc.poll() is None,
                      "continuous run reaped the server: " + spelling.strip())
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            budget = subprocess.run(
                [sys.executable, ERR_PY, "--idle-budget"], cwd=REPO,
                env=dict(wd_env, ERR_CONF=conf), capture_output=True, text=True,
                timeout=30,
            )
            check(budget.stdout.strip() == "never",
                  "--idle-budget did not report continuous run: %r" % budget.stdout)
        ok("continuous_run = on / idle_timeout_minutes = off never reap")

        # ... and the same resolver reports the number, so doctor cannot show a
        # different budget than the next launch will arm.
        budget = subprocess.run(
            [sys.executable, ERR_PY, "--idle-budget"], cwd=REPO, env=wd_env,
            capture_output=True, text=True, timeout=30,
        )
        check(budget.stdout.strip() == "0.05",
              "--idle-budget did not read err.conf: %r" % budget.stdout)
        broken = os.path.join(wd, "broken.conf")
        with open(broken, "w") as f:
            f.write("continuous_run = off\n")
        budget = subprocess.run(
            [sys.executable, ERR_PY, "--idle-budget"], cwd=REPO,
            env=dict(wd_env, ERR_CONF=broken), capture_output=True, text=True,
            timeout=30,
        )
        check(budget.returncode == 2 and "idle_timeout_minutes" in budget.stderr,
              "a conf with no idle budget must fail loudly, not default: %r/%r"
              % (budget.returncode, budget.stderr))
        proc = subprocess.Popen(["/bin/sleep", "120"])
        try:
            check(arm(proc.pid, env_extra={"ERR_CONF": broken}).returncode != 0,
                  "a watchdog was armed from an unreadable budget")
            time.sleep(1.0)
            check(proc.poll() is None, "an unreadable budget reaped the server")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        ok("--idle-budget is the single source of the budget")

        # The endpoint is one knob too: `mlx_port`. `mlx_base_url` is derived
        # from it and only overrides for a remote server, so the shipped conf
        # states the port once (an explicit 11500 in two keys is exactly how
        # they drift apart).
        port_conf = os.path.join(wd, "port.conf")
        with open(port_conf, "w") as f:
            f.write("mlx_port = 11555\nidle_timeout_minutes = 30\n")
        proc = run(["--mlx-base-url"], {"ERR_CONF": port_conf, "ERR_BASE_URL": ""})
        check(proc.stdout.strip() == "http://127.0.0.1:11555",
              "mlx_base_url is not derived from mlx_port: %r" % proc.stdout)
        with open(port_conf, "a") as f:
            f.write("mlx_base_url = http://127.0.0.1:1234\n")
        proc = run(["--mlx-base-url"], {"ERR_CONF": port_conf, "ERR_BASE_URL": ""})
        check(proc.stdout.strip() == "http://127.0.0.1:1234",
              "an explicit mlx_base_url did not win: %r" % proc.stdout)
        ok("mlx_base_url is derived from mlx_port")

        # A connection that has just appeared buys the socket grace; a pooled
        # keep-alive socket that has been open past it does NOT, or one client
        # holding a connection open would pin a model forever.
        import socket as _socket
        listener = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        listener.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 11598))
        listener.listen(1)
        client = _socket.create_connection(("127.0.0.1", 11598))
        peer, _ = listener.accept()
        pooled = subprocess.Popen(["/bin/sleep", "120"])
        try:
            check(arm(pooled.pid, 11598, env_extra={
                "ERR_SOCKET_GRACE": "0.2"}).returncode == 0,
                  "arming a keep-alive watchdog failed")
            check(wait_gone(pooled),
                  "a pooled keep-alive connection kept an idle server alive")
        finally:
            if pooled.poll() is None:
                pooled.kill()
            pooled.wait()
            for sock in (client, peer, listener):
                try:
                    sock.close()
                except OSError:
                    pass
        ok("a pooled keep-alive connection does not pin a model")

        # Memory pressure drops the idle limit to idle_timeout_pressure_minutes:
        # weights are the first thing worth giving back when the Mac starts
        # swapping.
        pressured = subprocess.Popen(["/bin/sleep", "120"])
        try:
            # --idle 5 would never reap inside the window; the pressure limit
            # (3 s) must win over both the conf and the launch override.
            check(arm(pressured.pid, idle=5,
                      env_extra={"ERR_MEMORY_PRESSURE": "1",
                                 "ERR_IDLE_PRESSURE_MIN": "0.05"}
                      ).returncode == 0,
                  "arming a pressure watchdog failed")
            check(wait_gone(pressured),
                  "memory pressure did not shorten the idle timeout")
        finally:
            if pressured.poll() is None:
                pressured.kill()
            pressured.wait()
        ok("memory pressure reaps an idle server early")

        # Every reap leaves a breadcrumb: a model that disappears must not look
        # like a crash.
        log_path = os.path.join(wd, "logs", "watchdog.log")
        text = ""
        if os.path.isfile(log_path):
            with open(log_path) as f:
                text = f.read()
        check("stopped" in text and "memory pressure" in text,
              "the reaper left no breadcrumb in logs/watchdog.log: " + text)
        ok("a reap is logged to logs/watchdog.log")

        print(f"\nALL {len(passed)} TESTS PASSED")
        return 0
    except AssertionError as exc:
        print(f"\nFAIL: {exc}", file=sys.stderr)
        return 1
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
