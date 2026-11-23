"""Guards for the OPNsense allowlist + build patch after the 25.7+ live-test
fixes (2026-11-23): the patch contract in the Dockerfile, the honesty fixes
that let every allowlist tool KEEP (no tool may fabricate empty/all-clear
results anymore — patched ones carry a PATCHED rationale), and no real
secrets/addresses in the tracked patch files."""
from __future__ import annotations

import pathlib
import re

OPS = pathlib.Path(__file__).resolve().parents[1]
PATCH_DIR = OPS / "patches"
PATCH_FILE = PATCH_DIR / "opnsense-25.7-readonly-ops.patch"
GUARD_TEST = PATCH_DIR / "opnsense-readonly-guard.test.mjs"
DOCKERFILE = (OPS / "Dockerfile").read_text()

from ops.app.opnsense_tools import OPNSENSE_READONLY_TOOLS, OPNSENSE_ALLOWLIST

# tools that used to swallow API errors into []/{}/all-clear; they are only
# allowed to stay in the allowlist while their rationale records the patch
# that makes them surface failures.
FORMER_SWALLOWERS = [
    "list_dhcp_leases",
    "find_device_by_mac",
    "find_device_by_name",
    "get_guest_devices",
    "get_devices_by_interface",
    "list_firewall_rules",
    "get_firewall_rule",
    "find_firewall_rules",
    "interface_list_overview",
    "interface_get_config",
    "system_get_settings",
    "monit_status",
    "routing_diagnostics",
    "get_interfaces",
]


def test_patch_files_exist():
    assert PATCH_FILE.is_file() and PATCH_FILE.stat().st_size > 1000
    assert GUARD_TEST.is_file()


def test_dockerfile_applies_patch_at_build():
    assert "COPY patches/opnsense-25.7-readonly-ops.patch" in DOCKERFILE
    assert "git apply" in DOCKERFILE
    # pinned commit unchanged by the patching
    assert "ARG OPNSENSE_MCP_COMMIT=c2313b49076aa82f49f295079e5d1ee86b381e34" in DOCKERFILE
    # the guard unit-test runs inside the build, after tsc, before prune
    build_run = re.search(r"RUN npm install -g npm@12.*?--version", DOCKERFILE, re.S)
    assert build_run and "npm run build" in build_run.group(0) \
        and "node /tmp/opnsense-readonly-guard.test.mjs" in build_run.group(0)
    assert build_run.group(0).index("npm run build") \
        < build_run.group(0).index("opnsense-readonly-guard.test.mjs") \
        < build_run.group(0).index("npm prune")


def test_patch_touches_only_expected_sources():
    files = set(re.findall(r"^\+\+\+ b/(.+)$", PATCH_FILE.read_text(), re.M))
    assert files == {
        "src/api/client.ts",
        "src/index.ts",
        "src/resources/services/dhcp/leases.ts",
        "src/resources/firewall/rule.ts",
        "src/resources/network/interfaces.ts",
        "src/resources/diagnostics/routing.ts",
        "src/resources/services/monitoring/monit.ts",
        "src/resources/system/settings.ts",
    }
    text = PATCH_FILE.read_text()
    # the three fixes are really in the patch
    assert "isReadOnlySearchPost" in text           # read-only search-POST allowance
    assert "normalizeApiPath" in text               # snake_case ACL normalisation
    assert "READ_ONLY_SEARCH_PARAM_KEYS" in text    # body limited to grid query keys
    # ...and the allowance still throws for everything else (blocked branch kept)
    assert "Blocked ${method} ${path}" in text


def test_guard_test_covers_tricky_paths():
    text = GUARD_TEST.read_text()
    for needle in ["/x/searchFoo/../set", "setSearch", "searchLease?rnd=1",
                   "/x/set/../searchFoo", "set/lan", "search_lease",
                   "getInterfaceStatistics"]:
        assert needle in text, f"guard test must cover {needle}"


def test_former_swallowers_kept_only_with_patch_rationale():
    for name in FORMER_SWALLOWERS:
        assert name in OPNSENSE_ALLOWLIST, f"{name} was fixed by the patch and must stay allowed"
        rationale = OPNSENSE_READONLY_TOOLS[name]
        assert ("PATCHED" in rationale or "patch" in rationale), \
            f"{name} only stays on the allowlist because the build patch makes it honest"


def test_allowlist_size_snapshot():
    # 40 tools: 0 removed in the 25.7+ audit (all former liars were patched,
    # not cut). If you intentionally change the size, re-audit and update.
    assert len(OPNSENSE_ALLOWLIST) == 40


def test_tracked_opnsense_files_use_example_values_only():
    for p in [PATCH_FILE, GUARD_TEST, OPS / "app" / "opnsense_tools.py",
              OPS / "README.md", OPS / "Dockerfile",
              OPS / "patches" / "generate_upstream_patch.py",
              OPS / "tests" / "stub_opnsense.py",
              OPS / "tests" / "test_opnsense_stub_e2e.py"]:
        text = p.read_text()
        assert not re.search(r"192\.168\.", text), f"real LAN range in {p}"
        assert not re.search(r"gott\.", text), f"real domain in {p}"
        assert not re.search(r"/home/lain|\blain\b", text), f"home path/user in {p}"
