"""A loaded model must not be counted as "your apps" (GPU that shares the RAM: PS5, APUs)."""
from pathlib import Path

GIB = 1024 ** 3


def test_loaded_model_is_not_counted_as_apps(monkeypatch):
    from trismegistus import server
    avail, procs = [12.6], []

    class FakePath(type(Path())):
        def read_text(self, *a, **k):
            fake = {"/proc/77/comm": "llama-server\n", "/proc/77/status": "RssAnon:\t 204800 kB\n"}
            return fake[str(self)] if str(self) in fake else super().read_text(*a, **k)

    class FakeOs:
        listdir = staticmethod(lambda p: procs)

    class FakeCompat:
        IS_LINUX = True
        meminfo = staticmethod(lambda: {"MemTotal": int(14.1 * GIB), "MemAvailable": int(avail[0] * GIB)})

    monkeypatch.setattr(server, "Path", FakePath)
    monkeypatch.setattr(server, "os", FakeOs)
    monkeypatch.setattr(server, "oscompat", FakeCompat)
    monkeypatch.setattr(server, "_gtt_used", lambda: int(11.3 * GIB))
    monkeypatch.setattr(server, "_APPS_BASELINE", None)
    before = server._apps_ram()
    avail[0], procs[:] = 1.4, ["77"]                       # the model is now loaded in shared GPU memory
    assert server._apps_ram() == before
    monkeypatch.setattr(server, "_APPS_BASELINE", None)    # Trismegistus opened while a server was running
    assert 0.8 * GIB < server._apps_ram() < 1.6 * GIB
    avail[0], procs[:] = 11.0, []                          # measured again once no server runs
    assert abs(server._apps_ram() - 3.1 * GIB) < 0.01 * GIB
