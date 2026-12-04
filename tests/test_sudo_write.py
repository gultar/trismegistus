"""patch / write_file on a file only root can write: approval with the diff, then sudo with the password
from Trismegistus's masked box (askpass bridge). The password never appears in a result."""
import json
import os
import sys
from pathlib import Path

import pytest

from trismegistus.config import load_config
from trismegistus.tools import askpass, files
from trismegistus.tools.base import ToolContext

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sudo + askpass")

FAKE_SUDO = """#!/usr/bin/env bash
[ "$1" = -A ] || { echo "expected -A" >&2; exit 2; }
shift
pw=$("$SUDO_ASKPASS" "[sudo] password:") || { echo "sudo: no password was provided" >&2; exit 1; }
[ "$pw" = "s3cret" ] || { echo "sudo: 1 incorrect password attempt" >&2; exit 1; }
echo "$*" >> "$SUDO_LOG"
exec "$@"
"""


@pytest.fixture
def root_file(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "sudo").write_text(FAKE_SUDO)
    (bindir / "sudo").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("SUDO_LOG", str(tmp_path / "sudo.log"))
    target = tmp_path / "etc" / "app.conf"
    target.parent.mkdir()
    target.write_text("port = 80\nmode = slow\n")
    real = Path.write_text

    def denied(self, *a, **kw):   # this file behaves as root-owned
        if self == target:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, "write_text", denied)
    return target


def _ctx(tmp_path, password="s3cret", verdict="once"):
    asked, secrets = [], []
    cfg = load_config(str(tmp_path / "none.yaml"))

    def approve(cmd, reason):
        asked.append((cmd, reason))
        return verdict

    def ask_secret(prompt, command):
        secrets.append(command)
        return password, False
    ctx = ToolContext(cfg=cfg, home=tmp_path / "home", cwd=str(tmp_path), session_id="s",
                      approve=approve, ask_secret=ask_secret)
    return ctx, asked, secrets


def test_patch_goes_through_sudo(tmp_path, root_file):
    ctx, asked, secrets = _ctx(tmp_path)
    try:
        res = files.patch({"path": str(root_file), "old_string": "mode = slow", "new_string": "mode = fast"}, ctx)
        data = json.loads(res)
        assert data.get("replacements") == 1, res
        assert root_file.read_text() == "port = 80\nmode = fast\n"
        assert "-mode = slow" in asked[0][0] and "+mode = fast" in asked[0][0] and "root" in asked[0][1]
        assert secrets == [f"write {root_file} (sudo)"]                 # the masked box says what it is for
        assert "s3cret" not in res and "tee " + str(root_file) in (tmp_path / "sudo.log").read_text()
        assert not list((tmp_path / "home").rglob(".sudo-write-*"))    # no copy left behind
    finally:
        askpass.close(ctx)


def test_write_file_and_refusals(tmp_path, root_file):
    ctx, asked, _ = _ctx(tmp_path, verdict="deny")
    try:
        files.read_file({"path": str(root_file)}, ctx)
        res = json.loads(files.write_file({"path": str(root_file), "content": "port = 8080\nmode = slow\n"}, ctx))
        assert "did not allow" in res["error"] and root_file.read_text() == "port = 80\nmode = slow\n"
    finally:
        askpass.close(ctx)
    ctx, asked, _ = _ctx(tmp_path, password="wrong")
    try:
        files.read_file({"path": str(root_file)}, ctx)
        res = json.loads(files.write_file({"path": str(root_file), "content": "port = 8080\nmode = slow\n"}, ctx))
        assert "incorrect password" in res["error"] and "Nothing was changed" in res["error"]
        assert root_file.read_text() == "port = 80\nmode = slow\n"
    finally:
        askpass.close(ctx)
    ctx, asked, _ = _ctx(tmp_path, verdict="session")
    try:
        files.read_file({"path": str(root_file)}, ctx)
        assert json.loads(files.write_file({"path": str(root_file), "content": "port = 8080\n"}, ctx))["path"]
        files.read_file({"path": str(root_file)}, ctx)
        files.patch({"path": str(root_file), "old_string": "8080", "new_string": "9090"}, ctx)
        assert root_file.read_text() == "port = 9090\n" and len(asked) == 1    # "for this session": asked once
    finally:
        askpass.close(ctx)
