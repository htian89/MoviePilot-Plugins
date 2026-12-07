from pathlib import Path
from time import monotonic, sleep

import pytest

from app.plugins.localseriesorganizer import runtime


def setup_job(tmp_path):
    source = tmp_path / "input"
    (source / "Show").mkdir(parents=True)
    (source / "Show" / "EP03 Video.mp4").write_bytes(b"test video")
    task = {
        "id": "one",
        "name": "Test",
        "source": str(source),
        "target": str(tmp_path / "library"),
    }
    return runtime.Engine(tmp_path / "private", {"tasks": [task]}), task


def finish(engine, name, **data):
    accepted = engine.start(name, {"task_id": "one", **data})
    assert accepted["ok"], accepted
    deadline = monotonic() + 20
    while monotonic() < deadline:
        job = engine.status()["job"]
        if job["status"] != "running":
            return job
        sleep(0.02)
    pytest.fail("job timed out")


def test_preview_identity_and_configuration_guard(tmp_path):
    engine, task = setup_job(tmp_path)
    assert finish(engine, "preview")["status"] == "done"
    preview = engine.status()["preview"]
    assert not Path(task["target"]).exists()
    (Path(task["source"]) / "Show" / "EP03 Video.mp4").write_bytes(b"another file")
    assert finish(engine, "execute", token=preview["token"])["status"] == "error"
    assert not Path(task["target"]).exists()
    assert not engine.start("execute", {"task_id": "one", "token": preview["token"]})[
        "ok"
    ]


def test_credential_bound_to_provider_and_hidden(tmp_path):
    config = {
        "tasks": [],
        "ai_url": "https://a.example/v1",
        "ai_model": "demo",
        "ai_key": "some-key",
    }
    engine = runtime.Engine(tmp_path, config)
    saved = engine.form()
    assert saved["ai_key"] == runtime.art.MASK
    assert "some-key" not in str(engine.status())
    changed = runtime.Engine(tmp_path, {**saved, "ai_url": "https://b.example/v1"})
    assert changed.form()["form_error"] and changed.form()["ai_url"] == config["ai_url"]
    again = runtime.Engine(tmp_path, saved)
    assert not again.form()["form_error"]
    assert again.config["ai_key"] == "some-key"


def test_publish_repeat_replace_and_rollback(tmp_path, monkeypatch):
    from PIL import Image

    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "frame", lambda *args: None)
    other = Path(task["source"]) / "Other"
    other.mkdir()
    (other / "EP01.mp4").write_bytes(b"other")
    finish(engine, "preview")
    first = finish(engine, "execute", token=engine.preview["token"], show="Show")
    assert first["result"]["written"] == 1
    assert not (Path(task["target"]) / "Other").exists()
    opts = {"task_id": "one", "show": "Show"}
    assert engine.poster(opts)["image"].startswith("data:image/jpeg;base64,")
    assert engine.poster(
        {**opts, "image": runtime.uri(Image.new("RGB", (10, 10), "green"))}, True
    )["ok"]
    finish(engine, "preview")
    repeat = finish(engine, "execute", token=engine.preview["token"], show="Show")
    assert not repeat["result"]["written"] and repeat["result"]["existing"] == 1
    assert not engine.start("rollback", {"task_id": "one", "run_id": "other-task"})[
        "ok"
    ]
    undo = finish(engine, "rollback", run_id=first["id"])
    assert undo["status"] == "done", undo
    assert (other / "EP01.mp4").exists()


def test_local_and_ai_images_survive_provider_failure(tmp_path, monkeypatch):
    from PIL import Image

    engine, task = setup_job(tmp_path)
    task = engine.config["tasks"][0]
    task.update(art="ai", ai_theme="paper", ai_limit=1)
    monkeypatch.setattr(runtime.art, "frame", lambda *args: None)
    calls = []

    def generate(config, theme, kind):
        calls.append(theme)
        if len(calls) > 1:
            raise ValueError("受限")
        return Image.new("RGB", (48, 48), "blue")

    monkeypatch.setattr(runtime.art, "generate", generate)
    finish(engine, "preview")
    result = finish(engine, "execute", token=engine.preview["token"])
    assert result["status"] == "done" and result["result"]["artwork"]["written"] == 1
    finish(engine, "preview")
    result = finish(engine, "execute", token=engine.preview["token"])
    assert result["status"] == "done" and result["result"]["art_errors"] == ["受限"]
    assert calls == ["paper", "paper"]


def test_manual_image_undo_restores_art_and_history(tmp_path, monkeypatch):
    from PIL import Image

    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "frame", lambda *a: None)
    finish(engine, "preview")
    finish(engine, "execute", token=engine.preview["token"])
    where = {"task_id": "one", "show": "Show"}
    before = engine.poster(where)["image"]
    uploaded = engine.poster(
        dict(where, image=runtime.uri(Image.new("RGB", (10, 10), "green"))), True
    )
    assert uploaded["ok"]
    run = uploaded["result"]["run_id"]
    assert engine.status()["history"][0]["kind"] == "art_replace"
    assert engine.poster(where)["image"] != before
    assert finish(engine, "rollback", run_id=run)["status"] == "done"
    assert engine.poster(where)["image"] == before


def test_simultaneous_timers_queue_each_task_once(tmp_path):
    engine, task = setup_job(tmp_path)
    task = engine.config["tasks"][0]
    task.update(interval=10)
    engine.job = {"status": "running"}
    for _ in range(3):
        assert engine.start("scheduled", {"task_id": "one"}) == {
            "ok": True,
            "queued": True,
        }
    assert list(engine.pending) == ["one"]
    engine.stop()
    assert not engine.pending


def test_manual_poster_leaves_ai_quota_available_for_season(tmp_path, monkeypatch):
    from PIL import Image

    engine, task = setup_job(tmp_path)
    task = engine.config["tasks"][0]
    task.update(art="ai", ai_theme="纸艺", ai_limit=1)
    external = Path(task["target"]) / "Show" / "poster.jpg"
    external.parent.mkdir(parents=True)
    Image.new("RGB", (4, 4), "red").save(external)
    original = external.read_bytes()
    monkeypatch.setattr(runtime.art, "frame", lambda *a: None)
    calls = []

    def generate(config, theme, kind):
        calls.append(kind)
        return Image.new("RGB", (4, 4), "green")

    monkeypatch.setattr(runtime.art, "generate", generate)
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    assert calls == ["season"] and external.read_bytes() == original


def test_market_installer_supplies_empty_dict_for_new_plugin(tmp_path):
    engine = runtime.Engine(tmp_path, {})
    assert engine.form()["tasks"] == [] and engine.form()["form_error"] == ""


def test_nas_inherited_file_mode_is_restricted_before_storing_a_key(
    tmp_path, monkeypatch
):
    import os
    import stat

    original = runtime.tempfile.NamedTemporaryFile

    def inherited(*args, **kwargs):
        handle = original(*args, **kwargs)
        os.fchmod(handle.fileno(), 0o755)
        return handle

    monkeypatch.setattr(runtime.tempfile, "NamedTemporaryFile", inherited)
    runtime.Engine(
        tmp_path,
        {"tasks": [], "ai_url": "https://images.example", "ai_key": "dummy-for-test"},
    )
    settings = tmp_path / "settings.json"
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    settings.chmod(0o755)
    runtime.Engine(tmp_path)
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
