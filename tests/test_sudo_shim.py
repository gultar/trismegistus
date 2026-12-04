"""Every sudo a command runs asks through Trismegistus's masked box (sudo -A), even written as `sudo -n`,
`sudo -S`, `sudo -nu root`, or behind timeout / env: some models write those, and sudo then failed with no
password box at all."""
import json
import os
import sys

import pytest

from trismegistus.config import load_config
from trismegistus.tools import askpass, terminal
from trismegistus.tools.base import ToolContext

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sudo + askpass")

# a "sudo" that refuses to run without -A and a password from the askpass helper, and logs its options
FAKE_SUDO = r"""#!/usr/bin/env bash
echo "args: $*" >> "$SUDO_LOG"
for x in "$@"; do case $x in -n|--non-interactive) echo "sudo: a password is required" >&2; exit 1 ;; esac; done
[ "$1" = -A ] || { echo "sudo: a terminal is required" >&2; exit 1; }
shift
while [ $# -gt 0 ]; do case $1 in -u) shift 2 ;; -*) shift ;; *) break ;; esac; done
pw=$("$SUDO_ASKPASS" "[sudo] password:") || { echo "sudo: no password was provided" >&2; exit 1; }
[ "$pw" = "s3cret" ] || { echo "sudo: 1 incorrect password attempt" >&2; exit 1; }
exec "$@"
"""


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "sudo").write_text(FAKE_SUDO)
    (bindir / "sudo").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("SUDO_LOG", str(tmp_path / "sudo.log"))
    asked = []
    cfg = load_config(str(tmp_path / "none.yaml"))
    cfg["agent"]["approvals"] = "off"
    c = ToolContext(cfg=cfg, home=tmp_path / "home", cwd=str(tmp_path), session_id="s",
                    approve=lambda cmd, reason: "once",
                    ask_secret=lambda prompt, command: (asked.append(command) or ("s3cret", False)))
    c.asked = asked
    yield c
    askpass.close(c)


@pytest.mark.parametrize("cmd", ["sudo -n echo ROOT-OK", "sudo -S echo ROOT-OK", "sudo -nS echo ROOT-OK",
                                 "sudo -nu root echo ROOT-OK", "sudo --non-interactive echo ROOT-OK",
                                 "timeout 20 sudo -n echo ROOT-OK", "env sudo echo ROOT-OK",
                                 "sudo echo ROOT-OK"])
def test_sudo_always_asks_in_the_box(ctx, tmp_path, cmd):
    res = terminal.terminal({"command": cmd}, ctx)
    assert "ROOT-OK" in res, res
    assert len(ctx.asked) == 1                               # the masked box was shown
    assert "s3cret" not in res and "s3cret" not in (tmp_path / "sudo.log").read_text()
    assert all(a.startswith("args: -A") for a in (tmp_path / "sudo.log").read_text().splitlines())


def test_cancelled_box_says_cancelled(ctx, tmp_path, monkeypatch):
    ctx.ask_secret = lambda prompt, command: (None, False)
    res = json.loads(terminal.terminal({"command": "sudo -n true"}, ctx))
    assert "cancelled" in json.dumps(res)
