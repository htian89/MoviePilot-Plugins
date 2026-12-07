import base64
import io
from pathlib import Path

import pytest
from PIL import Image

from app.plugins.localseriesorganizer import artwork

ROW = {
    "rel": "专题/第一季/第1课.mp4",
    "dest": "专题/Season 01/专题 - S01E01 - 第1课.mp4",
    "show": "专题",
    "season": 1,
    "episode": 1,
    "title": "折纸",
    "season_name": "第一季",
}


def test_offline_artwork_writes_only_to_scratch_and_keeps_user_poster(
    tmp_path, monkeypatch
):
    task = {
        "source": str(tmp_path / "source"),
        "target": str(tmp_path / "target"),
        "art": "local",
    }
    src = Path(task["source"]) / ROW["rel"]
    src.parent.mkdir(parents=True)
    src.touch()
    owned = Path(task["target"]) / "专题" / "poster.jpg"
    owned.parent.mkdir(parents=True)
    owned.write_bytes(b"untouched")
    stage = tmp_path / "stage"
    stage.mkdir()
    monkeypatch.setattr(artwork, "frame", lambda *a: None)
    result = artwork.local_art(task, ROW, src, src, stage)
    assert "专题/poster.jpg" not in result and len(result) == 3
    for out in result.values():
        assert out.parent == stage
        with Image.open(out) as im:
            assert im.format == "JPEG"
    assert owned.read_bytes() == b"untouched"


def test_image_data_validation_and_dimensions():
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "red").save(buf, "PNG")
    encoded = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    assert artwork.decode_image(encoded).size == (40, 30)
    with pytest.raises(ValueError):
        artwork.decode_image("data:text/plain;base64,IA==")


def test_provider_request_only_sends_approved_theme_and_no_redirect(monkeypatch):
    raw = io.BytesIO()
    Image.new("RGB", (64, 64)).save(raw, "PNG")
    captured = {}

    def fake(url, headers, payload):
        captured.update(url=url, headers=headers, payload=payload)
        return {"data": [{"b64_json": base64.b64encode(raw.getvalue()).decode()}]}

    monkeypatch.setattr(artwork, "request_image_json", fake)
    provider = {
        "ai_url": "http://image.test/v1",
        "ai_model": "test-model",
        "ai_key": "test-only",
    }
    im = artwork.generate(provider, "paper folding", "poster")
    assert im.size == (64, 64) and captured["url"].endswith("/v1/images/generations")
    assert (
        "paper folding" in captured["payload"]["prompt"]
        and ROW["rel"] not in captured["payload"]["prompt"]
    )


def test_failed_frame_reuses_existing_season_image(tmp_path, monkeypatch):
    source = tmp_path / "input" / ROW["rel"]
    source.parent.mkdir(parents=True)
    source.touch()
    target = tmp_path / "library"
    poster = target / artwork.locations(ROW)["season"]
    poster.parent.mkdir(parents=True)
    Image.new("RGB", (40, 60), "red").save(poster)
    monkeypatch.setattr(artwork, "frame", lambda *args: None)
    pic = artwork.local_image(
        {"source": str(tmp_path / "input"), "target": str(target)},
        ROW,
        source,
        source,
        "episode",
    )
    red, green, blue = pic.getpixel((4, 4))
    assert red > 200 and green < 20 and blue < 20
