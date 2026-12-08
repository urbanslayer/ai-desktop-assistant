"""TF9 brokered protocol clients (docs/TOOL_FORGE.md 'Brokered clients').

The runner has NO network. A tool call mints ONE token that the toolkit's
``ctx.http`` uses for /egress/<token> AND the four protocol facades use for
/broker/<token>. Each broker op arrives as ``{endpoint, op, args}``; this
module re-checks everything the sandbox is supposed to guarantee:

* the endpoint id must be one the owner approved (bound into the token),
* the op's minimum access (CLIENT_OPS) vs the endpoint's access,
* the op budget (<= 20 per tool call) and the call deadline
  (<= the tool's timeout_s, plus a small grace for in-flight ops),
* the address rules (addrrule) at connect time, after DNS,
* byte caps per op (results <= 64KB, write payloads <= 1MB),
* TF5 redaction: the tool's secret values are scrubbed from EVERY result
  and error string before it goes back to the runner.

Protocol credential VALUES stay in this process — endpoint secrets are not
sent to the runner at all. One connection per op (no persistent sessions).
imaplib/smtplib are stdlib; paramiko and smbprotocol are imported lazily
so forge-api still boots without them when no ssh/smb tool is deployed.
"""
from __future__ import annotations

import base64
import email
import email.policy
import hashlib
import imaplib
import re
import smtplib
import socket
import ssl
import threading
import time
from datetime import datetime
from email.message import EmailMessage

from ..toolkit import CLIENT_OPS
from .addrrule import AddressDenied, AddressRules

MAX_OPS_PER_CALL = 20
MAX_RESULT_BYTES = 64 * 1024      # per op result (both protocols' text fields)
MAX_PAYLOAD_BYTES = 1024 * 1024   # write payloads (sftp_write / smb.write)
CONNECT_GRACE_S = 30.0            # in-flight slack on top of timeout_s
OP_TIMEOUT = 10.0                 # hard ceiling per protocol connect

SEARCH_LIMIT = 50
LIST_LIMIT = 200
FETCH_MAX_BYTES = 64 * 1024
SMTP_TO_MAX = 5
SMTP_SUBJECT_MAX = 200
SMTP_TEXT_MAX = 20_000
SSH_TIMEOUT_MAX = 20.0

_ADDR_BAD = re.compile(r'["\'<>;|&$`\\\r\n]')
_IMAP_STR = re.compile(r"^[\x20-\x7e]{1,200}$")


class BrokerError(Exception):
    pass


class _PinnedSMTP(smtplib.SMTP):
    """Dials the rules-checked IP but keeps speaking the endpoint's DNS
    name (EHLO + STARTTLS server_hostname), so certificate verification
    still validates against the approved host."""

    def __init__(self, pin_ip: str, host: str, port: int, timeout: float):
        self._pin_ip = pin_ip
        super().__init__(host, port, timeout=timeout)

    def _get_socket(self, host, port, timeout):
        return socket.create_connection((self._pin_ip or host, port),
                                        timeout=timeout)


class _PinnedSMTPSSL(smtplib.SMTP_SSL):
    def __init__(self, pin_ip: str, host: str, port: int, timeout: float,
                 context: ssl.SSLContext):
        self._pin_ip = pin_ip
        super().__init__(host, port, context=context, timeout=timeout)

    def _get_socket(self):
        sock = socket.create_connection((self._pin_ip or self.host, self.port),
                                        timeout=self.timeout)
        return self._context.wrap_socket(sock, server_hostname=self.host)


def _has_starttls(m: imaplib.IMAP4) -> bool:
    try:
        return any((c if isinstance(c, bytes) else str(c).encode()).upper()
                   == b"STARTTLS" for c in (m.capabilities or ()))
    except Exception:
        return False


def ssh_fingerprint(key) -> str:
    """OpenSSH-style 'SHA256:<b64>' host key fingerprint."""
    return "SHA256:" + base64.b64encode(
        hashlib.sha256(key.asbytes()).digest()).decode()


def _ssl_ctx(ep: dict) -> ssl.SSLContext:
    if ep.get("tls") == "insecure-lan":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


def _creds(ep: dict, secrets: dict) -> tuple[str, str, str]:
    """(user, password, key_pem) for an endpoint; '' when unset."""
    user = ""
    if ep.get("user_setting") and secrets.get(ep["user_setting"]) is not None:
        user = str(secrets[ep["user_setting"]])
    if not user and ep.get("user_secret"):
        user = str(secrets.get(ep["user_secret"]) or "")
    if not user and ep.get("user"):
        user = str(ep["user"])
    pw = str(secrets.get(ep["pass_secret"]) or "") if ep.get("pass_secret") else ""
    key = str(secrets.get(ep["key_secret"]) or "") if ep.get("key_secret") else ""
    return user, pw, key


def _safe_folder(name) -> str:
    name = str(name or "INBOX")
    if not _IMAP_STR.fullmatch(name) or _ADDR_BAD.search(name.replace("*", "").replace("%", "")):
        raise BrokerError(f"bad folder name {name!r}")
    return name


def _safe_uid(uid) -> int:
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        raise BrokerError(f"bad uid {uid!r}") from None
    if not 1 <= uid <= 2 ** 31:
        raise BrokerError(f"bad uid {uid!r}")
    return uid


def _cap_bytes(obj, limit: int) -> tuple[str, bool]:
    s = str(obj or "")
    if len(s.encode("utf-8", "replace")) <= limit:
        return s, False
    b = s.encode("utf-8", "replace")[:limit]
    return b.decode("utf-8", "ignore"), True


class BrokerHub:
    """POST /broker/<token> {endpoint, op, args} -> {ok, data} | {error}."""

    def __init__(self, egress, rules: AddressRules | None = None):
        self.egress = egress            # shares the per-call token store
        self.rules = rules or AddressRules()
        self._lock = threading.Lock()

    # -- entry -------------------------------------------------------------
    def handle(self, token: str | None, body: dict) -> dict:
        ent = self.egress.lookup(token or "")
        if ent is None:
            return {"error": "invalid or expired broker token"}
        red = ent.get("redact") or (lambda s: s)
        try:
            return self._dispatch(ent, body)
        except BrokerError as exc:
            return {"error": red(f"broker refused: {exc}")}
        except Exception as exc:  # protocol hiccups never escape raw
            return {"error": red(f"broker failed: {type(exc).__name__}: "
                                 f"{str(exc)[:200]}")}

    def _dispatch(self, ent: dict, body: dict) -> dict:
        if time.time() > float(ent.get("deadline", 0)):
            raise BrokerError("tool call deadline exceeded")
        op_full = str(body.get("op") or "")
        proto, _, op = op_full.partition(".")
        spec = CLIENT_OPS.get(proto, {}).get(op)
        if spec is None:
            raise BrokerError(f"unknown operation {op_full!r}")
        ep_id = str(body.get("endpoint") or "")
        ep = (ent.get("endpoints") or {}).get(ep_id)
        if not isinstance(ep, dict) or ep.get("proto") != proto:
            raise BrokerError(f"endpoint {ep_id!r} is not a {proto.upper()} "
                              "endpoint of this tool")
        if spec["access"] == "write" and ep.get("access") != "write":
            raise BrokerError(f"endpoint {ep_id!r} is read-only; {op} is a "
                              "write operation")
        args = body.get("args")
        if not isinstance(args, dict):
            raise BrokerError("args must be an object")
        with self._lock:
            used = int(ent.get("ops_used", 0))
            if used >= int(ent.get("ops_limit", MAX_OPS_PER_CALL)):
                raise BrokerError(f"op budget for this call is used up "
                                  f"({MAX_OPS_PER_CALL} protocol operations)")
            ent["ops_used"] = used + 1
        fn = getattr(self, f"_op_{proto}_{op}")
        data = fn(ep, args, ent)
        if not isinstance(data, dict):
            data = {"data": data}
        return {"ok": True, "data": self._redact(data, ent)}

    # -- helpers -----------------------------------------------------------
    def _timeout(self, ent: dict) -> float:
        return max(1.0, min(OP_TIMEOUT, float(ent.get("deadline", 0)) - time.time()))

    def _secrets(self, ent: dict) -> dict:
        return ent.get("secrets") or {}

    def _redact(self, data, ent):
        red = ent.get("redact") or (lambda s: s)
        if isinstance(data, str):
            return red(data[:MAX_RESULT_BYTES * 2])
        if isinstance(data, dict):
            return {k: self._redact(v, ent) for k, v in data.items()}
        if isinstance(data, list):
            return [self._redact(v, ent) for v in data]
        return data

    def _check(self, ep: dict, proto: str) -> str:
        try:
            return self.rules.check(ep["host"], int(ep["port"]),
                                    proto=proto, endpoint=ep)
        except AddressDenied as exc:
            raise BrokerError(str(exc)) from None

    # ---------------- IMAP (imaplib) ---------------------------------------
    def _imap_open(self, ep: dict, ent: dict, mailbox="INBOX", readonly=True):
        ip = self._check(ep, "imap")
        host = str(ep["host"])
        port = int(ep["port"])
        to = self._timeout(ent)
        ctx = _ssl_ctx(ep)
        if port == 993:
            m = imaplib.IMAP4_SSL(ip, port, ssl_context=ctx,
                                  server_hostname=host, timeout=to)
        else:
            m = imaplib.IMAP4(ip, port, timeout=to)
            if _has_starttls(m):
                m.starttls(ssl_context=ctx, server_hostname=host)
            elif ep.get("tls") != "insecure-lan":
                try:
                    m.logout()
                except Exception:
                    pass
                raise BrokerError("server offers no STARTTLS; only "
                                  'tls:"insecure-lan" endpoints may log in '
                                  "over plaintext")
        user, pw, _ = _creds(ep, self._secrets(ent))
        if not user or not pw:
            try:
                m.logout()
            except Exception:
                pass
            raise BrokerError("endpoint login not set (user/pass secrets)")
        m.login(user, pw)
        folder = _safe_folder(mailbox)
        m.select(mailbox=f'"{folder}"', readonly=bool(readonly))
        return m

    @staticmethod
    def _imap_close(m):
        try:
            m.logout()
        except Exception:
            pass

    def _op_imap_folders(self, ep, args, ent):
        m = self._imap_open(ep, ent, readonly=True)
        try:
            typ, data = m.list()
            out = []
            if typ == "OK":
                for row in data or []:
                    if not row:
                        continue
                    line = row.decode("utf-8", "replace") if isinstance(row, bytes) else str(row)
                    flags: list[str] = []
                    if line.lstrip().startswith("("):
                        raw, _, rest = line.partition(")")
                        flags = imaplib.ParseFlags(raw.encode())
                        line = rest
                    parts = line.split('"')
                    quoted = [p for p in parts[1:] if p]
                    name = quoted[-1] if quoted else line.strip()
                    out.append({"name": name, "flags": [f.lstrip("\\") for f in flags]})
            return {"folders": out[:200]}
        finally:
            self._imap_close(m)

    def _op_imap_search(self, ep, args, ent):
        limit = min(int(args.get("limit") or 20), SEARCH_LIMIT)
        crit: list[str] = []
        if args.get("unseen"):
            crit.append("UNSEEN")
        since = str(args.get("since") or "")
        if since:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
                raise BrokerError("since must be YYYY-MM-DD")
            crit += ["SINCE",
                     datetime.strptime(since, "%Y-%m-%d").strftime("%d-%b-%Y")]
        for key, arg in (("FROM", "from_contains"), ("SUBJECT", "subject_contains")):
            v = str(args.get(arg) or "")
            if v:
                if '"' in v or not _IMAP_STR.fullmatch(v):
                    raise BrokerError(f"bad {arg}")
                crit += [key, f'"{v}"']
        m = self._imap_open(ep, ent, mailbox=args.get("folder", "INBOX"),
                            readonly=True)
        try:
            typ, data = m.uid("SEARCH", None, *(crit or ["ALL"]))
            if typ != "OK":
                raise BrokerError("imap search refused by server")
            ids = [int(i) for i in (data[0].split() if data and data[0] else [])]
            ids = ids[-limit:]
            messages = []
            for uid in ids:
                typ, fdata = m.uid("FETCH", str(uid), "(BODY.PEEK[HEADER] RFC822.SIZE)")
                if typ != "OK" or not fdata or not fdata[0]:
                    continue
                raw = fdata[0] if isinstance(fdata[0], tuple) else b""
                head, size = b"", 0
                for part in fdata:
                    if isinstance(part, tuple) and part[0]:
                        head = part[1] if len(part) > 1 else b""
                    mm = re.search(rb"RFC822.SIZE (\d+)",
                                   part[0] if isinstance(part, tuple) else part or b"")
                    if mm:
                        size = int(mm.group(1))
                msg = email.message_from_bytes(head or b"", policy=email.policy.default)
                messages.append({"uid": uid, "date": str(msg.get("date") or ""),
                                 "from": str(msg.get("from") or ""),
                                 "subject": str(msg.get("subject") or ""),
                                 "size": size})
            return {"messages": messages, "total": len(ids)}
        finally:
            self._imap_close(m)

    def _op_imap_fetch(self, ep, args, ent):
        uid = _safe_uid(args.get("uid"))
        part = str(args.get("part") or "text")
        if part not in ("headers", "text"):
            raise BrokerError("part must be 'headers' or 'text'")
        cap = min(int(args.get("max_bytes") or 32768), FETCH_MAX_BYTES)
        m = self._imap_open(ep, ent, mailbox=args.get("folder", "INBOX"),
                            readonly=True)
        try:
            typ, fdata = m.uid("FETCH", str(uid), "BODY.PEEK[]")
            if typ != "OK" or not fdata or not fdata[0]:
                raise BrokerError("no such message")
            raw = b""
            for p in fdata:
                if isinstance(p, tuple) and len(p) > 1 and p[1]:
                    raw = p[1]
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            if part == "headers":
                text = "".join(f"{k}: {v}\n" for k, v in msg.items())
            else:
                try:
                    best = msg.get_body(preferencelist=("plain",))
                    text = str(best.get_content()) if best is not None else \
                        str(msg.get_payload(decode=True) or b"", "utf-8", "replace")
                except Exception:
                    text = str(msg.get_payload(decode=True) or "", "utf-8", "replace") \
                        if msg.get_payload(decode=True) else ""
            text, truncated = _cap_bytes(text, cap)
            return {"text": text, "truncated": truncated}
        finally:
            self._imap_close(m)

    def _op_imap_set_seen(self, ep, args, ent):
        uid = _safe_uid(args.get("uid"))
        seen = bool(args.get("seen", True))
        m = self._imap_open(ep, ent, mailbox=args.get("folder", "INBOX"),
                            readonly=False)
        try:
            typ, _ = m.uid("STORE", str(uid),
                           "+FLAGS" if seen else "-FLAGS", "\\Seen")
            if typ != "OK":
                raise BrokerError("store refused by server")
            return {"ok": True}
        finally:
            self._imap_close(m)

    def _op_imap_move(self, ep, args, ent):
        uid = _safe_uid(args.get("uid"))
        dest = _safe_folder(args.get("dest") or "Archive")
        m = self._imap_open(ep, ent, mailbox=args.get("folder", "INBOX"),
                            readonly=False)
        try:
            typ, _ = m.uid("COPY", str(uid), f'"{dest}"')
            if typ != "OK":
                raise BrokerError("copy refused by server")
            m.uid("STORE", str(uid), "+FLAGS", "\\Deleted")
            m.expunge()
            return {"ok": True}
        finally:
            self._imap_close(m)

    # ---------------- SMTP (smtplib) ---------------------------------------
    def _smtp_open(self, ep, ent):
        ip = self._check(ep, "smtp")
        host = str(ep["host"])
        port = int(ep["port"])
        to = self._timeout(ent)
        ctx = _ssl_ctx(ep)
        if port == 465:
            s = _PinnedSMTPSSL(ip, host, port, to, ctx)
        else:
            s = _PinnedSMTP(ip, host, port, to)
            s.ehlo()
            if "starttls" in s.esmtp_features:
                s.starttls(context=ctx)
                s.ehlo()
            elif ep.get("tls") != "insecure-lan":
                s.quit()
                raise BrokerError("server offers no STARTTLS; only "
                                  'tls:"insecure-lan" endpoints may send '
                                  "over plaintext")
        user, pw, _ = _creds(ep, self._secrets(ent))
        if user and pw and "auth" in s.esmtp_features:
            s.login(user, pw)
        return s

    def _op_smtp_send(self, ep, args, ent):
        to = args.get("to")
        to = [to] if isinstance(to, str) else list(to or [])
        if not 1 <= len(to) <= SMTP_TO_MAX:
            raise BrokerError(f"to must be 1..{SMTP_TO_MAX} addresses")
        to = [str(t).strip().lower() for t in to]
        allowed = ep.get("recipients")
        if allowed:
            for t in to:
                if t not in [str(a).lower() for a in allowed]:
                    raise BrokerError(f"recipient {t} is not on the "
                                      "endpoint's allowlist")
        subject = str(args.get("subject") or "")
        if len(subject) > SMTP_SUBJECT_MAX:
            raise BrokerError(f"subject over {SMTP_SUBJECT_MAX} chars")
        raw_text = str(args.get("text") or "")
        if len(raw_text) > SMTP_TEXT_MAX:
            raise BrokerError(f"text over {SMTP_TEXT_MAX} chars")
        msg = EmailMessage()
        sender = str(ep.get("user") or f"forge@{ep['host']}")
        msg["From"] = sender
        msg["To"] = ", ".join(to)
        msg["Subject"] = subject
        msg.set_content(raw_text)
        s = self._smtp_open(ep, ent)
        try:
            refused = s.sendmail(sender, to, msg.as_string())
            if refused:
                raise BrokerError(f"server refused recipients: "
                                  f"{sorted(refused)}")
            return {"ok": True}
        finally:
            try:
                s.quit()
            except Exception:
                pass

    # ---------------- SSH (paramiko, lazy import) ---------------------------
    def _ssh_transport(self, ep, ent, pin: dict | None):
        """Connect, verify the pinned host key, return (transport, user)."""
        import paramiko
        ip = self._check(ep, "ssh")
        host = str(ep["host"])
        port = int(ep["port"])
        user, pw, key_pem = _creds(ep, self._secrets(ent))
        if not user:
            raise BrokerError("ssh endpoint user not set (user_setting / user_secret)")
        if not pw and not key_pem:
            raise BrokerError("ssh endpoint password/key secret not set")
        pkey = None
        if key_pem:
            pkey = _load_pkey(paramiko, key_pem)
        t = paramiko.Transport((ip, port))
        try:
            t.connect(username=user, password=pw or None, pkey=pkey)
            remote = t.get_remote_server_key()
            got = ssh_fingerprint(remote)
            if pin is None:
                pass                      # deploy/pin mode: record afterwards
            elif pin.get(ep["id"]) is None:
                raise BrokerError("ssh host key is not pinned (deploy pins it)")
            elif pin[ep["id"]] != got:
                raise BrokerError("ssh host key MISMATCH — refused "
                                  "(possible man-in-the-middle)")
            return t, user
        except Exception:
            try:
                t.close()
            except Exception:
                pass
            raise

    def _ssh_run_conn(self, ep, ent):
        return self._ssh_transport(ep, ent, ent.get("ssh_keys"))

    def _op_ssh_run(self, ep, args, ent):
        command = str(args.get("command") or "")
        if not command or len(command) > 2000:
            raise BrokerError("bad command")
        allowed = ep.get("commands") or []
        if not allowed:
            raise BrokerError("endpoint declares no allowed commands")
        if not any(command.startswith(prefix) for prefix in allowed):
            raise BrokerError("command not on the endpoint's allowlist")
        to = min(float(args.get("timeout") or 10), SSH_TIMEOUT_MAX,
                 self._timeout(ent))
        t, _user = self._ssh_run_conn(ep, ent)
        try:
            ch = t.open_session()
            ch.settimeout(to)
            ch.exec_command(command)
            out = bytearray()
            err = bytearray()
            deadline = time.time() + to
            while True:
                if ch.recv_ready():
                    out.extend(ch.recv(MAX_RESULT_BYTES + 1))
                if ch.recv_stderr_ready():
                    err.extend(ch.recv_stderr(MAX_RESULT_BYTES + 1))
                if ch.exit_status_ready() and not ch.recv_ready() \
                        and not ch.recv_stderr_ready():
                    break
                if time.time() > deadline:
                    ch.close()
                    raise BrokerError("ssh run timed out")
                time.sleep(0.02)
            exit_status = ch.recv_exit_status()
            ch.close()
            stdout, t1 = _cap_bytes(out.decode("utf-8", "replace"), MAX_RESULT_BYTES)
            stderr, t2 = _cap_bytes(err.decode("utf-8", "replace"), MAX_RESULT_BYTES)
            return {"exit": int(exit_status), "stdout": stdout, "stderr": stderr}
        finally:
            t.close()

    def _op_ssh_sftp_list(self, ep, args, ent):
        import paramiko
        t, _ = self._ssh_run_conn(ep, ent)
        try:
            sftp = paramiko.SFTPClient.from_transport(t)
            try:
                entries = []
                for attr in sftp.listdir_attr(str(args.get("path") or ".")):
                    if len(entries) >= LIST_LIMIT:
                        break
                    import stat as _stat
                    entries.append({"name": str(attr.filename)[:200],
                                    "size": int(attr.st_size or 0),
                                    "is_dir": bool(attr.st_mode and
                                                   _stat.S_ISDIR(attr.st_mode))})
                return {"entries": entries}
            finally:
                sftp.close()
        finally:
            t.close()

    def _op_ssh_sftp_read(self, ep, args, ent):
        import paramiko
        cap = min(int(args.get("max_bytes") or 65536), FETCH_MAX_BYTES)
        t, _ = self._ssh_run_conn(ep, ent)
        try:
            sftp = paramiko.SFTPClient.from_transport(t)
            try:
                with sftp.open(str(args.get("path") or ""), "rb") as f:
                    raw = f.read(cap + 1)
                text, trunc = _cap_bytes(raw.decode("utf-8", "replace"), cap)
                return {"text": text, "truncated": trunc or len(raw) > cap}
            finally:
                sftp.close()
        finally:
            t.close()

    def _op_ssh_sftp_write(self, ep, args, ent):
        import paramiko
        data = str(args.get("data") or "")
        if len(data.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise BrokerError("write payload over 1MB")
        t, _ = self._ssh_run_conn(ep, ent)
        try:
            sftp = paramiko.SFTPClient.from_transport(t)
            try:
                with sftp.open(str(args.get("path") or ""), "wb") as f:
                    f.write(data.encode("utf-8"))
                return {"ok": True, "bytes": len(data.encode("utf-8"))}
            finally:
                sftp.close()
        finally:
            t.close()

    def pin_ssh_host_key(self, ep: dict, secrets: dict) -> str:
        """Deploy step: connect once, return the fingerprint to store."""
        t, _ = self._ssh_transport(ep, {"secrets": secrets,
                                        "deadline": time.time() + OP_TIMEOUT},
                                   pin=None)
        try:
            return ssh_fingerprint(t.get_remote_server_key())
        finally:
            t.close()

    # ---------------- SMB (smbprotocol via smbclient, lazy) -----------------
    def _smb_session(self, ep, ent) -> str:
        """Register (or reuse) the session for this endpoint; returns the
        rules-checked IP used as the server name in UNC paths."""
        import smbclient
        ip = self._check(ep, "smb")
        user, pw, _ = _creds(ep, self._secrets(ent))
        if not pw:
            raise BrokerError("smb password secret not set")
        kwargs = dict(username=user or "guest", password=pw,
                      port=int(ep["port"]))
        try:
            smbclient.register_session(
                ip, connection_timeout=int(self._timeout(ent)), **kwargs)
        except TypeError:      # older smbclient signatures lack the kwarg
            smbclient.register_session(ip, **kwargs)
        except OSError as exc:
            raise BrokerError(f"smb session failed: {str(exc)[:160]}") from None
        return ip

    def _smb_op(self, ep, ent, fn):
        """One connection per op: register, run, tear the session down."""
        ip = self._smb_session(ep, ent)
        try:
            return fn(ip)
        finally:
            try:
                import smbclient
                smbclient.deregister_session(ip)
            except Exception:
                pass

    @staticmethod
    def _smb_path(ip: str, args) -> tuple[str, str]:
        share = str(args.get("share") or "")
        if not re.fullmatch(r"[A-Za-z0-9._$-]{1,64}", share):
            raise BrokerError(f"bad share name {share!r}")
        path = str(args.get("path") or "").replace("\\", "/").strip("/")
        if ".." in path.split("/") or any(c in path for c in '"*?<>|'):
            raise BrokerError(f"bad path {path!r}")
        out = f"\\\\{ip}\\{share}"
        if path:
            out += "\\" + "\\".join(path.split("/"))
        return share, out

    def _op_smb_list(self, ep, args, ent):
        import smbclient
        limit = min(int(args.get("limit") or 200), LIST_LIMIT)

        def run(ip):
            _share, full = self._smb_path(ip, args)
            entries = []
            for entry in smbclient.scandir(full):
                if len(entries) >= limit:
                    break
                try:
                    is_dir = bool(entry.is_dir())
                    size = 0 if is_dir else int(entry.stat().st_size)
                except OSError:
                    is_dir, size = False, 0
                entries.append({"name": str(entry.name)[:200], "size": size,
                                "is_dir": is_dir})
            return {"entries": entries}
        return self._smb_op(ep, ent, run)

    def _op_smb_read(self, ep, args, ent):
        import smbclient
        cap = min(int(args.get("max_bytes") or 65536), FETCH_MAX_BYTES)

        def run(ip):
            _share, full = self._smb_path(ip, args)
            with smbclient.open_file(full, mode="rb") as f:
                raw = f.read(cap + 1)
            text, trunc = _cap_bytes(raw.decode("utf-8", "replace"), cap)
            return {"text": text, "truncated": trunc or len(raw) > cap}
        return self._smb_op(ep, ent, run)

    def _op_smb_write(self, ep, args, ent):
        import smbclient
        data = str(args.get("data") or "")
        if len(data.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise BrokerError("write payload over 1MB")

        def run(ip):
            _share, full = self._smb_path(ip, args)
            with smbclient.open_file(full, mode="wb") as f:
                f.write(data.encode("utf-8"))
            return {"ok": True, "bytes": len(data.encode("utf-8"))}
        return self._smb_op(ep, ent, run)

    def _op_smb_delete(self, ep, args, ent):
        import smbclient

        def run(ip):
            _share, full = self._smb_path(ip, args)
            smbclient.remove(full)
            return {"ok": True}
        return self._smb_op(ep, ent, run)


def _load_pkey(paramiko, pem: str):
    last: Exception | None = None
    for cls in (paramiko.Ed25519Key, paramiko.ECDSAKey,
                paramiko.RSAKey, paramiko.DSSKey):
        try:
            return cls.from_private_key(__import__("io").StringIO(pem))
        except Exception as exc:      # wrong type for this PEM: try next
            last = exc
    raise BrokerError(f"ssh key secret is not a usable private key ({last})")
