"""Route audit for the web chat page (docs/WEBCHAT.md round WC2).

Every API call in hub/webchat/js/*.js must hit a route the hub registers with
the same HTTP method (mirrors tests/test_hub_page_routes.py). The page calls
its API through three helpers whose first argument is always a LITERAL path:

    api("/api/conversations", { method: "POST", json })
    apiStream(`/api/conversations/${id}/chat`, { method: "POST", json, signal })
    apiBlob(`/api/conversations/${id}/export.md`)

`${...}` parts become one path param each, query strings are dropped,
comments are stripped before extraction. Calls with a runtime path (the
helpers' own internals) are listed, not asserted on.
"""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS_DIR = ROOT / "hub" / "webchat" / "js"
CONTRACT = ROOT / "tests" / "webchat" / "contract_routes.json"

CALL_ARGS = {"api": (0, 1), "apiStream": (0, 1), "apiBlob": (0, 1), "fetch": (0, 1)}
CALL_RE = re.compile(r"\b(" + "|".join(sorted(CALL_ARGS, key=len, reverse=True)) + r")\s*\(")


def strip_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), src, flags=re.S)
    return re.sub(r"(?<![:\\\"'`])//[^\n]*", "", src)


def _match_paren(src: str, open_idx: int) -> int:
    depth, i, n = 0, open_idx, len(src)
    while i < n:
        c = src[i]
        if c in "\"'`":
            q, i = c, i + 1
            while i < n:
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == q:
                    break
                i += 1
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise AssertionError("unbalanced parens in page script")


def _split_args(inner: str) -> list:
    args, buf, depth, i, n = [], [], 0, 0, len(inner)
    while i < n:
        c = inner[i]
        if c in "\"'`":
            q = c
            buf.append(c)
            i += 1
            while i < n:
                buf.append(inner[i])
                if inner[i] == "\\":
                    buf.append(inner[i + 1])
                    i += 2
                    continue
                if inner[i] == q:
                    break
                i += 1
        elif c in "([{":
            depth += 1
            buf.append(c)
        elif c in ")]}":
            depth -= 1
            buf.append(c)
        elif c == "," and depth == 0:
            args.append("".join(buf))
            buf = []
        else:
            buf.append(c)
        i += 1
    args.append("".join(buf))
    return args


def normalize_path(arg: str):
    arg = arg.strip()
    m = re.fullmatch(r"`([^`]*)`", arg, re.S)
    if m:
        lit = re.sub(r"\$\{[^}]*\}", "{p}", m[1])
    else:
        m = re.match(r"(['\"])(.*?)\1(.*)$", arg, re.S)
        if not m:
            return None
        lit, rest = m[2], m[3]
        if "?" not in lit and re.fullmatch(r"\s*\+\s*[\w.$]+\s*", rest):
            lit += "{p}"
    return lit.split("?")[0].rstrip()


def page_calls() -> tuple:
    """([(method, path, 'file:line'), ...], [(fn, snippet, 'file:line'), ...])"""
    calls, dynamic = [], []
    for js in sorted(JS_DIR.glob("*.js")):
        src = strip_comments(js.read_text(encoding="utf-8"))
        for m in CALL_RE.finditer(src):
            fn = m.group(1)
            path_i, opts_i = CALL_ARGS[fn]
            inner = src[m.end():_match_paren(src, m.end() - 1)]
            args = _split_args(inner)
            where = f"{js.name}:{src.count(chr(10), 0, m.start()) + 1}"
            if len(args) <= path_i or not args[path_i].strip():
                continue
            path = normalize_path(args[path_i])
            if path is None:
                dynamic.append((fn, args[path_i].strip(), where))
                continue
            opts = args[opts_i] if len(args) > opts_i else ""
            mm = re.search(r"""method\s*:\s*['"](\w+)['"]""", opts)
            calls.append(((mm.group(1).upper() if mm else "GET"), path, where))
    return calls, dynamic


def contract_routes() -> set:
    data = json.loads(CONTRACT.read_text(encoding="utf-8"))
    return {(m, p) for m, p, _ in data["routes"]}


def registered_routes(tmp_path) -> set:
    from fastapi.routing import APIRoute

    from hub.server import create_app

    app = create_app(tmp_path / "hubdata")
    out = set()
    for route in app.routes:
        if isinstance(route, APIRoute):
            canon = re.sub(r"\{[^}]+\}", "{p}", route.path)
            for method in route.methods:
                out.add((method, canon))
    return out


def test_extracts_a_meaningful_number_of_calls():
    calls, dynamic = page_calls()
    pairs = {(m, p) for m, p, _ in calls}
    assert len(pairs) >= 18, f"only {len(pairs)} distinct static calls extracted — regex broken?\n{sorted(pairs)}"
    # only the helper plumbing itself (api.js internals, window.fetch) has runtime paths
    assert {w.split(":")[0] for _, _, w in dynamic} <= {"api.js", "app.js"}
    assert all(not s.startswith(("'/api", '"/api', "`/api")) for _, s, _ in dynamic)


def test_every_page_call_is_in_the_contract_route_list():
    """Passes NOW: the page only calls routes docs/WEBCHAT.md (WC1/WC3) or
    docs/API.md define (tests/webchat/contract_routes.json)."""
    contract = contract_routes()
    bad = [(m, p, w) for m, p, w in page_calls()[0] if (m, p) not in contract]
    assert not bad, "page calls routes outside the contract:\n" + "\n".join(f"  {m} {p}  ({w})" for m, p, w in bad)


def test_page_uses_the_contract_features():
    """Each WC2/WC3 page feature is wired to its route with the right method."""
    pairs = {(m, p) for m, p, _ in page_calls()[0]}
    for need in [
        ("GET", "/api/conversations"), ("POST", "/api/conversations"),
        ("PATCH", "/api/conversations/{p}"), ("DELETE", "/api/conversations/{p}"),
        ("GET", "/api/conversations/{p}/messages"), ("POST", "/api/conversations/{p}/chat"),
        ("POST", "/api/conversations/{p}/regenerate"), ("POST", "/api/conversations/{p}/edit"),
        ("POST", "/api/conversations/{p}/attachments"), ("GET", "/api/conversations/{p}/attachments/{p}"),
        ("GET", "/api/conversations/capabilities"), ("GET", "/api/conversations/search"),
        ("GET", "/api/conversations/{p}/export.md"), ("POST", "/api/chat/prewarm"),
        ("POST", "/api/tts"), ("GET", "/api/events"), ("GET", "/api/personas"),
    ]:
        assert need in pairs, f"page never calls {need}"


def test_events_long_poll_uses_wait_param():
    src = (JS_DIR / "app.js").read_text(encoding="utf-8")
    assert "/api/events?after=" in src and "&wait=" in src
    assert "timeout=" not in src


def test_fake_hub_implements_every_contract_route():
    """tests/webchat/fake_hub.py (used by capture.py) must answer every route
    the contract lists, so the capture exercises real page paths."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("fake_hub", ROOT / "tests" / "webchat" / "fake_hub.py")
    assert spec and spec.loader
    fake = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fake)
    missing = []
    for method, path in sorted(contract_routes()):
        concrete = path.replace("{p}", "x1")
        if path == "/api/health":
            continue
        if not any(m == method and re.fullmatch(rx, concrete) for m, rx, _ in fake.ROUTES):
            missing.append((method, path))
    assert not missing, f"fake hub lacks contract routes: {missing}"


def test_every_page_call_matches_a_registered_route(tmp_path):
    """EXPECTED TO FAIL until WC1 + WC3 are merged into hub/server.py.

    This is the real audit (docs/WEBCHAT.md Acceptance): every (method, path)
    the page calls must be registered by hub.server.create_app(). WC2 is built
    in parallel with the hub rounds, so the conversation routes don't exist
    yet on this branch. Deliberately NOT skipped/xfailed: it turns green on
    its own once the hub routes land, and a mismatch after that is a bug."""
    routes = registered_routes(tmp_path)
    bad = [(m, p, w) for m, p, w in page_calls()[0] if (m, p) not in routes]
    assert not bad, "page calls routes the hub does not register:\n" + "\n".join(
        f"  {m} {p}  ({w})" for m, p, w in bad)
