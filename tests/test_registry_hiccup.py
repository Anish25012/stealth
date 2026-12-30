"""The downloaded broker list couldn't be read once: another program had it open (the desktop
review's finding C2)."""

import pathlib

from stealth.registry import loader, updater


def test_one_failed_read_is_not_remembered(tmp_path, monkeypatch):
    monkeypatch.setenv("STEALTH_HOME", str(tmp_path))
    packaged = loader.packaged_document()
    newer = {**packaged, "version": packaged["version"] + 1, "brokers": packaged["brokers"][:3]}
    import json

    where = tmp_path / "registry"
    where.mkdir()
    (where / "brokers.json").write_text(json.dumps(newer), "utf-8")
    (where / "brokers.json.sig").write_bytes(b"x")
    monkeypatch.setattr(updater.signing, "verify", lambda *a: True)
    monkeypatch.setattr(loader, "_loaded", None, raising=False)
    real, failed = pathlib.Path.read_bytes, []

    def once_in_use(self):
        if self == where / "brokers.json" and not failed:
            failed.append(1)
            raise PermissionError("in use by another program")
        return real(self)

    monkeypatch.setattr(pathlib.Path, "read_bytes", once_in_use)
    loader.load_registry(tmp_path / "none.json")  # this once, the built-in list is right
    assert failed
    assert len(loader.load_registry(tmp_path / "none.json")) == 3
