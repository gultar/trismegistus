"""Skins: every skin is complete, the saved one is applied at start, /skin and the F8 menu switch, preview and
save, Esc goes back, and returning to lapis restores the original look exactly."""
import asyncio
import re

from trismegistus.config import load_config
from trismegistus.tools import REGISTRY
from trismegistus.tui import skins, widgets
from trismegistus.tui.app import HermesApp

HEX = re.compile(r"^#[0-9a-f]{6}$")


def test_every_skin_has_every_colour():
    for skin in skins.SKINS.values():
        assert set(skin.palette) >= set(skins.BASE), skin.name
        assert all(HEX.match(v) for v in skin.palette.values()), skin.name
        assert all(HEX.match(v) for v in skin.stages), skin.name
    assert skins.SKINS["lapis"].palette == skins.BASE


def _app(tmp_path, monkeypatch, ui=""):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    cfgf = tmp_path / "config.yaml"
    cfgf.write_text("ui:\n  theme: hermes\n" + ui)
    return HermesApp(load_config(str(cfgf)), cwd=str(tmp_path), start_server=False), cfgf


def _bg(app) -> str:
    c = app.screen.styles.background
    return f"#{c.r:02x}{c.g:02x}{c.b:02x}"


def test_saved_skin_is_applied_at_start(tmp_path, monkeypatch):
    app, _ = _app(tmp_path, monkeypatch, "  skin: smaragdina\n  skin_symbols: alchemical\n")

    async def go():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.2)
            assert app.theme == "skin-smaragdina"
            assert _bg(app) == skins.SKINS["smaragdina"].palette["bg"]
            assert widgets.BRONZE == skins.SKINS["smaragdina"].palette["accent"]
            assert REGISTRY["terminal"].emoji == "🜂"
            skins.apply(app, "lapis", "off")
            await pilot.pause(0.1)
            assert _bg(app) == skins.BASE["bg"] and widgets.BRONZE == skins.BASE["accent"]
            assert REGISTRY["terminal"].emoji == "💻"
    asyncio.run(asyncio.wait_for(go(), 30))


def test_command_switches_and_saves(tmp_path, monkeypatch):
    app, cfgf = _app(tmp_path, monkeypatch)

    async def go():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.2)
            assert app.theme == "skin-lapis"
            await app._command("/skin rubedo")
            await pilot.pause(0.1)
            assert app.theme == "skin-rubedo" and _bg(app) == skins.SKINS["rubedo"].palette["bg"]
            await app._command("/skin symbols alchemical")
            assert REGISTRY["read_file"].emoji == "🜄"
            await app._command("/skin lapis")
            await app._command("/skin symbols off")
    asyncio.run(asyncio.wait_for(go(), 30))
    text = cfgf.read_text()
    assert "skin: lapis" in text and "skin_symbols: off" in text and "theme: hermes" in text


def test_menu_previews_cancels_and_keeps(tmp_path, monkeypatch):
    app, cfgf = _app(tmp_path, monkeypatch)

    async def go():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.2)
            await pilot.press("f8")
            await pilot.pause(0.2)
            assert type(app.screen).__name__ == "SkinScreen"
            await pilot.press("down")                       # lapis -> smaragdina, previewed at once
            await pilot.pause(0.1)
            assert app._skin_state.skin == "smaragdina"
            await pilot.press("escape")                     # back to what it was, nothing saved
            await pilot.pause(0.1)
            assert app._skin_state.skin == "lapis" and "skin:" not in cfgf.read_text()
            await pilot.press("f8")
            await pilot.pause(0.2)
            await pilot.press("down", "down", "enter")      # nigredo, kept
            await pilot.pause(0.2)
            assert app._skin_state.skin == "nigredo" and type(app.screen).__name__ != "SkinScreen"
            skins.apply(app, "lapis", "off")
    asyncio.run(asyncio.wait_for(go(), 30))
    assert "skin: nigredo" in cfgf.read_text()


def test_header_takes_the_stage_colour_and_gives_it_back(tmp_path, monkeypatch):
    app, _ = _app(tmp_path, monkeypatch, "  skin: albedo\n")

    async def go():
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.2)
            header = app.query_one(widgets.HeaderBar)
            seen = []
            orig = widgets.Text.append

            def spy(self, text, style=None, *a, **k):
                seen.append(str(style))
                return orig(self, text, style, *a, **k)
            monkeypatch.setattr(widgets.Text, "append", spy)
            app._skin_state.hint_base = "Writing…"
            header.render_state("m", "ready", 1, 10, 0.0, "~", True, "smart")
            monkeypatch.setattr(widgets.Text, "append", orig)
            assert any(skins.SKINS["albedo"].stages[3] in s for s in seen)       # rubedo while writing
            assert widgets.BRONZE == skins.SKINS["albedo"].palette["accent"]       # given back after
            skins.apply(app, "lapis", "off")
    asyncio.run(asyncio.wait_for(go(), 30))
