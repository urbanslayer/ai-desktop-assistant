"""Remote-host tests for run_command(host=…) (docs/HOMELAB.md Part C).

NEVER a real ssh: the runner is injected (the conftest real-command
guard for riko/commands stays intact). Covers: exact ssh argv (option
names verified against `ssh -G` on OpenSSH 10.6), ssh-target option
injection rejection, unknown host, the refusal set under a host,
remote-home rules (~/$HOME/relative = the REMOTE home, never the PC's),
remote secret paths, the asks-instead-of-auto rules for checks the PC
can't make, the remote docker read verbs, auto_read_only=false,
approval text + token binding, the @<alias> audit line, ssh exit 255,
commands.hosts parsing (bool strings) and the tool description
(aliases only, never addresses).
"""
import json
import os

import pytest

from riko.client_tools import NeedConfirmation, ToolError
from riko.commands import CommandService, command_tools, policy
from riko.commands import runner as rmod
from riko.commands import hosts as hmod
from riko.commands.recipes import DEFAULT_RECIPES, lookup, validate


class FakeRunner:
    def __init__(self, stdout="ok", stderr="", exit_code=0, timed_out=False):
        self.calls = []
        self.result = {"exit_code": exit_code, "stdout": stdout,
                       "stderr": stderr, "timed_out": timed_out,
                       "cancelled": False}

    def __call__(self, argv, cwd, env, timeout, on_process=None):
        self.calls.append({"argv": list(argv), "cwd": cwd, "env": dict(env),
                           "timeout": timeout})
        return dict(self.result)


HOSTS = [
    {"alias": "eve", "ssh": "user@192.0.2.10"},
    {"alias": "nas", "ssh": "nas-box", "port": 2222,
     "identity_file": "/home/user/.ssh/id_ed25519"},
    {"alias": "pve", "ssh": "root@192.0.2.30", "auto_read_only": "off"},
]

# fixed option block (docs/HOMELAB.md Part C; names verified with
# `ssh -G -o <Opt>=<val> 192.0.2.1` on OpenSSH 10.6)
SSH_BASE = ["ssh", "-T",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=8",
            "-o", "ClearAllForwardings=yes",
            "-o", "ForwardAgent=no",
            "-o", "ForwardX11=no",
            "-o", "RequestTTY=no",
            "-o", "PermitLocalCommand=no"]


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    (h / "notes").mkdir(parents=True)
    (h / "notes" / "a.txt").write_text("hello\n")   # exists LOCALLY
    return str(h)


def svc(home, runner_fn=None, cfg=None, log=None, env=None):
    return CommandService(cfg=cfg or {"hosts": HOSTS}, home=home,
                          runner_fn=runner_fn,
                          env=env if env is not None else {"PATH": "/bin"},
                          printer=(log.append if log is not None
                                   else (lambda *a: None)))


def R(cmd, **kw):
    """decide() under host 'eve' (auto_read_only default true)."""
    return policy.decide(cmd, home="/home/user",
                         remote=policy.RemoteTarget(alias="eve"), **kw)


def Roff(cmd, **kw):
    return policy.decide(cmd, home="/home/user",
                         remote=policy.RemoteTarget(alias="pve",
                                                    auto_read_only=False),
                         **kw)


# ── exact ssh argv (no local shell, fixed options) ─────────────
def test_exact_ssh_argv_plain(home):
    r = FakeRunner()
    s = svc(home, r)
    out = s.run(command="df -h", host="eve")
    assert out["auto"] is True and out["host"] == "eve"
    assert r.calls[0]["argv"] == [*SSH_BASE, "user@192.0.2.10", "--",
                                  "df -h"]
    assert r.calls[0]["cwd"] == os.path.expanduser(home)  # ssh client on PC


def test_exact_ssh_argv_port_and_identity(home):
    r = FakeRunner()
    s = svc(home, r)
    s.run(command="uptime", host="nas")
    assert r.calls[0]["argv"] == [
        *SSH_BASE, "-p", "2222", "-i", "/home/user/.ssh/id_ed25519",
        "-o", "IdentitiesOnly=yes", "nas-box", "--", "uptime"]


def test_ssh_argv_builder_matches_runner(home):
    h = hmod.RemoteHost(alias="eve", ssh="user@192.0.2.10")
    assert hmod.ssh_argv(h, "df -h") == [*SSH_BASE, "user@192.0.2.10",
                                         "--", "df -h"]


def test_single_argv_becomes_shlex_join(home):
    r = FakeRunner()
    s = svc(home, r)
    s.run(command="git status", host="eve")   # auto, hardened argv
    remote = r.calls[0]["argv"][-1]
    assert remote == ("git -c core.fsmonitor=false -c core.hooksPath="
                      "/dev/null status")


def test_env_scrub_and_timeout_pass_through(home):
    r = FakeRunner()
    s = svc(home, r, env={"PATH": "/bin", "RIKO_HUB_KEY": "k",
                          "SSH_AUTH_SOCK": "/s"})
    s.run(command="uptime", host="eve", timeout=30)
    assert "RIKO_HUB_KEY" not in r.calls[0]["env"]
    assert "SSH_AUTH_SOCK" not in r.calls[0]["env"]
    assert r.calls[0]["timeout"] == 30.0


# ── ssh target injection rejection + config parsing ────────────
def test_parse_hosts_rejects_injection_and_logs():
    log = []
    got = hmod.parse_hosts([
        {"alias": "-eve", "ssh": "user@192.0.2.10"},     # bad alias
        {"alias": "ok", "ssh": "user@192.0.2.10"},
        {"alias": "dash", "ssh": "-oProxyCommand=x"},    # option injection
        {"alias": "ws", "ssh": "user @192.0.2.10"},      # whitespace
        {"alias": "ctl", "ssh": "user@192.0.2.10\x07"},  # control char
        {"alias": "badport", "ssh": "u@h", "port": "99999"},
        {"alias": "ok", "ssh": "dup@h"},                 # duplicate
        {"alias": "bools", "ssh": "u@h", "auto_read_only": "off"},
        {"alias": "bools2", "ssh": "u@h", "auto_read_only": "on"},
        {"alias": "bools3", "ssh": "u@h", "auto_read_only": True},
        {"alias": "boolbad", "ssh": "u@h", "auto_read_only": "maybe"},
        "junk",
    ], printer=log.append)
    assert sorted(got) == ["bools", "bools2", "bools3", "ok"]
    assert got["bools"].auto_read_only is False       # YAML 'off' string
    assert got["bools2"].auto_read_only is True       # YAML 'on' string
    assert got["bools3"].auto_read_only is True       # real bool
    assert got["ok"].port == 0 and got["ok"].auto_read_only is True
    assert len(log) == 8                              # one line each
    assert any("starts with '-'" in l for l in log)


def test_unknown_host_lists_aliases(home):
    s = svc(home, FakeRunner())
    with pytest.raises(ToolError, match=r"eve, nas, pve"):
        s.run(command="df -h", host="nope")


def test_no_hosts_configured(home):
    s = CommandService(cfg={}, home=home, runner_fn=FakeRunner(), env={})
    with pytest.raises(ToolError, match="none configured"):
        s.run(command="df -h", host="eve")


# ── refusals unchanged under a host ────────────────────────────
@pytest.mark.parametrize("cmd,frag", [
    ("sudo ls", "sudo"),
    ("rm -rf ~", "$HOME"),
    ("rm -rf $HOME", "$HOME"),
    ("rm -rf ~/", "$HOME"),
    ("env X=1 bash -c 'rm -rf ~'", "$HOME"),
    ("ls && sudo df", "sudo"),
    ("systemctl poweroff", "systemctl poweroff"),
    ("systemctl reboot", "systemctl reboot"),
    ("kill -9 Hyprland", "session"),
    ("mkfs.ext4 /dev/sdb1", "formats"),
    ("dd if=/dev/zero of=/dev/sda", "device"),
    ("bash -c 'ls; rm -rf ~'", "$HOME"),
])
def test_refusals_stay_refused_with_host(cmd, frag):
    d = R(cmd)
    assert d.mode == "refuse", f"{cmd}: {d.mode}"
    assert frag in d.reason, f"{cmd}: {d.reason}"
    assert d.remote == "eve"


def test_refusal_with_host_service_audits_alias(home):
    log = []
    r = FakeRunner()
    s = svc(home, r, log=log)
    with pytest.raises(ToolError, match="sudo"):
        s.run(command="sudo df", host="eve", confirmed=True)
    assert r.calls == []
    assert log[0].startswith("[cmd] refused sudo df @eve ")


# ── remote home: never the PC's home ───────────────────────────
def test_tilde_means_remote_home(home):
    d = R("rm -rf ~/notes")            # inside the remote home: not a
    assert d.mode == "ask"             # destroyer, just an ordinary ask
    d2 = R("cat notes/a.txt")          # relative: under the remote home
    assert d2.mode == "ask"            # size unverifiable -> ask
    assert policy.REMOTE_HOME not in ("", None)
    assert "/home/user" not in d.command


def test_pc_home_never_substituted(home):
    # fixture home exists locally; the remote decision runs over '~'
    d = policy.decide("cat notes/a.txt", cwd="notes",
                      home=os.path.expanduser(home),
                      remote=policy.RemoteTarget(alias="eve"))
    assert d.mode == "ask"
    assert d.cwd == os.path.join(policy.REMOTE_HOME, "notes")
    assert str(home) not in (d.cwd + " ".join(d.argv) + d.reason)


def test_home_env_var_remote(home):
    d = R("du -sh $HOME/work")         # $HOME = remote home: allowed path
    assert d.mode == "ask" and "/home/user/work" not in d.reason


# ── checks the PC can't make → ask ─────────────────────────────
def test_remote_cat_of_existing_local_file_asks(home):
    # notes/a.txt exists and is tiny under the LOCAL fixture home, but a
    # remote decision can't stat it: ask.
    d = policy.decide("cat notes/a.txt", home=os.path.expanduser(home),
                      remote=policy.RemoteTarget(alias="eve"))
    assert d.mode == "ask"


@pytest.mark.parametrize("cmd", [
    "cat ~/.ssh/id_ed25519", "cat .env", "cat .env.local",
    "grep x /etc/shadow", "cat ~/.config/riko/config.json",
])
def test_remote_secret_paths_ask(cmd, home):
    d = policy.decide(cmd, home=os.path.expanduser(home),
                      remote=policy.RemoteTarget(alias="eve"))
    assert d.mode == "ask" and d.secret_touch is True


def test_remote_cwd_asks(home):
    d = R("uptime", cwd="/srv/app")
    assert d.mode == "ask" and "cannot be checked" in d.reason


def test_shell_syntax_asks(home):
    d = R("du -h ~ | sort -h")
    assert d.mode == "ask" and d.shell


# ── remote allowlist ───────────────────────────────────────────
@pytest.mark.parametrize("cmd", [
    "uptime", "df -h", "free -h", "ps aux", "lsblk", "uname -a",
    "journalctl --user -n 20", "systemctl status sshd", "systemctl --failed",
    "git status", "git log --oneline",
    "docker ps", "docker ps -a", "docker images",
    "docker logs --tail 100 jellyfin", "docker logs --tail=500 web",
    "docker logs -n 50 web", "docker logs --tail 20 -t web",
    "docker stats --no-stream",
    "docker compose ls", "docker compose ps",
])
def test_remote_auto(cmd):
    d = R(cmd)
    assert d.mode == "auto", f"{cmd}: {d.mode} ({d.reason})"


@pytest.mark.parametrize("cmd", [
    "docker inspect jellyfin", "docker inspect -f {{.State.Running}} web",
    "docker container inspect jellyfin", "docker image inspect nginx",
    "docker volume inspect data", "docker network inspect bridge",
])
def test_remote_docker_inspect_asks_env_leak(cmd):
    # inspect prints Config.Env: plain passwords/tokens the redactor
    # cannot recognize would reach the model unasked.
    d = R(cmd)
    assert d.mode == "ask", f"{cmd}: {d.mode} ({d.reason})"
    assert "environment" in d.reason and "tokens" in d.reason


def test_remote_compose_config_asks():
    d = R("docker compose config")
    assert d.mode == "ask" and "resolved environment" in d.reason
    assert R("docker compose -f app.yaml config").mode == "ask"


def test_remote_secret_verbs_ask_even_under_extra_auto():
    d = R("docker inspect jellyfin", extra_auto=["docker inspect"])
    assert d.mode == "ask" and "environment" in d.reason
    d = R("docker compose config", extra_auto=["docker compose"])
    assert d.mode == "ask"


@pytest.mark.parametrize("cmd", [
    "docker restart jellyfin", "docker start jellyfin", "docker stop web",
    "docker logs jellyfin", "docker logs -f jellyfin",
    "docker logs --follow jellyfin",
    "docker logs --tail 5000 web", "docker stats",
    "systemctl restart nginx", "systemctl stop docker",
    "echo hi", "touch new", "cat notes/a.txt",
])
def test_remote_asks(cmd):
    d = R(cmd)
    assert d.mode == "ask", f"{cmd}: {d.mode}"


def test_auto_read_only_false_everything_asks():
    for cmd in ("uptime", "df -h", "docker ps", "ls"):
        d = Roff(cmd)
        assert d.mode == "ask", cmd
        assert "auto_read_only" in d.reason


def test_owner_extra_auto_applies_to_host():
    d = R("cowsay hi", extra_auto=["cowsay"])
    assert d.mode == "auto"


# ── approval: bubble text, token binding, execution ────────────
def test_approval_shows_alias_and_exact_command(home):
    s = svc(home, FakeRunner())
    with pytest.raises(NeedConfirmation) as ei:
        s.run(command="echo hi", host="eve")
    reason = ei.value.reason
    assert "eve" in reason and "echo hi" in reason
    assert reason.startswith("run command:")
    p = ei.value.params
    assert p["host"] == "eve"
    out = s.run(confirmed=True, **p)
    assert out["auto"] is False and out["host"] == "eve"


def test_token_bound_to_host(home):
    s = svc(home, FakeRunner())
    with pytest.raises(NeedConfirmation) as ei:
        s.run(command="echo hi", host="eve")
    p = ei.value.params
    with pytest.raises(NeedConfirmation):          # same token, other host
        s.run(confirmed=True, **{**p, "host": "nas"})
    with pytest.raises(NeedConfirmation):          # same token, no host
        s.run(confirmed=True, **{**p, "host": ""})


def test_shell_command_executes_exact_string(home):
    r = FakeRunner()
    s = svc(home, r)
    with pytest.raises(NeedConfirmation) as ei:
        s.run(command="du -h ~ | sort -h", host="eve")
    assert "du -h ~ | sort -h" in ei.value.reason
    assert "on host 'eve'" in ei.value.reason
    out = s.run(confirmed=True, **ei.value.params)
    assert out["exit_code"] == 0
    assert r.calls[-1]["argv"][-1] == "du -h ~ | sort -h"
    assert r.calls[-1]["argv"][:2] == ["ssh", "-T"]


def test_cwd_approval_shows_remote_cd_form(home):
    r = FakeRunner()
    s = svc(home, r)
    with pytest.raises(NeedConfirmation) as ei:
        s.run(command="uptime", host="eve", cwd="~/my proj")
    assert "cd -- ~/'my proj' && uptime" in ei.value.reason
    s.run(confirmed=True, **ei.value.params)
    assert r.calls[-1]["argv"][-1] == "cd -- ~/'my proj' && uptime"


def test_default_remote_home_no_cd_prefix(home):
    r = FakeRunner()
    s = svc(home, r)
    with pytest.raises(NeedConfirmation) as ei:
        s.run(command="echo hi", host="eve")
    assert "remote home" in ei.value.reason
    s.run(confirmed=True, **ei.value.params)
    assert r.calls[-1]["argv"][-1] == "echo hi"


def test_audit_line_has_alias(home):
    log = []
    s = svc(home, FakeRunner(stdout="x"), log=log)
    s.run(command="df -h", host="eve")
    assert log[0].startswith("[cmd] auto df -h @eve (~) exit=0")
    with pytest.raises(NeedConfirmation) as ei:
        s.run(command="echo hi", host="eve")
    s.run(confirmed=True, **ei.value.params)
    assert log[1].startswith("[cmd] approved echo hi @eve (~)")


# ── ssh failure reporting (exit 255) ───────────────────────────
def test_exit_255_reports_connection_failure(home):
    r = FakeRunner(exit_code=255,
                   stderr="ssh: connect to host 192.0.2.10 port 22: "
                          "Connection timed out")
    s = svc(home, r)
    out = s.run(command="uptime", host="eve")
    assert out["exit_code"] == 255
    assert "ssh connection failed" in out["note"]
    assert "Connection timed out" in out["note"]


def test_exit_255_without_host_no_note(home):
    r = FakeRunner(exit_code=255, stderr="weird")
    s = svc(home, r, cfg={})
    out = s.run(command="whoami")           # auto-run on the PC
    assert "note" not in out


def test_exit_255_timeout_keeps_timeout_note(home):
    r = FakeRunner(exit_code=255, timed_out=True)
    s = svc(home, r)
    out = s.run(command="uptime", host="eve")
    assert out["timed_out"] is True and "timed out" in out["note"]


# ── tool schema: aliases only, never addresses ─────────────────
def test_tool_description_lists_aliases_only(home):
    s = svc(home, FakeRunner())
    specs = command_tools(hosts=s.hosts)
    run_cmd = next(t for t in specs if t["name"] == "run_command")
    blob = json.dumps(run_cmd)
    assert "eve" in blob and "nas" in blob and "pve" in blob
    assert run_cmd["parameters"]["properties"]["host"]["enum"] == \
        ["eve", "nas", "pve"]
    assert "192.0.2" not in blob                    # no addresses
    assert "user@" not in blob and "root@" not in blob
    assert "/home/user" not in blob                 # no identity paths


def test_tool_description_no_hosts_configured(home):
    s = CommandService(cfg={}, home=home, runner_fn=FakeRunner(), env={})
    specs = command_tools(hosts=s.hosts)
    run_cmd = next(t for t in specs if t["name"] == "run_command")
    assert "no hosts are configured" in \
        json.dumps(run_cmd["parameters"]["properties"]["host"])
    assert "enum" not in run_cmd["parameters"]["properties"]["host"]


# ── host-aware recipes ─────────────────────────────────────────
def test_host_recipes_are_honest():
    assert validate() == []                          # honesty rule holds


def test_lying_host_recipe_flagged():
    problems = validate([{"ask": "restart x on eve",
                          "command": "docker restart x", "host": "eve"}])
    assert len(problems) == 1 and "not auto-run on a host" in problems[0]


@pytest.mark.parametrize("phrasing,command", [
    ("is eve up", "uptime"),
    ("how loaded is eve", "uptime"),
    ("disk space on nas", "df -h"),
    ("what containers are running on eve", "docker ps"),
    ("restart the jellyfin container on eve", "docker restart <name>"),
])
def test_host_recipe_lookup(phrasing, command):
    hits = lookup(phrasing, [dict(r) for r in DEFAULT_RECIPES])
    assert hits, phrasing
    # the recipe must surface in the top matches, in its host-aware form
    # (a local recipe with the same command can tie on score: 'disk
    # space on eve' also matches "space on every real disk")
    top = hits[:2]
    assert any(h["command"] == command for h in top), \
        f"{phrasing!r} -> {[h['command'] for h in top]}"
    assert any(h.get("host") == "<host>" and h["command"] == command
               for h in hits)


def test_no_host_local_recipes_unchanged(home):
    """Without host= the PC path is exactly today's (spot check)."""
    r = FakeRunner()
    s = svc(home, r)
    out = s.run(command="df -h")
    assert out["auto"] is True and r.calls[0]["argv"] == ["df", "-h"]
    assert "host" not in out


def test_result_cwd_is_the_remote_path(home):
    r = FakeRunner()
    s = svc(home, r)
    out = s.run(command="uptime", host="eve")
    assert out["cwd"] == policy.REMOTE_HOME


def test_runner_guard_still_blocks_real_ssh():
    assert "RIKO_COMMANDS_ALLOW_REAL" not in os.environ
    with pytest.raises(RuntimeError, match="must not run real commands"):
        rmod.run_argv(["ssh", "eve", "--", "uptime"], "/tmp", {}, 5)
