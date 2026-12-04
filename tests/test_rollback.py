"""Code and config rollback."""
import shutil
from pathlib import Path

from trismegistus import rollback


def _project(tmp_path, build):
    root = tmp_path / "proj" / "trismegistus"
    pkg = root / "trismegistus"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f'BUILD = "{build}"\n')
    (root / "install.sh").write_text("echo\n")
    return root


def test_code_rollback_and_undo(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    root = _project(tmp_path, "v1")
    monkeypatch.setattr(rollback, "PROJECT", root)
    rollback.snapshot_code(root, quiet=True)            # install of v1
    (root / "trismegistus" / "__init__.py").write_text('BUILD = "v2"\n')
    import time; time.sleep(1.1)
    rollback.snapshot_code(root, quiet=True)            # install of v2
    assert rollback.rollback_code() == 0
    assert 'v1' in (root / "trismegistus" / "__init__.py").read_text()
    assert rollback.rollback_code(latest=True) == 0
    assert 'v2' in (root / "trismegistus" / "__init__.py").read_text()


def test_config_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    cfg = tmp_path / "home" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("server:\n  n_cpu_moe: 39\n")
    rollback.snapshot_config(cfg)                       # a launch
    import time; time.sleep(1.1)
    cfg.write_text("server:\n  n_cpu_moe: 99\n")
    rollback.snapshot_config(cfg)                       # next launch
    assert rollback.rollback_config(cfg) == 0
    assert "39" in cfg.read_text()


def test_rollback_keeps_installed_gui_packages(tmp_path, monkeypatch):
    """gui/node_modules is installed, not code: never snapshotted, hashed or removed by a rollback."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    root = _project(tmp_path, "v1")
    (root / "gui" / "node_modules" / "electron").mkdir(parents=True)
    (root / "gui" / "node_modules" / "electron" / "big.bin").write_text("x")
    (root / "gui" / "main.js").write_text("v1")
    monkeypatch.setattr(rollback, "PROJECT", root)
    rollback.snapshot_code(root, quiet=True)
    (root / "gui" / "main.js").write_text("v2")
    import time; time.sleep(1.1)
    rollback.snapshot_code(root, quiet=True)
    snaps = list((tmp_path / "data").rglob("node_modules"))
    assert snaps == []
    assert rollback.rollback_code() == 0
    assert (root / "gui" / "main.js").read_text() == "v1"
    assert (root / "gui" / "node_modules" / "electron" / "big.bin").exists()


def test_rollback_with_subfolders_and_a_failed_copy(tmp_path, monkeypatch):
    """Nested code folders (trismegistus/tui) are replaced whole; if copying the old version fails,
    nothing is changed."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    root = _project(tmp_path, "v1")
    (root / "trismegistus" / "tui").mkdir()
    (root / "trismegistus" / "tui" / "app.py").write_text("v1 app")
    (root / "trismegistus" / "tui" / "old_only.py").write_text("x")
    monkeypatch.setattr(rollback, "PROJECT", root)
    rollback.snapshot_code(root, quiet=True)
    import time; time.sleep(1.1)
    (root / "trismegistus" / "__init__.py").write_text('BUILD = "v2"\n')
    (root / "trismegistus" / "tui" / "old_only.py").unlink()
    (root / "trismegistus" / "tui" / "app.py").write_text("v2 app")
    (root / "trismegistus" / "tui" / "new_only.py").write_text("y")
    rollback.snapshot_code(root, quiet=True)
    # a copy that fails half-way changes nothing
    real = shutil.copytree
    monkeypatch.setattr(rollback.shutil, "copytree", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert rollback.rollback_code() == 1
    assert (root / "trismegistus" / "tui" / "app.py").read_text() == "v2 app"
    assert not list(root.glob("*.rollback-new"))
    monkeypatch.setattr(rollback.shutil, "copytree", real)
    assert rollback.rollback_code() == 0
    assert (root / "trismegistus" / "tui" / "app.py").read_text() == "v1 app"
    assert (root / "trismegistus" / "tui" / "old_only.py").exists()
    assert not (root / "trismegistus" / "tui" / "new_only.py").exists()
    assert not list(root.glob("*.rollback-new"))
    assert rollback.rollback_code(latest=True) == 0
    assert (root / "trismegistus" / "tui" / "new_only.py").exists()


def test_saved_gui_build_rollback_is_repaired(tmp_path, monkeypatch):
    """A saved copy of the electron-gui build has its broken rollback fixed, with a matching fingerprint."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    root = _project(tmp_path, "electron-gui")
    (root / "trismegistus" / "rollback.py").write_text("def _clear(folder):\n    for child in folder.iterdir():\n"
                                                      + rollback._BROKEN_CLEAR)
    monkeypatch.setattr(rollback, "PROJECT", root)
    saved = rollback.snapshot_code(root, quiet=True)
    assert rollback.repair_saved_versions() == 1
    text = (saved / "trismegistus" / "rollback.py").read_text()
    assert "child.rmdir()" not in text and rollback._FIXED_CLEAR in text
    import json
    assert json.loads((saved / "version.json").read_text())["hash"] == rollback._tree_hash(saved)
    assert rollback.repair_saved_versions() == 0
    # a saved copy of this version (whose rollback.py holds the pattern as text) is left alone
    import time; time.sleep(1.1)
    shutil.copy2(rollback.__file__, root / "trismegistus" / "rollback.py")
    current = rollback.snapshot_code(root, quiet=True)
    before = (current / "trismegistus" / "rollback.py").read_text()
    assert rollback.repair_saved_versions() == 0
    assert (current / "trismegistus" / "rollback.py").read_text() == before


def test_each_config_file_has_its_own_history(tmp_path, monkeypatch):
    """Launching with --config inferssd.yaml (or --set on it) must never give config.yaml InferSSD's
    settings on `trismegistus --rollback config`."""
    import time
    from trismegistus import rollback
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    main, other = tmp_path / "home" / "config.yaml", tmp_path / "home" / "inferssd.yaml"
    main.parent.mkdir(parents=True, exist_ok=True)
    stamps = iter(f"20261117-1400{n:02d}" for n in range(60))
    monkeypatch.setattr(rollback.time, "strftime", lambda fmt: next(stamps))
    main.write_text("server:\n  autostart: true\n")
    rollback.snapshot_config(main)
    other.write_text("server:\n  autostart: false\n  port: 8080\n")
    rollback.snapshot_config(other)
    other.write_text("server:\n  autostart: false\n  port: 8080\nagent:\n  disabled_tools: [terminal]\n")
    rollback.snapshot_config(other)
    main.write_text("server:\n  autostart: true\n  port: 8092\n")
    assert rollback.rollback_config(main) == 0
    assert main.read_text() == "server:\n  autostart: true\n"
    assert rollback.rollback_config(other) == 0
    assert other.read_text() == "server:\n  autostart: false\n  port: 8080\n"
    assert [v.name.split("-2")[0] for v in rollback._config_versions(main)] == ["config"] * 3
    assert all(v.name.startswith("inferssd-2") for v in rollback._config_versions(other))


def test_restore_autostart_after_config_yaml_got_inferssds_settings(tmp_path, monkeypatch, capsys):
    import os
    from trismegistus import rollback
    from trismegistus.__main__ import main
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    hist = tmp_path / "home" / "config-history"
    hist.mkdir(parents=True)
    qwen36 = "server:\n  autostart: true\n  port: 8091\n  model_path: /mnt/Models/Qwen3.6-35B-A3B-UD-IQ4_XS.gguf\n"
    ext = "server:\n  autostart: false\n  port: 8080\nmodel:\n  name: Qwen3.8-Flash-Next\n"
    for n, (name, text) in enumerate([("config-20261117-100000.yaml", qwen36),        # old mixed history
                                      ("config-20261117-110000.yaml", ext)]):
        (hist / name).write_text(text)
        os.utime(hist / name, (1_800_000_000 + n, 1_800_000_000 + n))
    cfg = tmp_path / "home" / "config.yaml"
    cfg.write_text(ext)
    assert main(["--restore-autostart"]) == 0
    assert cfg.read_text() == qwen36
    out = capsys.readouterr().out
    assert "Qwen3.6-35B-A3B" in out and "port 8091" in out and "--rollback config" in out
    assert main(["--restore-autostart"]) == 0 and "Nothing changed" in capsys.readouterr().out
    assert main(["--rollback", "config"]) == 0 and cfg.read_text() == ext      # undo works
