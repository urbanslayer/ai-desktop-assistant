#!/usr/bin/env python3
"""TF9 container check — brokered standard-protocol egress against REAL
services in containers (docs/TOOL_FORGE.md "TF9 notes").

Brings up the forge compose stack PLUS greenmail (IMAP+SMTP),
linuxserver/openssh-server and dperson/samba on the same scratch network,
with RIKO_FORGE_ALLOW_FAKE=1 RIKO_FORGE_FAKE_BACKENDS=1 (scripted cloud),
then proves end to end:

  imap  propose -> assessed -> approve(option) -> scripted build ->
        secrets -> deploy -> MCP tools/call returns the seeded greenmail mail
  smtp  same flow; send to the endpoint's allowed recipient succeeds,
        send to a NON-allowed recipient is refused by the broker allowlist
  ssh   same flow; host key pinned at deploy; SWAPPED host key refused;
        command off the endpoint's allowlist refused;
        re-build + re-deploy re-pins and works; settings gate proven
        (deploy 409 until owner sets SSH_HOST)
  smb   list + read of a share file through the broker
  bad   endpoint at 169.254.169.254 / at forge-api itself: the feasibility
        assessment drops the illegal option -> proposal assess_failed
  jail  runner container still has NO network (direct connects fail; only
        forge-api is reachable)

Run under the heavy lock from the repo root:
    flock ~/.hermes/cache/scratch/riko-heavy.lock \
      python3 forge/checks/tf9_container_check.py
Stdlib only. Never prints secret values. Exit 0 = ALL PASS.
"""
from __future__ import annotations

import importlib.util
import json
import os
import smtplib
import subprocess
import sys
import time
import urllib.request
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]

_spec = importlib.util.spec_from_file_location(
    "forge_probe", REPO / "scripts" / "forge_cross_system_probe.py")
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

PROJECT = "tf9chk"
API_PORT = os.environ.get("TF9_API_PORT", "18006")
SEED_SMTP = "18025"
BASE = f"http://127.0.0.1:{API_PORT}"
COMPOSE_FILES = ["-f", "forge/compose.yaml", "-f",
                 "forge/checks/compose.tf9.yaml"]

# fake credentials, built by concatenation (public-repo rule)
MAIL_USER = "forge" + "@mail.local"
MAIL_PW = "tf9" + "mail" + "Pass7"
SSH_USER = "forge" + "ssh"
SSH_PW = "tf9" + "ssh" + "Pass7"
SMB_USER = "forge" + "smb"
SMB_PW = "tf9" + "smb" + "Pass7"
MAIL_ALLOWED = "owner" + "@mail.local"   # the TF9SMTP endpoint allowlist
SHARE_DIR = HERE / "tf9share"
SMB_MARKER = "tf9-smb-marker-42"
MAIL_SUBJECT = "tf9 hello mail"

FAILS: list = []


def step(name, ok, detail=""):
    shown = (detail or "")
    for v in (MAIL_PW, SSH_PW, SMB_PW):
        shown = shown.replace(v, "<pw>")
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {shown}" if shown else ""), flush=True)
    if not ok:
        FAILS.append(name)


def key():
    env = REPO / "forge" / ".env"
    for line in env.read_text().splitlines():
        if line.startswith("RIKO_FORGE_KEY="):
            v = line.split("=", 1)[1].strip()
            if v:
                return v
    raise SystemExit("forge/.env RIKO_FORGE_KEY required")


def compose(*args, check=True, env_extra=None):
    env = dict(os.environ)
    env.update({"RIKO_FORGE_HOST_PORT": API_PORT,
                "RIKO_FORGE_ALLOW_FAKE": "1",
                "RIKO_FORGE_FAKE_BACKENDS": "1",
                "TF9_MAIL_USER": MAIL_USER, "TF9_MAIL_PW": MAIL_PW,
                "TF9_SSH_USER": SSH_USER, "TF9_SSH_PW": SSH_PW,
                "TF9_SMB_USER": SMB_USER, "TF9_SMB_PW": SMB_PW,
                "TF9_SHARE_DIR": str(SHARE_DIR),
                "TF9_SEED_SMTP_PORT": SEED_SMTP})
    env.update(env_extra or {})
    r = subprocess.run(["docker", "compose", "-p", PROJECT, *COMPOSE_FILES,
                        *args], cwd=REPO, env=env, capture_output=True,
                       text=True, timeout=900)
    if check and r.returncode != 0:
        print(r.stdout[-2000:] + r.stderr[-2000:], file=sys.stderr)
        raise SystemExit(f"compose {' '.join(args)} failed rc={r.returncode}")
    return r


def req(path, method="GET", body=None, timeout=60):
    try:
        return probe.req(BASE, path, KEY, method, body, timeout=timeout)
    except Exception as exc:              # connection refused etc.
        return 0, {"error": type(exc).__name__}, {}


def wait_proposal(pid, states, timeout=240):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st, b, _ = req(f"/proposals/{pid}")
        if st == 200 and b.get("state") in states:
            return b
        if st == 200 and b.get("state") in ("failed", "rejected"):
            return b
        time.sleep(1.0)
    return None


def wait_build(bid, want, timeout=420):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st, b, _ = req(f"/builds/{bid}")
        if st == 200 and b.get("state") == want:
            return b
        if st == 200 and b.get("state") == "failed":
            return b
        time.sleep(2.0)
    return None


def approve_build_deploy(need, want_state="awaiting_owner"):
    st, b, _ = req("/proposals", "POST", {"need": need,
                                          "examples": [],
                                          "existing_tool_names": []})
    if st != 201:
        return None, f"propose HTTP {st} {b}"
    pid = b["id"]
    p = wait_proposal(pid, ("assessed",))
    if not p or p.get("state") != "assessed":
        return None, f"proposal {pid} not assessed: {p and p.get('state')}"
    a = p.get("assessment") or {}
    if a.get("verdict") != "feasible" or not a.get("options"):
        return None, f"assessment not feasible: {a.get('verdict')}"
    st, _, _ = req(f"/proposals/{pid}/approve", "POST",
                   {"option": a["options"][0]["id"]})
    if st not in (200, 202):
        return None, f"approve HTTP {st}"
    p = wait_proposal(pid, ("approved", "planning"), timeout=30) or {}
    bid = p.get("build_id")
    if not bid:
        p2 = wait_proposal(pid, ("planning", "implementing",
                                 "awaiting_owner", "live"), timeout=120)
        bid = (p2 or {}).get("build_id")
    if not bid:
        return None, "no build id after approve"
    bld = wait_build(bid, want_state)
    if not bld or bld.get("state") != want_state:
        why = f"build {bid} not {want_state}: {bld and bld.get('state')}"
        if bld and bld.get("error"):
            why += f" — {str(bld['error'])[:240]}"
        return None, why
    return (pid, bid), "ok"


def mcp_call(mcp, name, arguments):
    res = mcp.rpc("tools/call", {"name": name, "arguments": arguments})
    text = "".join(c.get("text", "") for c in res.get("content", []))
    return res, text


def seed_mail():
    msg = EmailMessage()
    msg["From"] = "sender@example.com"
    msg["To"] = MAIL_USER
    msg["Subject"] = MAIL_SUBJECT
    msg.set_content("body from the tf9 check")
    for _ in range(30):
        try:
            with smtplib.SMTP("127.0.0.1", int(SEED_SMTP), timeout=10) as s:
                try:
                    s.login(MAIL_USER, MAIL_PW)
                except smtplib.SMTPNotSupportedError:
                    pass
                s.send_message(msg)
            return True
        except OSError:
            time.sleep(2)
    return False


def main():
    global KEY
    KEY = key()
    SHARE_DIR.mkdir(exist_ok=True)
    try:
        (SHARE_DIR / "notes.txt").write_text(SMB_MARKER + "\n")
    except PermissionError:
        # dockerd owns the dir if a stray compose up recreated it — try a
        # clean re-make, else stop with actionable advice
        import shutil
        shutil.rmtree(SHARE_DIR, ignore_errors=True)
        try:
            SHARE_DIR.mkdir(exist_ok=True)
            (SHARE_DIR / "notes.txt").write_text(SMB_MARKER + "\n")
        except PermissionError:
            sys.exit(f"forge/checks/tf9share is root-owned and not "
                     f"replaceable — run: sudo rm -rf {SHARE_DIR} && retry")

    print(f"== TF9 container check ({PROJECT} @ {BASE}) ==")
    compose("down", "-v", "--remove-orphans", check=False)
    compose("up", "-d", "--build")
    try:
        for _ in range(120):
            st, b, _ = req("/health", timeout=5)
            if st == 200:
                break
            time.sleep(2)
        else:
            raise SystemExit("forge-api never became healthy")
        step("stack up + health", True)

        # this check runs 5 scripted builds + 7 assessments in one UTC day;
        # raise the caps so we exercise the FLOW, not the default quotas
        st, _, _ = req("/config", "PUT", {"caps": {"builds_per_day": 8,
                                                   "open_proposals": 4,
                                                   "assessments_per_day": 20}})
        step("caps raised for the check run", st == 200, f"HTTP {st}")

        step("seed greenmail mail", seed_mail())

        # ---- IMAP tool ------------------------------------------------
        r, why = approve_build_deploy(
            "TF9IMAP what is the latest subject in my fake mailbox?")
        if not r:
            step("imap propose/assess/approve/build", False, why)
        else:
            pid, bid = r
            step("imap propose -> assessed -> approve -> build", True)
            st, b, _ = req("/proposals/" + pid)
            eps = ((b.get("assessment") or {}).get("options") or [{}])[0] \
                .get("endpoints") or []
            step("imap assessment carries imap endpoint",
                 bool(eps) and eps[0].get("proto") == "imap"
                 and eps[0].get("port") == 3143)
            st, _, _ = req(f"/builds/{bid}/deploy", "POST", {})
            step("imap deploy refused while secrets missing", st == 409)
            st, _, _ = req(f"/builds/{bid}/secrets", "PUT",
                           {"IMAP_USER": MAIL_USER, "IMAP_PASS": MAIL_PW})
            ok = st == 200
            if ok:
                st, b, _ = req(f"/builds/{bid}/deploy", "POST", {})
                ok = st == 200
            step("imap secrets + deploy", ok, f"HTTP {st}")
            mcp = probe.Mcp(BASE, KEY)
            mcp.init()
            try:
                res, text = mcp_call(mcp, "mail_latest", {})
                ok = ("SUBJ:" + MAIL_SUBJECT) in text and MAIL_PW not in text
                step("imap MCP tools/call returns greenmail mail", ok, text)
            except Exception as exc:
                step("imap MCP tools/call returns greenmail mail", False,
                     str(exc))

        # ---- SMTP tool ------------------------------------------------
        r, why = approve_build_deploy("TF9SMTP send a note to the owner")
        if not r:
            step("smtp propose/build", False, why)
        else:
            pid, bid = r
            step("smtp propose -> assessed -> approve -> build", True)
            st, _, _ = req(f"/builds/{bid}/secrets", "PUT",
                           {"SMTP_USER": MAIL_USER, "SMTP_PASS": MAIL_PW})
            st, b, _ = req(f"/builds/{bid}/deploy", "POST", {})
            step("smtp secrets + deploy (write endpoint)", st == 200,
                 "" if st == 200 else str(b))
            mcp = probe.Mcp(BASE, KEY)
            mcp.init()
            try:
                res, text = mcp_call(mcp, "mail_send", {"to": MAIL_ALLOWED})
                ok = "SENT:" in text and not res.get("isError")
                step("smtp send to allowed recipient", ok, text[:80])
            except Exception as exc:
                step("smtp send to allowed recipient", False, str(exc)[:120])
            try:
                res, text = mcp_call(mcp, "mail_send",
                                     {"to": "stranger@mail.local"})
                ok = res.get("isError") and "allowlist" in text.lower()
                step("smtp send to non-allowed recipient refused", ok,
                     text[:120])
            except Exception as exc:
                step("smtp send to non-allowed recipient refused",
                     "allowlist" in str(exc).lower(), str(exc)[:120])

        # ---- SSH tool -------------------------------------------------
        r, why = approve_build_deploy("TF9SSH run uptime on my server box")
        if not r:
            step("ssh propose/build", False, why)
        else:
            pid, bid = r
            step("ssh propose -> assessed -> approve -> build", True)
            st, _, _ = req(f"/builds/{bid}/secrets", "PUT",
                           {"SSH_USER": SSH_USER, "SSH_PASS": SSH_PW})
            st, _, _ = req(f"/builds/{bid}/deploy", "POST", {})
            ok = st == 409
            detail = ""
            if ok:
                _, b, _ = req(f"/builds/{bid}/deploy", "POST", {})
                detail = str(b.get("missing"))
                ok = "SSH_HOST" in detail
            step("ssh deploy blocked until SSH_HOST setting set", ok, detail)
            st, _, _ = req(f"/builds/{bid}/settings", "PUT",
                           {"SSH_HOST": "openssh"})
            if st == 200:
                st, b, _ = req(f"/builds/{bid}/deploy", "POST", {})
            step("ssh settings + deploy (host key pinned)", st == 200,
                 f"HTTP {st}")
            mcp = probe.Mcp(BASE, KEY)
            mcp.init()
            try:
                res, text = mcp_call(mcp, "box_uptime", {"cmd": "uptime"})
                ok = "load average" in text
                step("ssh MCP tools/call runs uptime", ok, text[:80])
            except Exception as exc:
                step("ssh MCP tools/call runs uptime", False, str(exc))
            # command allowlist: 'id' is not a prefix of the endpoint's list
            try:
                res, text = mcp_call(mcp, "box_uptime", {"cmd": "id"})
                ok = res.get("isError") and "allowlist" in text.lower()
                step("ssh command off the allowlist refused", ok, text[:120])
            except Exception as exc:
                step("ssh command off the allowlist refused",
                     "allowlist" in str(exc).lower(), str(exc)[:120])
            # swap the host key. NOTE: this image does NOT regenerate
            # /config/ssh_host_keys on restart, and the keys are NOT under
            # /config/ssh — we must REPLACE the key files with fresh ones.
            rot = compose("exec", "-T", "openssh", "bash", "-c",
                          "rm -f /config/ssh_host_keys/ssh_host_* && "
                          "ssh-keygen -q -t ed25519 -N '' "
                          "-f /config/ssh_host_keys/ssh_host_ed25519_key "
                          "&& chown -R 1000:1000 /config/ssh_host_keys "
                          "&& echo KEY-ROTATED", check=False)
            step("openssh host key replaced on disk",
                 "KEY-ROTATED" in rot.stdout,
                 (rot.stdout + rot.stderr).strip()[:120])
            compose("restart", "-t", "5", "openssh", check=False)
            time.sleep(15)
            ok, shown = False, ""
            for _ in range(4):  # tolerate sshd warm-up
                mcp = probe.Mcp(BASE, KEY)
                mcp.init()
                try:
                    res, text = mcp_call(mcp, "box_uptime", {"cmd": "uptime"})
                    ok = bool(res.get("isError")) \
                        and "mismatch" in text.lower()
                    shown = text[:120]
                except Exception as exc:
                    ok = "mismatch" in str(exc).lower()
                    shown = str(exc)[:120]
                if ok:
                    break
                time.sleep(10)
            step("swapped ssh host key refused", ok, shown)
            # fresh build + deploy re-pins TOFU-style
            r2, why2 = approve_build_deploy(
                "TF9SSH re-pin after the key rotation please")
            if not r2:
                step("ssh re-deploy re-pins", False, why2)
            else:
                pid2, bid2 = r2
                req(f"/builds/{bid2}/secrets", "PUT",
                    {"SSH_USER": SSH_USER, "SSH_PASS": SSH_PW})
                st, b, _ = req(f"/builds/{bid2}/deploy", "POST", {})
                ok = st == 200
                if ok:
                    mcp = probe.Mcp(BASE, KEY)
                    mcp.init()
                    try:
                        _, text = mcp_call(mcp, "box_uptime",
                                           {"cmd": "uptime"})
                        ok = "load average" in text
                    except Exception as exc:
                        ok, text = False, str(exc)
                step("ssh re-deploy re-pins and works", ok)

        # ---- SMB tool -------------------------------------------------
        r, why = approve_build_deploy("TF9SMB read notes.txt off my file share")
        if not r:
            step("smb propose/build", False, why)
        else:
            pid, bid = r
            step("smb propose -> assessed -> approve -> build", True)
            req(f"/builds/{bid}/secrets", "PUT",
                {"SMB_USER": SMB_USER, "SMB_PASS": SMB_PW})
            st, b, _ = req(f"/builds/{bid}/deploy", "POST", {})
            step("smb secrets + deploy", st == 200,
                 "" if st == 200 else str(b))
            mcp = probe.Mcp(BASE, KEY)
            mcp.init()
            try:
                res, text = mcp_call(mcp, "share_peek", {})
                ok = SMB_MARKER in text
                step("smb list+read returns file content", ok, text[:80])
            except Exception as exc:
                step("smb list+read returns file content", False, str(exc))

        # ---- illegal endpoints refused at assess -----------------------
        for marker, host in (("TF9BAD", "169.254.169.254 (metadata)"),
                             ("TF9SELF", "forge-api (own network)")):
            st, b, _ = req("/proposals", "POST", {"need": marker + " tool"})
            if st != 201:
                step(f"{marker} proposal accepted", False, f"HTTP {st}")
                continue
            p = wait_proposal(b["id"], ("assess_failed",), timeout=180)
            ok = bool(p) and p.get("state") == "assess_failed"
            err = (p or {}).get("error") or ""
            step(f"endpoint at {host} refused (assess_failed)",
                 ok and "illegal" in err.lower(), err[:120])

        # ---- runner isolation -------------------------------------------
        jail = compose("exec", "-T", "forge-runner", "python3", "-c",
                       "import urllib.request\n"
                       "try:\n"
                       "    urllib.request.urlopen('http://greenmail:3143',"
                       " timeout=4)\n"
                       "    print('LEAK')\n"
                       "except Exception as e:\n"
                       "    print('BLOCKED', type(e).__name__)\n",
                       check=False)
        out = jail.stdout.strip()
        step("runner cannot reach greenmail directly",
             "BLOCKED" in out and "LEAK" not in out, out)
        jail = compose("exec", "-T", "forge-runner", "python3", "-c",
                       "import urllib.request\n"
                       "try:\n"
                       "    urllib.request.urlopen('http://1.1.1.1',"
                       " timeout=4)\n"
                       "    print('LEAK')\n"
                       "except Exception as e:\n"
                       "    print('BLOCKED', type(e).__name__)\n",
                       check=False)
        out = jail.stdout.strip()
        step("runner has no internet route", "BLOCKED" in out
             and "LEAK" not in out, out)
        jail = compose("exec", "-T", "forge-runner", "python3", "-c",
                       "import urllib.request\n"
                       "print(urllib.request.urlopen("
                       "'http://forge-api:8006/health',"
                       " timeout=5).status)", check=False)
        step("runner still reaches forge-api only", "200" in jail.stdout,
             jail.stdout.strip())
    finally:
        compose("down", "-v", "--remove-orphans", check=False)
        import shutil
        shutil.rmtree(SHARE_DIR, ignore_errors=True)
        ps = subprocess.run(["docker", "ps", "-a", "--format",
                             "{{.Names}}"], capture_output=True, text=True)
        left = [n for n in ps.stdout.split() if n.startswith(PROJECT)]
        vl = subprocess.run(["docker", "volume", "ls", "--format",
                             "{{.Name}}"], capture_output=True, text=True)
        vleft = [v for v in vl.stdout.split() if v.startswith(PROJECT)]
        nl = subprocess.run(["docker", "network", "ls", "--format",
                             "{{.Name}}"], capture_output=True, text=True)
        nleft = [n for n in nl.stdout.split() if n.startswith(PROJECT)]
        step("no leftovers after down -v",
             not left and not vleft and not nleft,
             f"containers={left} volumes={vleft} networks={nleft}")

    print("ALL PASS" if not FAILS else f"FAILURES: {FAILS}")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
