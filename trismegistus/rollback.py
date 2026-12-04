"""Rollback: earlier versions of Trismegistus's code and of your config.yaml.

- Code: every ./install.sh saves a copy of the installed version (last 8 kept) in
  ~/.local/share/trismegistus/versions/. `trismegistus --rollback` puts the previous one back.
- Config: every launch saves config.yaml when it changed (last 15 kept) in
  ~/.trismegistus/config-history/. `trismegistus --rollback config` puts the previous one back.
Rolling back first saves what you have now, so a rollback can itself be undone the same way."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .config import home

PROJECT = Path(__file__).resolve().parent.parent          # editable install: the folder you unzipped
CODE_ITEMS = ("trismegistus", "tests", "pyproject.toml", "install.sh", "install.ps1", "install-offline.sh",
              "make-bundle.sh", "README.md", "gui", "install-gui.sh", "install-gui.ps1")
# installed by install-gui.sh, not code: never copied, hashed or removed by a rollback
INSTALLED = ("node_modules", "vendor", "__pycache__", ".pytest_cache")
KEEP_CODE, KEEP_CONFIG = 8, 15


def _versions_dir() -> Path:
    from .oscompat import data_dir
    d = data_dir() / "versions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _config_dir() -> Path:
    d = home() / "config-history"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for item in CODE_ITEMS:
        p = root / item
        files = [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.is_file()
                                               and not set(INSTALLED) & set(f.relative_to(root).parts)) if p.is_dir() else []
        for f in files:
            h.update(str(f.relative_to(root)).encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:16]


def _build(root: Path) -> str:
    try:
        for line in (root / "trismegistus" / "__init__.py").read_text().splitlines():
            if line.startswith("BUILD"):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return "unknown build"


def _code_versions() -> list[dict]:
    out = []
    for d in sorted(_versions_dir().iterdir()):
        meta = d / "version.json"
        if d.is_dir() and meta.is_file():
            try:
                out.append({**json.loads(meta.read_text()), "dir": d})
            except ValueError:
                pass
    return out


# The 2026-11-09 electron-gui build's rollback emptied a sub-folder, then looked inside it again: with
# trismegistus/tui that crashed half-way and left no code. Saved copies of that build are fixed in
# place (and their fingerprint updated), so rolling back to it gives a rollback that works.
_BROKEN_CLEAR = """        if child.is_dir():
            _clear(child)
            if not any(child.iterdir()):
                child.rmdir()
"""
_FIXED_CLEAR = """        if child.is_dir():
            _clear(child)
"""


def repair_saved_versions() -> int:
    fixed = 0
    for v in _code_versions():
        f = v["dir"] / "trismegistus" / "rollback.py"
        try:
            text = f.read_text(encoding="utf-8")
            if _BROKEN_CLEAR not in text or "def repair_saved_versions" in text:   # not this file itself
                continue
            f.write_text(text.replace(_BROKEN_CLEAR, _FIXED_CLEAR), encoding="utf-8")
            meta = v["dir"] / "version.json"
            data = json.loads(meta.read_text())
            data["hash"] = _tree_hash(v["dir"])
            meta.write_text(json.dumps(data))
            fixed += 1
        except (OSError, ValueError):
            continue
    return fixed


def snapshot_code(root: Path = PROJECT, quiet: bool = False) -> Path | None:
    """Save a copy of the code in *root* (skipped when the newest copy is identical)."""
    repair_saved_versions()
    digest = _tree_hash(root)
    versions = _code_versions()
    if versions and versions[-1]["hash"] == digest:
        return versions[-1]["dir"]
    dest = _versions_dir() / time.strftime("%Y%m%d-%H%M%S")
    dest.mkdir()
    for item in CODE_ITEMS:
        src = root / item
        if src.is_dir():
            shutil.copytree(src, dest / item, ignore=shutil.ignore_patterns(*INSTALLED))
        elif src.is_file():
            shutil.copy2(src, dest / item)
    (dest / "version.json").write_text(json.dumps({"hash": digest, "build": _build(root),
                                                   "saved": time.strftime("%Y-%m-%d %H:%M")}))
    for old in _code_versions()[:-KEEP_CODE]:
        shutil.rmtree(old["dir"], ignore_errors=True)
    if not quiet:
        print(f"Saved this version for rollback: {_build(root)}")
    return dest


STAGE = ".rollback-new"


def _swap_in(target: Path) -> bool:
    """Put *target*'s code in place. Everything is copied next to the current code first; only when
    that worked is the current code replaced, so a failed copy leaves the install as it was.
    Installed packages (gui/node_modules, gui/renderer/vendor) move into the new folder."""
    staged: dict[str, Path] = {}
    try:
        for item in CODE_ITEMS:
            src, new = target / item, PROJECT / (item + STAGE)
            _remove(new)
            if src.is_dir():
                shutil.copytree(src, new, ignore=shutil.ignore_patterns(*INSTALLED))
            elif src.is_file():
                shutil.copy2(src, new)
            else:
                continue
            staged[item] = new
    except OSError as e:
        for new in staged.values():
            _remove(new)
        _remove(PROJECT / (item + STAGE))
        print(f"Rollback stopped before changing anything: {e}")
        return False
    for item in CODE_ITEMS:
        p, new = PROJECT / item, staged.get(item)
        if new is not None and new.is_dir() and p.is_dir() and not p.is_symlink():
            for d in _installed_dirs(p):
                dest = new / d.relative_to(p)
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(d), str(dest))
        _remove(p)
        if new is not None:
            new.rename(p)
    return True


def _installed_dirs(root: Path) -> list[Path]:
    """The outermost node_modules / vendor folders under *root* (installed, not code)."""
    out: list[Path] = []
    for d in sorted(root.rglob("*")):
        if d.is_dir() and d.name in ("node_modules", "vendor") and not any(d.is_relative_to(o) for o in out):
            out.append(d)
    return out


def _remove(p: Path) -> None:
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    elif p.exists() or p.is_symlink():
        p.unlink()


def rollback_code(latest: bool = False, number: int = 0) -> int:
    """Previous version, or with latest=True the newest saved one (undoes a rollback), or version
    *number* as numbered by --rollback list."""
    repair_saved_versions()
    current = _tree_hash(PROJECT)
    versions = _code_versions()
    if number:
        if not 1 <= number <= len(versions):
            print(f"No version {number}: trismegistus --rollback list shows 1 to {len(versions)}.")
            return 1
        if versions[number - 1]["hash"] == current:
            print("That version is the one running.")
            return 1
        older = [versions[number - 1]]
    elif latest:
        if not versions or versions[-1]["hash"] == current:
            print("Already on the newest saved version.")
            return 1
        older = [versions[-1]]
    else:
        idx = next((i for i, v in enumerate(versions) if v["hash"] == current), len(versions))
        older = [v for v in versions[:idx] if v["hash"] != current]
    if older:
        target, label = older[-1]["dir"], f"{older[-1]['build']} (installed {older[-1]['saved']})"
    else:
        bak = PROJECT.with_name(PROJECT.name + ".bak")
        if not (bak / "trismegistus").is_dir():
            print("No earlier version saved yet (each ./install.sh saves one from now on).")
            return 1
        target, label = bak, f"{_build(bak)} (from {bak})"
    if not any(v["hash"] == current for v in versions):
        snapshot_code(quiet=True)  # keep what is replaced, so `--rollback latest` can bring it back
    if not _swap_in(target):
        return 1
    # reinstall into the same venv so dependencies match that version
    if sys.prefix != sys.base_prefix:  # inside Trismegistus's venv: match that version's dependencies
        wheels = PROJECT / "vendor" / "wheels"
        if wheels.is_dir():  # offline bundle: the pinned wheels, nothing from the internet
            subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--no-index", "--find-links",
                            str(wheels), "--no-build-isolation", "-e", str(PROJECT)], check=False,
                           env={**os.environ, "PYTHONWARNINGS": "ignore"})
        elif shutil.which("uv"):
            subprocess.run(["uv", "pip", "install", "--quiet", "-e", str(PROJECT)], check=False,
                           env={**os.environ, "VIRTUAL_ENV": sys.prefix})
        else:
            subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "-e", str(PROJECT)], check=False)
    print(f"Rolled back the code to {label}. Restart Trismegistus.")
    return 0


# ── config ───────────────────────────────────────────────────────────────
def _config_versions(path: Path | None = None) -> list[Path]:
    """The saved versions of one config file (config.yaml unless PATH names another, e.g. --config
    inferssd.yaml): each file has its own history, so rolling one back never brings in another's."""
    stem = Path(path).stem if path else "config"
    return sorted(v for v in _config_dir().glob(f"{stem}-*.yaml")
                  if v.stem[len(stem) + 1:][:8].isdigit())


def snapshot_config(path: Path) -> None:
    """Keep a copy of this config file whenever it changed since its last copy."""
    try:
        text = path.read_text()
    except OSError:
        return
    versions = _config_versions(path)
    if versions and versions[-1].read_text() == text:
        return
    name = f"{Path(path).stem}-{time.strftime('%Y%m%d-%H%M%S')}.yaml"
    (_config_dir() / name).write_text(text)
    for old in _config_versions(path)[:-KEEP_CONFIG]:
        old.unlink(missing_ok=True)


def rollback_config(path: Path) -> int:
    snapshot_config(path)
    current = path.read_text() if path.is_file() else ""
    older = [v for v in _config_versions(path) if v.read_text() != current]
    if not older:
        print("No earlier config saved yet (one is saved at each launch where config.yaml changed).")
        return 1
    target = older[-1]
    path.write_text(target.read_text())
    snapshot_config(path)
    (home() / "logs" / "server-tuning.json").unlink(missing_ok=True)  # re-check what fits
    stamp = target.stem[len(Path(path).stem) + 1:]
    print(f"{Path(path).name} restored to the version saved {stamp[:4]}-{stamp[4:6]}-{stamp[6:8]} "
          f"{stamp[9:11]}:{stamp[11:13]}. Restart Trismegistus.")
    return 0


def _autostarts(text: str) -> tuple[bool, dict]:
    """Whether a config file makes Trismegistus start its own llama-server, and its server section."""
    import yaml
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return False, {}
    if not isinstance(data, dict):
        return False, {}
    srv = data.get("server") if isinstance(data.get("server"), dict) else {}
    model = data.get("model") if isinstance(data.get("model"), dict) else {}
    own = srv.get("autostart", True) is not False and str(model.get("base_url") or "auto").strip().lower() == "auto"
    return own, srv


def restore_autostart(path: Path) -> int:
    """Put back the newest saved config that starts its own llama-server (any file's history: the saves
    from before each file had its own were mixed). The current one is saved first: --rollback config undoes."""
    current = path.read_text() if path.is_file() else ""
    own, srv = _autostarts(current)
    if own:
        print(f"{path} already starts its own llama-server ({srv.get('model_path', 'the default model')}, "
              f"port {srv.get('port', 8091)}). Nothing changed.")
        return 0
    saved = sorted(_config_dir().glob("*.yaml"), key=lambda v: v.stat().st_mtime, reverse=True)
    target = next((v for v in saved if _autostarts(v.read_text())[0]), None)
    if target is None:
        print(f"No saved version of a config that starts its own llama-server. Edit {path}: set "
              "server.autostart: true and model.base_url: auto, and check server.model_path.")
        return 1
    snapshot_config(path)
    text = target.read_text()
    path.write_text(text)
    snapshot_config(path)
    (home() / "logs" / "server-tuning.json").unlink(missing_ok=True)  # re-check what fits
    _, srv = _autostarts(text)
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(target.stat().st_mtime))
    print(f"{path} restored to the version saved {when}: Trismegistus starts its own llama-server again "
          f"({srv.get('model_path', 'the default model')}, port {srv.get('port', 8091)}).\n"
          "Undo with: trismegistus --rollback config")
    return 0


def list_versions(config_path: Path) -> int:
    current = _tree_hash(PROJECT)
    print("Code versions (newest last):")
    for n, v in enumerate(_code_versions(), 1):
        print(f"  {n:>2}. {v['saved']}  {v['build']}{'   ← running' if v['hash'] == current else ''}")
    print(f"\n{config_path.name} versions (newest last):")
    now = config_path.read_text() if config_path.is_file() else ""
    for v in _config_versions(config_path):
        print(f"  {v.stem[len(config_path.stem) + 1:]}{'   ← current' if v.read_text() == now else ''}")
    print("\ntrismegistus --rollback          previous code version\n"
          "trismegistus --rollback latest   newest saved code version (undo a rollback)\n"
          "trismegistus --rollback <n>      code version n from this list\n"
          "trismegistus --rollback config   previous config.yaml")
    return 0
