"""pi, the coding agent (https://pi.dev), as a provider: Den Mail talks to `pi --mode rpc`.

pi brings its own providers, logins and model catalogue; Den Mail only picks one of
the models pi offers and asks it. Every request starts a fresh `pi` with no session,
no tools, no extensions, skills, prompt templates or context files, so the mail text
is a prompt and nothing else: the agent cannot run commands or read files on its behalf.
The protocol is JSON lines on stdin and stdout (pi's docs/rpc.md): commands carry an
`id`, answers come back as `{"type": "response", "id": …}` among the run's events.
"""

from __future__ import annotations

import contextlib
import glob
import json
import os
import queue
import shutil
import subprocess  # nosec B404 - runs the pi the user chose, without a shell
import threading
import time
from pathlib import Path

from .errors import LLMError
from .http import DEFAULT_TIMEOUT
from .spec import ModelInfo, Spec

LIST_TIMEOUT = 30          # pi starts Node and may refresh its catalogue first
EFFORT_LEVELS = ("off", "minimal", "low", "medium", "high")   # pi clamps to what the model takes
BASE_ARGS = ("--mode", "rpc", "--no-session", "--no-tools", "--no-extensions", "--no-skills",
             "--no-context-files", "--no-prompt-templates")
STDERR_KEEP = 2000


# ---------------------------------------------------------------- finding pi

def _extra_dirs() -> list[str]:
    """Where npm, fnm, nvm, Volta, Bun and Homebrew put `pi` (and `node`): an app started
    from the Finder or a desktop file gets a bare PATH that knows none of them."""
    home = Path.home()
    dirs = [home / ".local/bin", home / ".npm-global/bin", home / ".bun/bin", home / ".volta/bin",
            home / ".pi/bin", home / ".local/share/fnm/aliases/default/bin",
            home / "Library/Application Support/fnm/aliases/default/bin",
            Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    nvm = sorted(glob.glob(str(home / ".nvm/versions/node/*/bin")), reverse=True)
    return [str(d) for d in dirs] + nvm


def search_path() -> str:
    seen: list[str] = []
    for d in os.environ.get("PATH", "").split(os.pathsep) + _extra_dirs():
        if d and d not in seen:
            seen.append(d)
    return os.pathsep.join(seen)


def find(command: str) -> str | None:
    """The pi executable `command` names (a name looked up on the PATH, or a path)."""
    command = os.path.expanduser(command.strip() or "pi")
    if os.sep in command:
        return command if os.path.isfile(command) and os.access(command, os.X_OK) else None
    return shutil.which(command, path=search_path())


# ---------------------------------------------------------------- one session

class _Rpc:
    """A running `pi --mode rpc`: send commands, read responses and events."""

    def __init__(self, argv: list[str]) -> None:
        exe = argv[0]
        env = dict(os.environ)
        # pi is a Node script (`#!/usr/bin/env node`); node usually sits beside it.
        env["PATH"] = os.pathsep.join([os.path.dirname(exe), search_path()])
        try:
            self.proc = subprocess.Popen(  # nosec B603 - argv list, no shell
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                cwd=str(Path.home()), start_new_session=True)
        except OSError as e:
            raise LLMError(f"Could not start pi ({exe}): {e}") from e
        self.records: queue.Queue = queue.Queue()
        self.backlog: list[dict] = []
        self.stderr = b""
        self._next = 0
        threading.Thread(target=self._read_stdout, name="pi-stdout", daemon=True).start()
        threading.Thread(target=self._read_stderr, name="pi-stderr", daemon=True).start()

    def _read_stdout(self) -> None:
        for raw in self.proc.stdout:   # split on LF only, as pi's framing asks
            line = raw.rstrip(b"\r\n")
            if not line:
                continue
            with contextlib.suppress(ValueError):
                record = json.loads(line.decode("utf-8", "replace"))
                if isinstance(record, dict):
                    self.records.put(record)
        self.records.put(None)   # pi is gone

    def _read_stderr(self) -> None:
        for raw in self.proc.stderr:
            self.stderr = (self.stderr + raw)[-STDERR_KEEP:]

    def _gone(self) -> LLMError:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(timeout=1)
        detail = self.stderr.decode("utf-8", "replace").strip().splitlines()
        reason = detail[-1] if detail else f"exit status {self.proc.returncode}"
        return LLMError(f"pi stopped: {reason}")

    def _take(self, deadline: float) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LLMError("pi did not answer in time")
        try:
            record = self.records.get(timeout=remaining)
        except queue.Empty as e:
            raise LLMError("pi did not answer in time") from e
        if record is None:
            self.records.put(None)
            raise self._gone()
        return record

    def send(self, command: dict) -> None:
        try:
            self.proc.stdin.write((json.dumps(command) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise self._gone() from e

    def request(self, kind: str, deadline: float, **fields) -> dict:
        """Send one command and return its response's `data` (LLMError when pi says no)."""
        self._next += 1
        rid = f"den-{self._next}"
        self.send({"id": rid, "type": kind, **fields})
        while True:
            record = self._take(deadline)
            if record.get("type") == "response" and record.get("id") == rid:
                if not record.get("success"):
                    raise LLMError(f"pi: {record.get('error') or kind + ' failed'}")
                data = record.get("data")
                return data if isinstance(data, dict) else {}
            self.backlog.append(record)

    def event(self, kinds: tuple[str, ...], deadline: float) -> dict:
        for i, record in enumerate(self.backlog):
            if record.get("type") in kinds:
                del self.backlog[: i + 1]
                return record
        self.backlog.clear()
        while True:
            record = self._take(deadline)
            if record.get("type") in kinds:
                return record

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.proc.stdin.close()
        try:
            self.proc.terminate()
            self.proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            with contextlib.suppress(OSError):
                self.proc.kill()


# ------------------------------------------------------------------ provider

class Pi:
    name = "pi"

    def __init__(self, command: str, model: str, key: str | None = None, effort: str = "",
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        self.command = command
        self.model = model.strip()          # "provider/id" as pi lists it; "" = pi's own default
        self.effort = effort if effort in EFFORT_LEVELS else ""
        self.timeout = timeout

    def _start(self, *extra: str) -> _Rpc:
        exe = find(self.command)
        if exe is None:
            raise LLMError(f"pi is not installed (no {self.command or 'pi'} on this machine); "
                           "see https://pi.dev, then log in to a provider with `pi`")
        return _Rpc([exe, *BASE_ARGS, *extra])

    def models(self) -> list[ModelInfo]:
        """The handshake: pi answers with the models it has credentials for."""
        rpc = self._start()
        try:
            data = rpc.request("get_available_models", time.monotonic() + LIST_TIMEOUT)
        finally:
            rpc.close()
        found = []
        for m in data.get("models") or []:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            provider = str(m.get("provider") or "")
            ident = f"{provider}/{m['id']}" if provider else str(m["id"])
            label = f"{m.get('name') or m['id']} ({provider})" if provider else str(m.get("name") or "")
            found.append(ModelInfo(ident, label, EFFORT_LEVELS if m.get("reasoning") else ()))
        return found

    def check(self) -> str:
        models = self.models()
        if not models:
            raise LLMError("pi runs but has no models; log in to a provider with `pi` first (/login)")
        if self.model and self.model not in {m.id for m in models}:
            raise LLMError(f"pi offers {len(models)} models but not {self.model}")
        return f"pi offers {self.model}" if self.model else f"pi offers {len(models)} models"

    def complete(self, system: str, user: str, json_schema: dict | None = None) -> str:
        if json_schema is not None:
            system += ("\n\nAnswer with a single JSON object matching this schema and nothing else:\n"
                       + json.dumps(json_schema))
        deadline = time.monotonic() + self.timeout
        rpc = self._start("--system-prompt", system)
        try:
            if self.model:
                provider, _, ident = self.model.partition("/")
                if ident:
                    rpc.request("set_model", deadline, provider=provider, modelId=ident)
                else:
                    rpc.request("set_model", deadline, modelId=provider)
            if self.effort:
                rpc.request("set_thinking_level", deadline, level=self.effort)
            started = rpc.request("prompt", deadline, message=user)
            if started.get("disposition") == "handled":
                raise LLMError("pi handled the prompt without asking a model")
            end = rpc.event(("agent_end", "agent_settled"), deadline)
            text = self._last_text(rpc, deadline)
            if not text and end.get("type") == "agent_end":
                # A retry may still follow the first run; wait for pi to settle.
                with contextlib.suppress(LLMError):
                    rpc.event(("agent_settled",), min(deadline, time.monotonic() + 60))
                    text = self._last_text(rpc, deadline)
            if not text:
                raise LLMError(_run_error(end) or f"{self.model or 'pi'} answered nothing")
            return text
        finally:
            rpc.close()

    @staticmethod
    def _last_text(rpc: _Rpc, deadline: float) -> str:
        return str(rpc.request("get_last_assistant_text", deadline).get("text") or "").strip()


def _run_error(event: dict) -> str:
    """The provider's error from an `agent_end` event, when the run failed."""
    for message in reversed(event.get("messages") or []):
        if isinstance(message, dict) and message.get("errorMessage"):
            return f"pi: {message['errorMessage']}"[:300]
    return ""


SPEC = Spec(key="pi", title="pi (coding agent)", default_url="pi", default_model="",
            needs_key=False, factory=Pi, uses_url=False)
