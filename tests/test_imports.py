import compileall
import importlib
import os


def test_every_module_compiles():
    root = os.path.join(os.path.dirname(__file__), "..", "app")
    assert compileall.compile_dir(root, quiet=1, force=True)


def test_web_app_imports(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "x.db"))
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    import app.main as m
    importlib.reload(m)
    assert m.app.title.startswith("Brahma")
