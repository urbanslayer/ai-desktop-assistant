"""SSH material: ed25519 keypair lifecycle + ssh_config rendering."""
from __future__ import annotations

import os
import stat

from ops.app import ssh


def test_keypair_created_once_private_never_returned(tmp_path):
    pub1, fp1 = ssh.ensure_keypair(str(tmp_path))
    priv_path = tmp_path / "ssh" / "id_ed25519"
    assert priv_path.exists()
    assert stat.S_IMODE(os.stat(priv_path).st_mode) == 0o600
    assert pub1.startswith("ssh-ed25519 ")
    assert fp1.startswith("SHA256:")
    priv_text = priv_path.read_text()
    assert priv1_marker(priv_text)
    # second start reuses the key
    pub2, fp2 = ssh.ensure_keypair(str(tmp_path))
    assert (pub2, fp2) == (pub1, fp1)
    assert "PRIVATE KEY" not in pub1  # the returned line is the PUBLIC key


def priv1_marker(text: str) -> bool:
    return text.startswith("-----BEGIN OPENSSH PRIVATE KEY-----")


def test_ssh_config_render_per_alias(tmp_path):
    hosts = [
        {"alias": "eve", "host": "192.0.2.10", "user": "user", "port": 22},
        {"alias": "nas", "host": "box.example.com", "user": "backup", "port": 2222},
    ]
    home = ssh.write_ssh_config(str(tmp_path), hosts)
    cfg_path = os.path.join(home, ".ssh", "config")
    text = open(cfg_path, encoding="utf-8").read()
    assert "Host eve" in text and "HostName 192.0.2.10" in text
    assert "User user" in text
    assert "Host nas" in text and "Port 2222" in text and "User backup" in text
    assert "IdentityFile " + str(tmp_path) + "/ssh/id_ed25519" in text
    assert "IdentitiesOnly yes" in text
    assert "StrictHostKeyChecking accept-new" in text
    assert "UserKnownHostsFile " + str(tmp_path) + "/ssh/known_hosts" in text
    # also exposed directly at <data>/ssh_config for ops humans
    assert (tmp_path / "ssh_config").read_text() == text
    assert stat.S_IMODE(os.stat(cfg_path).st_mode) == 0o600
    # known_hosts must exist up-front: linux-mcp-server reads it eagerly
    kh = tmp_path / "ssh" / "known_hosts"
    assert kh.exists() and kh.read_text() == ""
    assert stat.S_IMODE(os.stat(kh).st_mode) == 0o600
