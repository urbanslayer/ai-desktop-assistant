"""CommandService: the run_command executor (docs/COMMANDS.md).

Approval design (same one-time-token trick as the terminal run keys in
riko/typing/engine.py): anything that is not allowlisted raises
client_tools.NeedConfirmation carrying a `cmd_token` this service issued
itself, bound to the EXACT command string + resolved cwd + host with a
short TTL. The runtime asks the owner once, showing the exact command and
directory, and re-calls with confirmed=True + the token; the token is
burned on use. A generic hub approval only injects confirmed=True
(riko/client_tools.py) and can NEVER substitute for that ask.

One command at a time (lock); the tray's 'Stop typing / command' calls
cancel(), which SIGKILLs the whole process group. Every call gets one
audit line: `[cmd] auto|approved|refused <command> (@<host>) (<cwd>)
exit=N 0.3s` (denials are logged by install()'s ask_approval wrapper,
because the runtime never re-calls the executor after a deny). The
command text is logged; the output never is.

host=<alias> (docs/HOMELAB.md Part C) runs the command on a configured
homelab host over ssh instead of the PC: the SAME decide() judges it
(remote-home rules, remote allowlist), the approval bubble shows the
host alias + the exact remote command, and execution is one argv
(hosts.ssh_argv) with stdin /dev/null — same timeout kill, output cap,
redaction, env scrub, lock and cancel. ssh exit 255 is reported as a
connection failure with the stderr tail.
"""
from __future__ import annotations

import os
import secrets
import shlex
import threading
import time

from ..client_tools import NeedConfirmation, ToolError
from . import policy, runner
from .hosts import RemoteHost, parse_hosts, ssh_argv
from .recipes import DEFAULT_RECIPES

ASK_PREFIX = "run command:"
CMD_TOKEN_TTL = 120.0    # s: an approval bubble that stale is worthless


class CommandService:
    """Policy + execution for run_command. `runner` is the injectable
    exec hook (tests inject fakes; nothing here runs a real command
    without one), `env` the parent environment to scrub (default
    os.environ), `printer` the audit sink."""

    def __init__(self, cfg=None, home=None, runner_fn=None, env=None,
                 printer=print, now=None, recipes=None):
        c = cfg if isinstance(cfg, dict) else {}
        if isinstance(c.get("commands"), dict):
            c = c["commands"]            # accept the whole config too
        self.home = os.path.expanduser(home or os.environ.get("HOME") or "~")
        self.extra_auto = [str(x) for x in (c.get("auto_allow") or [])]
        self.hosts = parse_hosts(c.get("hosts"), printer=printer)
        self.recipes = ([dict(r) for r in DEFAULT_RECIPES] if recipes is None
                        else recipes)
        self._runner = runner_fn or runner.run_argv
        self._env_source = env if env is not None else os.environ
        self._print = printer
        self._now = now or time.monotonic
        self._lock = threading.Lock()      # one command at a time (rule 10)
        self._tokens: dict[str, dict] = {}
        self._proc = None                  # live Popen (cancel target)
        self.last_exec = None              # last argv/env/timeout (tests)

    # ── one-time approval token (rules 1 + Shape) ──────────────
    def _issue_token(self, command: str, cwd: str, host: str = "") -> str:
        tok = secrets.token_urlsafe(16)
        now = self._now()
        self._tokens = {t: r for t, r in self._tokens.items()
                        if r["expires"] > now}
        self._tokens[tok] = {"cmd": command, "cwd": cwd, "host": host or "",
                             "expires": now + CMD_TOKEN_TTL}
        return tok

    def _consume_token(self, token, command: str, cwd: str,
                       host: str = "") -> bool:
        """Validate and burn. False = no grant (expired, wrong command,
        directory or host, already spent, or minted by something other
        than our own NeedConfirmation round trip)."""
        if not token:
            return False
        rec = self._tokens.pop(str(token), None)
        if rec is None or self._now() > rec["expires"]:
            return False
        return (rec["cmd"] == command and rec["cwd"] == cwd
                and rec["host"] == (host or ""))

    # ── audit (rule 9) ─────────────────────────────────────────
    def _audit(self, kind, command, cwd, exit_code=None, dur=None,
               alias=None):
        tail = (f"exit={exit_code} {dur:.1f}s" if dur is not None
                else f"exit={'-' if exit_code is None else exit_code} -")
        where = f" @{alias}" if alias else ""
        self._print(f"[cmd] {kind} {command}{where} ({cwd}) {tail}")

    # ── cancellation (rule 10) ─────────────────────────────────
    def cancel(self):
        """Tray 'Stop typing / command': kill the running command's whole
        process group. Safe to call when nothing runs."""
        proc = self._proc
        if proc is not None:
            runner.kill_group(proc)
            return True
        return False

    # ── the remote command string (docs/HOMELAB.md Part C) ─────
    @staticmethod
    def _remote_string(d) -> str:
        """The exact string the remote shell receives: shlex.join(argv)
        for single-argv commands (hardened git argv included), the exact
        approved string for shell-syntax ones; a cwd turns it into
        `cd -- <cwd> && <cmd>` — and that IS what the approval shows."""
        body = d.command if d.shell else shlex.join(d.argv)
        cwd = d.cwd
        if cwd and cwd != policy.REMOTE_HOME:
            quoted = ("~/" + shlex.quote(cwd[2:]) if cwd.startswith("~/")
                      else shlex.quote(cwd))
            body = f"cd -- {quoted} && {body}"
        return body

    # ── the executor ───────────────────────────────────────────
    def run(self, command=None, cwd=None, timeout=None, confirmed=False,
            cmd_token=None, host=None, **_kw):
        raw = str(command or "").strip()
        if not raw:
            raise ToolError("run_command: nothing to run")
        hk = str(host or "").strip().lower()
        target: RemoteHost | None = None
        if hk:
            target = self.hosts.get(hk)
            if target is None:
                names = (", ".join(sorted(self.hosts))
                         if self.hosts else "(none configured)")
                raise ToolError(f"run_command: unknown host '{hk}' — "
                                f"configured hosts: {names}")
        d = policy.decide(raw, cwd=cwd, timeout=timeout, home=self.home,
                          extra_auto=self.extra_auto,
                          remote=(policy.RemoteTarget(
                              alias=target.alias,
                              auto_read_only=target.auto_read_only)
                              if target is not None else None))
        if d.mode == "refuse":
            self._audit("refused", raw, d.cwd or str(cwd or self.home),
                        alias=d.remote or None)
            raise ToolError(f"I can't run that: {d.reason}.")
        granted = self._consume_token(cmd_token, d.command, d.cwd, hk)
        if d.mode != "auto" and not granted:
            remote_str = self._remote_string(d) if target else ""
            params = {"command": d.command, "cwd": d.cwd,
                      "timeout": d.timeout,
                      "cmd_token": self._issue_token(d.command, d.cwd, hk)}
            if target is not None:
                params["host"] = target.alias
                summary = (f"{ASK_PREFIX} `{remote_str}` on host "
                           f"'{target.alias}'")
                summary += (" in the remote home" if d.cwd == policy.REMOTE_HOME
                            else f" in {d.cwd}")
                if d.shell:
                    summary += " (shell syntax — the remote shell runs it " \
                               "exactly as written)"
            else:
                summary = f"{ASK_PREFIX} `{d.command}` in {d.cwd}"
                if d.shell:
                    summary += " (shell syntax — runs through bash -c)"
            if d.secret_touch:
                summary += " — this may expose secrets to the model"
            raise NeedConfirmation(summary, "run_command", params)

        if not self._lock.acquire(blocking=False):
            raise ToolError("another command is still running — try again "
                            "in a moment")
        try:
            return self._exec(d, auto=(d.mode == "auto"), host=target)
        finally:
            self._lock.release()

    def _exec(self, d, auto, host: RemoteHost | None = None):
        env = runner.scrub_env(self._env_source)
        if host is not None:
            argv = ssh_argv(host, self._remote_string(d))
            proc_cwd = self.home          # the ssh CLIENT runs on the PC
        else:
            argv = list(d.argv)
            proc_cwd = d.cwd
        self.last_exec = {"argv": list(argv), "cwd": proc_cwd,
                          "timeout": d.timeout, "env": dict(env),
                          "host": host.alias if host else "",
                          "remote": d.command if host else ""}
        t0 = self._now()

        def _note(proc):
            self._proc = proc

        try:
            out = self._runner(list(argv), proc_cwd, env, d.timeout,
                               on_process=_note)
        finally:
            self._proc = None
        dur = self._now() - t0
        stdout, cut1 = runner.cap_stream(runner.redact(out.get("stdout") or ""))
        stderr, cut2 = runner.cap_stream(runner.redact(out.get("stderr") or ""))
        code = out.get("exit_code")
        result = {"exit_code": code, "stdout": stdout, "stderr": stderr,
                  "truncated": bool(cut1 or cut2),
                  "duration_ms": int(dur * 1000), "cwd": d.cwd,
                  "auto": bool(auto)}
        if host is not None:
            result["host"] = host.alias
        if out.get("timed_out"):
            result["timed_out"] = True
            result["note"] = (f"timed out after {d.timeout:g} s — the whole "
                              f"process group was killed")
        if out.get("cancelled"):
            result["cancelled"] = True
            result["note"] = "cancelled by the owner (Stop typing / command)"
        if (host is not None and code == 255 and not out.get("timed_out")
                and not out.get("cancelled")):
            tail = stderr.strip()
            if len(tail) > 300:
                tail = "…" + tail[-300:]
            result["note"] = (f"ssh connection failed (host "
                              f"'{host.alias}')"
                              + (f" — ssh said: {tail}" if tail else ""))
        self._audit("auto" if auto else "approved", d.command, d.cwd,
                    code, dur, alias=host.alias if host else None)
        return result
