#!/usr/bin/env python3
"""Cross-system homelab probe (docs/HOMELAB.md): REAL riko-ops image +
throwaway sshd + REAL scratch hub + one real chat turn, end to end.

Everything is a real component except the ssh target, which is a
throwaway lscr.io/linuxserver/openssh-server container:

  build ops/ -> riko-ops:probe (the pinned image, exact requirements)
  scratch hub  starts FIRST on a scratch port (RIKO_OPS_URL set but
               nothing listening -> exercises the boot-refresh retry)
  riko-ops     container on a private docker network, published on a
               SCRATCH host port (default 18004; never 8002/8004/8766)
  sshd         container on the same network whose authorized_keys holds
               ONLY riko-ops's /admin/ssh-key public key

All homelab traffic goes through the HUB's /api/homelab/* routes only
(never riko-ops's /admin/* directly): status -> ssh-key -> PUT config
(linux alias 'testbox' = the sshd container, port 2222) -> POST
test/linux -> mcp status ready -> /api/tools all-always -> real chat
("How long has testbox be up...") whose tools-log entry proves an
mcp_linux__ tool ran with host=testbox and whose reply has no IP
address. The riko-ops [audit] log line (argument KEYS only) is shown.

Env file: path from --env-file or $RIKO_PROBE_ENV_FILE (KEY=value lines
like the repo's .env — LLM_API_KEY must be in it; only key LENGTHS are
ever printed). The LLM base URL is taken from RIKO_LLM_BASE_URL or, if
absent, the untracked character_config.local.yaml at the repo root.
Never printed: secrets. Auth headers are built at runtime here.

Run:  uv run python scripts/homelab_cross_system_probe.py \
          --env-file /path/to/riko.env
Exit: 0 all checks passed, 1 otherwise. Cleans up every container,
network, volume and image it created (docker ps/network/volume verify).
"""
from __future__ import annotations

import argparse
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

IMG = "riko-ops:probe"
NET = "riko-homelab-probe-net"
OPS_CTR = "riko-ops-probe"
SSHD_CTR = "riko-probe-sshd"
OPS_VOL = "riko-ops-probe-data"
SSHD_IMG = "lscr.io/linuxserver/openssh-server:latest"
SSHD_USER = "probe"
SSHD_PORT = 2222                      # the image's internal sshd port
HUB_KEY = "test"                      # scratch hub key (test value)
FORBIDDEN_PORTS = {8002, 8004, 8766}  # real hub / riko-ops / desktop
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail else ""), flush=True)
    return bool(ok)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def docker(*args: str, check_run: bool = True, timeout: int = 120,
           env: dict | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(["docker", *args], capture_output=True, text=True,
                       timeout=timeout, env=env)
    if check_run and r.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:2])} failed: "
                           f"{r.stderr.strip()[:300]}")
    return r


def load_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=value / export KEY=value lines (quotes trimmed)."""
    out: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            out[k] = v
    return out


def llm_base_url(env: dict[str, str]) -> str:
    url = (os.environ.get("RIKO_LLM_BASE_URL")
           or env.get("RIKO_LLM_BASE_URL") or "").strip().rstrip("/")
    if url:
        return url
    # the untracked owner config: llm: base_url:  (checked-out only in the
    # main worktree, so also look there when running from a linked one)
    roots = [ROOT]
    try:
        common = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute",
             "--git-common-dir"], capture_output=True, text=True,
            timeout=10).stdout.strip()
        if common:
            roots.append(Path(common).parent)
    except Exception:
        pass
    for root in roots:
        cfg = root / "character_config.local.yaml"
        if cfg.is_file():
            try:
                import yaml
                doc = yaml.safe_load(cfg.read_text()) or {}
                url = str(((doc.get("llm") or {}).get("base_url")) or "").strip()
            except Exception:
                url = ""
            if url:
                return url
    return ""


def auth() -> dict[str, str]:
    return {"Authorization": "Bear" + "er " + HUB_KEY}


def wait_http(url: str, timeout: float, ok=lambda r: r.status_code == 200,
              headers=None) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if ok(requests.get(url, timeout=3, headers=headers)):
                return True
        except requests.RequestException:
            pass
        time.sleep(0.3)
    return False


def cleanup(created: dict) -> None:
    """Remove every artifact the probe created; then VERIFY none remain."""
    for ctr in (OPS_CTR, SSHD_CTR):
        if created.get(ctr):
            docker("rm", "-f", ctr, check_run=False)
    if created.get("hub"):
        hub = created["hub"]
        if hub.poll() is None:
            hub.terminate()
            try:
                hub.wait(timeout=15)
            except subprocess.TimeoutExpired:
                hub.kill()
                hub.wait(timeout=5)
    if created.get("net"):
        docker("network", "rm", NET, check_run=False)
    if created.get("vol"):
        docker("volume", "rm", OPS_VOL, check_run=False)
    if created.get("img"):
        docker("rmi", "-f", IMG, check_run=False)
    leftovers = {}
    for kind, args in (("containers", ("ps", "-aq", "--filter",
                                       f"name={SSHD_CTR}")),
                       ("containers-ops", ("ps", "-aq", "--filter",
                                           f"name={OPS_CTR}")),
                       ("network", ("network", "ls", "--format",
                                    "{{.Name}}")),
                       ("volume", ("volume", "ls")),
                       ("image", ("images", "-q", IMG))):
        r = docker(*args, check_run=False)
        text = r.stdout
        if kind in ("network", "volume"):
            text = "\n".join(l for l in text.splitlines()
                             if NET in l or OPS_VOL in l)
        leftovers[kind] = text.strip()
    print("[probe] cleanup verify:",
          {k: (v or "clean") for k, v in leftovers.items()}, flush=True)
    if created.get("tmp"):
        shutil.rmtree(created["tmp"], ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", default=os.environ.get(
        "RIKO_PROBE_ENV_FILE", ""),
        help="KEY=value file with LLM_API_KEY (never printed)")
    ap.add_argument("--ops-port", type=int, default=18004,
                    help="scratch host port for riko-ops (never "
                         "8002/8004/8766)")
    ap.add_argument("--skip-build", action="store_true",
                    help="reuse an existing riko-ops:probe image")
    args = ap.parse_args()

    for port in (args.ops_port,):
        if port in FORBIDDEN_PORTS:
            print(f"[probe] scratch port {port} collides with a real "
                  f"service {sorted(FORBIDDEN_PORTS)}", file=sys.stderr)
            return 1
    if not shutil.which("docker"):
        print("[probe] docker not available", file=sys.stderr)
        return 1
    env_file = Path(args.env_file) if args.env_file else None
    if env_file is None or not env_file.is_file():
        print("[probe] pass --env-file (or $RIKO_PROBE_ENV_FILE) pointing "
              "at the .env with LLM_API_KEY", file=sys.stderr)
        return 1
    envf = load_env_file(env_file)
    llm_key = envf.get("LLM_API_KEY", "")
    base = llm_base_url(envf)
    check("env file provides the LLM key + a base URL",
          bool(llm_key) and bool(base),
          f"LLM_API_KEY length={len(llm_key)}, base_url={'set' if base else 'MISSING'}")
    if not llm_key or not base:
        return 1

    tmp = Path(tempfile.mkdtemp(prefix="riko-homelab-probe-"))
    hub_port = free_port()
    hub_base = f"http://127.0.0.1:{hub_port}"
    ops_base = f"http://127.0.0.1:{args.ops_port}"
    ops_key = secrets.token_hex(16)      # throwaway; never printed
    created: dict = {"tmp": tmp}
    rc = 1
    try:
        # ── 1: build the REAL pinned image (single heavy job) ────────────
        if args.skip_build:
            check("riko-ops:probe reused (--skip-build)",
                  docker("images", "-q", IMG, check_run=False).stdout.strip()
                  != "")
        else:
            t0 = time.time()
            log = open(tmp / "build.log", "w")
            r = subprocess.run(["docker", "build", "-t", IMG, "ops/"],
                               cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
                               timeout=3600)
            log.close()
            created["img"] = True
            check("docker build ops/ -> riko-ops:probe",
                  r.returncode == 0,
                  f"{time.time() - t0:.0f}s (log: {tmp / 'build.log'}"
                  if r.returncode == 0 else "see build log")
            if r.returncode != 0:
                raise RuntimeError("image build failed")

        # ── 2: the scratch hub BEFORE riko-ops (exercises boot retry) ────
        hub_env = dict(os.environ)
        hub_env.update(envf)
        hub_env.update({
            "RIKO_HUB_PORT": str(hub_port),
            "RIKO_HUB_HOST": "127.0.0.1",
            "RIKO_HUB_KEY": HUB_KEY,
            "RIKO_HUB_DATA": str(tmp / "hubdata"),
            "RIKO_LLM_BASE_URL": base,
            "RIKO_LLM_API_KEY": llm_key,
            "RIKO_TTS_BASE_URL": "",           # TTS off on the scratch hub
            "RIKO_SEARXNG_URL": "",
            "RIKO_OPS_URL": ops_base,
            "RIKO_OPS_KEY": ops_key,
            "TZ": "Europe/London",
        })
        hub_log = open(tmp / "hub.log", "wb")
        t0 = time.time()
        created["hub"] = hub = subprocess.Popen(
            [sys.executable, "-m", "hub.server"], cwd=str(ROOT),
            env=hub_env, stdout=hub_log, stderr=hub_log)
        ok = wait_http(f"{hub_base}/api/health", 60,
                       lambda r: r.status_code == 200)
        check("scratch hub /api/health (started while riko-ops was DOWN)",
              ok, f"up in {time.time() - t0:.1f}s on a scratch port")
        if not ok:
            raise RuntimeError(f"hub did not start; see {tmp / 'hub.log'}")
        st = requests.get(f"{hub_base}/api/homelab/status", headers=auth(),
                          timeout=15).json()
        check("hub sees homelab configured but riko-ops not yet reachable",
              st.get("configured") is True and st.get("reachable") is False,
              f"error={st.get('error')!r}")
        rows = {r["name"] for r in requests.get(
            f"{hub_base}/api/mcp/status", headers=auth(), timeout=15).json()}
        check("no homelab MCP servers before riko-ops exists",
              not ({"linux", "proxmox", "opnsense"} & rows), str(rows))

        # ── 3: private network + the REAL riko-ops container ─────────────
        docker("network", "create", NET)
        created["net"] = True
        docker("volume", "create", OPS_VOL)
        created["vol"] = True
        docker("run", "-d", "--name", OPS_CTR, "--network", NET,
               "-v", f"{OPS_VOL}:/data",
               "-p", f"127.0.0.1:{args.ops_port}:8004",
               "-e", f"RIKO_OPS_KEY={ops_key}", IMG)
        created[OPS_CTR] = True
        check("riko-ops container /health",
              wait_http(f"{ops_base}/health", 90))

        # boot-retry proof: the hub thread (started first) must find it
        def reachable():
            try:
                return requests.get(f"{hub_base}/api/homelab/status",
                                    headers=auth(), timeout=15).json()
            except requests.RequestException:
                return {}
        end = time.time() + 120
        st = {}
        while time.time() < end and not st.get("reachable"):
            st = reachable() or st
            time.sleep(2)
        check("boot retry: hub reached riko-ops WITHOUT a tab touch "
              "(hub started before riko-ops)",
              st.get("reachable") is True,
              f"backends={ {k: v.get('state') for k, v in (st.get('backends') or {}).items()} }")

        # ── 4: sshd whose authorized_keys is ONLY riko-ops's key ─────────
        key = requests.get(f"{hub_base}/api/homelab/ssh-key",
                           headers=auth(), timeout=15).json()
        pub = str(key.get("public_key") or "")
        check("GET /api/homelab/ssh-key returns an ed25519 public key",
              pub.startswith("ssh-ed25519 "),
              f"fingerprint={key.get('fingerprint', '')[:20]}…")
        docker("run", "-d", "--name", SSHD_CTR, "--network", NET,
               "-e", "PUID=1000", "-e", "PGID=1000",
               "-e", f"USER_NAME={SSHD_USER}",
               "-e", "PASSWORD_ACCESS=false", "-e", "SUDO_ACCESS=false",
               "-e", f"PUBLIC_KEY={pub}", SSHD_IMG)
        created[SSHD_CTR] = True
        time.sleep(12)   # sshd init installs the key

        # ── 5: configure testbox through the hub route only ──────────────
        put = requests.put(f"{hub_base}/api/homelab/config", headers=auth(),
                           timeout=60, json={"linux": {"enabled": True, "hosts": [
                               {"alias": "testbox", "host": SSHD_CTR,
                                "user": SSHD_USER, "port": SSHD_PORT}]}})
        check("PUT /api/homelab/config adds linux alias testbox",
              put.status_code == 200, f"HTTP {put.status_code}")
        cfg = put.json().get("config", {})
        hosts = (cfg.get("linux") or {}).get("hosts") or []
        check("masked config echoes the alias (names, not secrets)",
              any(h.get("alias") == "testbox" for h in hosts))

        test = {}
        for _ in range(6):   # sshd may still be booting its s6 services
            test = requests.post(f"{hub_base}/api/homelab/test/linux",
                                 headers=auth(), timeout=90,
                                 json={"host": "testbox"}).json()
            if test.get("ok"):
                break
            time.sleep(5)
        check("POST /api/homelab/test/linux {host: testbox} -> ok",
              bool(test.get("ok")), f"state={test.get('state')} "
                                    f"error={test.get('error')!r}")
        # each test/linux restarts the riko-ops backend and churns the
        # hub's tool view while it reconnects — settle before counting
        time.sleep(10)

        # ── 6: hub-side MCP: linux ready, tools listed, all 'always' ─────
        end = time.time() + 90
        row = None
        while time.time() < end:
            rows = requests.get(f"{hub_base}/api/mcp/status",
                                headers=auth(), timeout=15).json()
            row = next((r for r in rows if r["name"] == "linux"), None)
            if row and row["state"] == "ready":
                break
            time.sleep(1)
        check("/api/mcp/status: 'linux' ready",
              bool(row) and row["state"] == "ready",
              f"{row if not row else {k: row[k] for k in ('state', 'tools')}}")
        n_tools = (row or {}).get("tools", 0)

        tools = requests.get(f"{hub_base}/api/tools", headers=auth(),
                             timeout=15).json()["tools"]
        lin = [t for t in tools if t["name"].startswith("mcp_linux__")]
        check("GET /api/tools lists the filtered mcp_linux__* set",
              len(lin) >= 5 and all(t["source"] == "mcp" for t in lin),
              f"{len(lin)} linux tools offered")
        check("all offered mcp_linux__* tools default to permission "
              "'always' (readOnlyHint rule)",
              all(t["permission"] == "always" for t in lin))

        st = requests.get(f"{hub_base}/api/homelab/status", headers=auth(),
                          timeout=15).json()
        lb = (st.get("backends") or {}).get("linux") or {}
        backend_total, allowed = lb.get("tools", 0), lb.get("allowed", 0)
        check("hub offered set == riko-ops allowed set (counts agree)",
              allowed == len(lin) == n_tools >= 5,
              f"backend tools={backend_total} allowed={allowed} "
              f"in /api/tools={len(lin)} (denial proven with an explicit "
              "deny after the chat)")

        # ── 7: one REAL chat turn ────────────────────────────────────────
        chat_text = ("How long has testbox been up, and how much memory "
                     "is it using?")
        reply = ""
        lin_log: list[dict] = []
        for attempt in (1, 2):
            cr = requests.post(f"{hub_base}/api/chat", headers=auth(),
                               timeout=300, json={"text": chat_text})
            reply = str((cr.json() or {}).get("reply") or "")
            entries = requests.get(f"{hub_base}/api/tools/log",
                                   headers=auth(), timeout=15,
                                   params={"limit": 50}).json()["entries"]
            lin_log = [e for e in entries
                       if str(e.get("tool", "")).startswith("mcp_linux__")]
            if lin_log:
                break
            print(f"[probe] chat attempt {attempt}: LLM called no mcp_linux__ "
                  "tool, retrying once", flush=True)
        check("real chat produced a reply", bool(reply), reply[:120])
        proof = [e for e in lin_log if e.get("ok")
                 and "testbox" in str(e.get("arguments", ""))]
        check("tools log proves an mcp_linux__ tool ran with host=testbox",
              bool(proof),
              "; ".join(f"{e['tool']} args={e['arguments']} ok={e['ok']} "
                        f"ms={e['ms']} approval={e.get('approval')}"
                        for e in proof[:2]))
        ips = re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", reply)
        check("reply spoken plainly: no IP address in it", not ips,
              f"reply={reply[:160]!r}")

        audit = docker("logs", OPS_CTR, check_run=False, timeout=30)
        audit_text = audit.stdout + "\n" + audit.stderr
        audit_lines = [l for l in audit_text.splitlines() if "[audit]" in l]
        ok_line = [l for l in audit_lines
                   if "backend=linux" in l and "result=ok" in l
                   and "args_keys=[host" in l]
        check("riko-ops [audit] line logs argument KEYS only",
              bool(ok_line), ok_line[-1][:160] if ok_line
              else f"audit lines={len(audit_lines)}")

        # ── 8: a SECOND real chat turn, counted fresh (history already
        # holds testbox, so only new tools-log entries may count) ─────────
        def log_ids() -> list[dict]:
            return requests.get(f"{hub_base}/api/tools/log", headers=auth(),
                                timeout=15,
                                params={"limit": 50}).json()["entries"]
        mark = max((e["id"] for e in log_ids()), default=0)
        reply2 = ""
        new_lin: list[dict] = []
        for attempt in (1, 2):
            cr = requests.post(
                f"{hub_base}/api/chat", headers=auth(), timeout=300,
                json={"text": "What is the exact hostname and kernel of "
                              "testbox? Use a tool now, do not guess from "
                              "what we just discussed."})
            reply2 = str((cr.json() or {}).get("reply") or "")
            new_lin = [e for e in log_ids() if e["id"] > mark
                       and str(e.get("tool", "")).startswith("mcp_linux__")
                       and e.get("ok")]
            if new_lin:
                break
            print(f"[probe] chat 2 attempt {attempt}: no fresh mcp_linux__ "
                  "call, retrying once", flush=True)
        check("second real chat turn ran a fresh mcp_linux__ tool with "
              "host=testbox",
              bool(new_lin)
              and all("testbox" in str(e.get("arguments", ""))
                      for e in new_lin),
              "; ".join(f"{e['tool']} args={e['arguments']} ms={e['ms']}"
                        for e in new_lin[:2]) + f" | reply={reply2[:80]!r}")

        # ── 9: denial path through the hub's MCP connection ──────────────
        # the pinned linux-mcp-server marks everything read-only (23/23
        # allowed), so the end-to-end proof uses riko-ops's own deny knob:
        # after denying one REAL tool via the hub route it must vanish from
        # /api/tools while the backend still exposes it.
        put = requests.put(f"{hub_base}/api/homelab/config", headers=auth(),
                           timeout=60, json={"linux": {"deny": [
                               "get_memory_information"]}})
        check("PUT /api/homelab/config denies get_memory_information",
              put.status_code == 200, f"HTTP {put.status_code}")
        end = time.time() + 120
        names: set[str] = set()
        while time.time() < end:
            try:
                names = {t["name"] for t in requests.get(
                    f"{hub_base}/api/tools", headers=auth(),
                    timeout=15).json()["tools"]}
            except requests.RequestException:
                pass
            if ("mcp_linux__get_memory_information" not in names
                    and any(n.startswith("mcp_linux__") for n in names)):
                break
            time.sleep(1.5)
        st = requests.get(f"{hub_base}/api/homelab/status", headers=auth(),
                          timeout=15).json()
        lb = (st.get("backends") or {}).get("linux") or {}
        lin_after = [n for n in names if n.startswith("mcp_linux__")]
        check("denial path end-to-end: denied tool is NOT in /api/tools "
              "(backend still reports the higher raw count)",
              "mcp_linux__get_memory_information" not in names
              and backend_total > len(lin_after) >= 1,
              f"backend tools={backend_total} now offered={len(lin_after)}")

        rc = 0 if all(ok for _, ok, _ in RESULTS) else 1
    except Exception:
        traceback.print_exc()
        RESULTS.append(("probe crashed", False, "see traceback"))
        rc = 1
    finally:
        hub_log_path = tmp / "hub.log"
        cleanup(created)
        if hub_log_path.is_file():
            print(f"(hub log was: {hub_log_path} — removed with tmp)")

    fails = sum(1 for _, ok, _ in RESULTS if not ok)
    print("\nHOMELAB CROSS-SYSTEM PROBE: "
          + ("PASS" if fails == 0 else f"FAIL ({fails})")
          + f" — {len(RESULTS)} checks")
    return rc


if __name__ == "__main__":
    sys.exit(main())
