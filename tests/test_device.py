

def test_torch_modules_are_imported_ahead_and_a_failure_never_raises(monkeypatch, caplog):
    import importlib

    from app.transcription import device

    imported = []

    def fake_import(name):
        imported.append(name)
        if name == "torch._inductor.utils":
            raise ImportError("cannot import name 'IndentedBuffer'")

    monkeypatch.setattr(importlib, "import_module", fake_import)
    device.preload_torch_modules()
    assert imported == list(device.LAZY_TORCH_MODULES)
    assert "Could not import torch._inductor.utils" in caplog.text


def test_the_handler_and_the_worker_import_them_before_any_job():
    from pathlib import Path

    handler = Path("runpod/handler.py").read_text(encoding="utf-8")
    assert handler.index("preload_torch_modules()") < handler.index("BATCHER = get_batcher(")
    assert "preload_torch_modules()" in Path("app/worker/tasks.py").read_text(encoding="utf-8")
