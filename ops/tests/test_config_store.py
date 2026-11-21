"""Config store semantics: masking, deep-merge/clear, validation, 0600."""
from __future__ import annotations

import json
import os
import stat

import pytest

from ops.app import config as C


def test_mask_secrets_only():
    cfg = C.defaults()
    cfg["proxmox"]["token_secret"] = "topsecret"
    cfg["opnsense"]["api_key"] = "k1"
    cfg["opnsense"]["api_secret"] = ""
    cfg["linux"]["hosts"] = [{"alias": "eve", "host": "192.0.2.10", "user": "user"}]
    m = C.mask(cfg)
    assert m["proxmox"]["token_secret"] == {"set": True}
    assert m["opnsense"]["api_key"] == {"set": True}
    assert m["opnsense"]["api_secret"] == {"set": False}
    assert m["linux"]["hosts"][0]["host"] == "192.0.2.10"  # non-secret untouched
    blob = json.dumps(m)
    assert "topsecret" not in blob and '"k1"' not in blob


def test_deep_merge_absent_secret_kept_empty_clears():
    base = C.defaults()
    base["proxmox"]["token_secret"] = "keepme"
    merged = C.deep_merge(base, {"proxmox": {"url": "https://pve.example.com:8006"}})
    assert merged["proxmox"]["token_secret"] == "keepme"      # absent = unchanged
    merged = C.deep_merge(base, {"proxmox": {"token_secret": ""}})
    assert merged["proxmox"]["token_secret"] == ""            # "" = clear
    assert merged["proxmox"]["enabled"] is False              # untouched fields stay
    assert base["proxmox"]["url"] == ""                       # base not mutated


def test_validation_rules():
    with pytest.raises(C.ConfigError):
        C.validate({"nope": {}})
    with pytest.raises(C.ConfigError):
        C.validate({"linux": {"bogus": 1}})
    with pytest.raises(C.ConfigError):
        C.validate({"linux": {"hosts": [{"alias": "Bad Alias", "host": "192.0.2.1",
                                         "user": "u"}]}})
    with pytest.raises(C.ConfigError):
        C.validate({"linux": {"hosts": [{"alias": "a", "host": "192.0.2.1",
                                         "user": "u"},
                                        {"alias": "a", "host": "192.0.2.2",
                                         "user": "u"}]}})
    with pytest.raises(C.ConfigError):
        C.validate({"linux": {"hosts": [{"alias": "a", "host": "999.1.1.1",
                                         "user": "u"}]}})
    with pytest.raises(C.ConfigError):
        C.validate({"proxmox": {"token_id": "not-a-token"}})
    with pytest.raises(C.ConfigError):
        C.validate({"proxmox": {"url": "ftp://x"}})
    with pytest.raises(C.ConfigError):
        C.validate({"opnsense": {"api_key": 17}})
    # a fully valid doc passes
    C.validate({
        "linux": {"enabled": True, "hosts": [
            {"alias": "eve", "host": "192.0.2.10", "user": "user", "port": 22}]},
        "proxmox": {"enabled": True, "url": "https://pve.example.com:8006",
                    "token_id": "user@pve!ops", "token_secret": "s"},
        "opnsense": {"enabled": True, "url": "https://192.0.2.1",
                     "api_key": "k", "api_secret": "s", "verify_tls": False},
    })


def test_is_configured():
    assert not C.is_configured("proxmox", {"url": "https://x", "token_id": "u@r!t"})
    assert C.is_configured("proxmox", {"url": "https://x", "token_id": "u@r!t",
                                       "token_secret": "s"})
    assert not C.is_configured("linux", {"hosts": []})
    assert C.is_configured("linux", {"hosts": [{"alias": "a"}]})


def test_store_atomic_write_mode_0600_roundtrip(tmp_path):
    store = C.ConfigStore(str(tmp_path))
    cfg = C.defaults()
    cfg["opnsense"]["api_secret"] = "zz"
    store.save(cfg)
    path = tmp_path / "config.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert not list(tmp_path.glob(".config.*"))          # temp file cleaned up
    loaded = C.ConfigStore(str(tmp_path)).load()
    assert loaded["opnsense"]["api_secret"] == "zz"
    # defaults survive for keys never written
    assert loaded["linux"]["allow_readonly_annotated"] is True


def test_store_survives_corrupt_file(tmp_path):
    (tmp_path / "config.json").write_text("{not json")
    assert C.ConfigStore(str(tmp_path)).load() == C.defaults()
