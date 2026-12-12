import asyncio
import base64
import io
from pathlib import Path

import pytest
from PIL import Image, ImageColor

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

    def fake(url, headers, payload, cancelled=None):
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


def test_generated_covers_have_stable_show_colors_across_shapes():
    """同剧所有本地模板沿用固定配色；多部剧分散到不同色系。"""

    def top_left(kind, show):
        return artwork.cover(kind, "卷一", show).getpixel((0, 0))

    assert len({top_left(kind, "图解数学") for kind in artwork.SIZES}) == 1
    assert top_left("poster", "图解数学") == top_left("poster", "图解数学")
    assert len({top_left("episode", f"课程 {n}") for n in range(32)}) >= 9


def capture_titles(monkeypatch):
    """记录最终绘制的文字及其真实字形边界。"""
    calls = []
    original = artwork.ImageDraw.ImageDraw.text

    def record(draw, xy, text, *args, **kwargs):
        bbox = draw.textbbox(xy, text, font=kwargs["font"], anchor=kwargs.get("anchor"))
        calls.append((text, bbox, kwargs["fill"]))
        return original(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(artwork.ImageDraw.ImageDraw, "text", record)
    return calls


@pytest.mark.parametrize(
    "kind,min_height", [("poster", 75), ("season", 75), ("episode", 47), ("fanart", 61)]
)
def test_short_cjk_title_uses_large_visible_glyphs(kind, min_height, monkeypatch):
    """短标题在竖版和横版图上均具有足够大的实绘字高。"""
    calls = capture_titles(monkeypatch)
    artwork.cover(kind, "力学", "物理")
    assert "".join(text for text, _, _ in calls) == "力学"
    _, top, _, bottom = calls[0][1]
    assert bottom - top >= min_height


@pytest.mark.parametrize("kind", artwork.SIZES)
def test_long_titles_wrap_inside_safe_margins(kind, monkeypatch):
    """中等长度的混合标题完整换行，超长无空格标题也保留安全边距。"""
    calls = capture_titles(monkeypatch)
    for title in [
        "深入理解数学概念：从图形到Python编程实践",
        "基础数学" * 90 + "A" * 50,
    ]:
        calls.clear()
        image = artwork.cover(kind, title, "数学")
        assert len(calls) > 1
        result = "".join(text for text, _, _ in calls)
        if title.startswith("深入"):
            assert result == title
        else:
            assert result.endswith("…")
        for _, (left, top, right, bottom), _ in calls:
            assert image.width * 0.04 <= left < right <= image.width * 0.96
            assert image.height * 0.04 <= top < bottom <= image.height * 0.96


def luminance(rgb):
    """
    计算 sRGB 颜色的相对亮度以核对封面字色与衬底。
    """
    linear = [
        v / 3294.6 if v <= 10 else ((v / 255 + 0.055) / 1.055) ** 2.4 for v in rgb
    ]
    return sum(v * weight for v, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def test_ai_background_protects_picture_and_keeps_every_title_line_legible(monkeypatch):
    """明亮背景的上部画面保持原色，所有标题行的衬底提供足够对比度。"""
    background = Image.new("RGB", (640, 360), (250, 255, 245))
    title = "线性代数与几何直观：从坐标到空间变换的完整推导"
    calls = capture_titles(monkeypatch)
    im = artwork.cover("episode", title, "数学", background)
    assert im.getpixel((3, 3)) == background.getpixel((3, 3))
    assert background.getpixel((3, 300)) == (250, 255, 245)
    for _, (_, top, _, _), ink in calls:
        ink = ImageColor.getrgb(ink) if isinstance(ink, str) else ink
        backdrop = im.getpixel((3, top))
        assert (luminance(ink) + 0.05) / (luminance(backdrop) + 0.05) >= 4.5


def test_source_thumbnail_and_video_frame_remain_image_only(tmp_path, monkeypatch):
    """自带分集缩略图优先于视频截帧，二者均原样返回。"""
    source = tmp_path / "input" / ROW["rel"]
    source.parent.mkdir(parents=True)
    source.touch()
    task = {"source": str(tmp_path / "input"), "target": str(tmp_path / "output")}
    actual_frame = Image.new("RGB", (72, 40), "green")
    monkeypatch.setattr(artwork, "frame", lambda *_: actual_frame)
    assert artwork.local_image(task, ROW, source, source, "episode") is actual_frame
    thumb = source.with_name(source.stem + "-thumb.png")
    original = Image.new("RGB", (35, 17), "blue")
    original.save(thumb)
    pic = artwork.local_image(task, ROW, source, source, "episode")
    assert pic.size == original.size and pic.tobytes() == original.tobytes()


def test_episode_fallback_crops_season_art_above_its_existing_caption(
    tmp_path, monkeypatch
):
    """竖版季海报回退为横图时使用上半部画面，避开已排过字的下半部。"""
    source = tmp_path / "input" / ROW["rel"]
    source.parent.mkdir(parents=True)
    source.touch()
    task = {"source": str(tmp_path / "input"), "target": str(tmp_path / "output")}
    poster = Path(task["target"]) / artwork.locations(ROW)["season"]
    poster.parent.mkdir(parents=True)
    tagged = Image.new("RGB", (600, 900), (45, 86, 103))
    artwork.ImageDraw.Draw(tagged).rectangle((0, 350, 599, 899), fill=(235, 214, 72))
    tagged.save(poster)
    monkeypatch.setattr(artwork, "frame", lambda *_: None)
    pic = artwork.local_image(task, ROW, source, source, "episode")
    red, green, blue = pic.getpixel((4, 150))
    assert blue > green > red


def test_graphic_accent_remains_darker_than_overlapping_long_title(monkeypatch):
    """跨到装饰色带上的标题仍有足够对比度。"""
    observed = []

    def inspect(draw, xy, text, font, fill, anchor):
        bounds = draw.textbbox(xy, text, font=font, anchor=anchor)
        observed.append((ImageColor.getrgb(fill), bounds))

    monkeypatch.setattr(artwork.ImageDraw.ImageDraw, "text", inspect)
    picture = artwork.cover("episode", "国" * 40, "小学奥数")
    assert observed
    for ink, bounds in observed:
        background = tuple(high for _, high in picture.crop(bounds).getextrema())
        assert (luminance(ink) + 0.05) / (luminance(background) + 0.05) >= 4.5


@pytest.mark.parametrize("kind", ["poster", "season"])
def test_only_generated_cover_matches_exact_published_jpeg(tmp_path, kind):
    """验证完整模板编码，保留重编码、手工修改、非目标路径与缺失文件。"""
    task = {"target": str(tmp_path)}
    dest = tmp_path / artwork.locations(ROW)[kind]
    dest.parent.mkdir(parents=True)
    cover = artwork.cover(kind, artwork.title_of(kind, ROW), ROW["show"])
    artwork.save_jpeg(cover, tmp_path).rename(dest)
    assert artwork.is_generated_cover(task, ROW, kind, dest)
    wrong = dest.with_name("other.jpg")
    wrong.write_bytes(dest.read_bytes())
    assert not artwork.is_generated_cover(task, ROW, kind, wrong)
    with dest.open("ab") as file:
        file.write(b"hand edited metadata")
    assert not artwork.is_generated_cover(task, ROW, kind, dest)
    cover.save(dest, "JPEG", quality=80)
    assert not artwork.is_generated_cover(task, ROW, kind, dest)
    artwork.ImageDraw.Draw(cover).rectangle((80, 50, 150, 100), fill="red")
    artwork.save_jpeg(cover, tmp_path).replace(dest)
    assert not artwork.is_generated_cover(task, ROW, kind, dest)
    dest.unlink()
    assert not artwork.is_generated_cover(task, ROW, kind, dest)
    dest.symlink_to(wrong)
    assert not artwork.is_generated_cover(task, ROW, kind, dest)


def test_currently_missing_source_art_cannot_be_adopted_as_generated(tmp_path):
    """源图搬离后，已有海报仍须保留。"""
    task = {"source": str(tmp_path / "input"), "target": str(tmp_path / "library")}
    source = Path(task["source"]) / ROW["rel"]
    poster = Path(task["source"]) / ROW["show"] / "poster.jpg"
    poster.parent.mkdir(parents=True)
    Image.new("RGB", artwork.SIZES["poster"], "#376686").save(poster)
    copied = artwork.local_image(task, ROW, source, source, "poster")
    dest = Path(task["target"]) / artwork.locations(ROW)["poster"]
    dest.parent.mkdir(parents=True)
    artwork.save_jpeg(copied, tmp_path).rename(dest)
    poster.rename(tmp_path / "original.jpg")
    assert not artwork.is_generated_cover(task, ROW, "poster", dest)


def test_110_reference_uses_old_palette_layout_and_unifont_before_wqy(
    tmp_path, monkeypatch
):
    """用 1.1.0 单行海报的固定坐标、配色和字体顺序独立构造旧版样本。"""
    from PIL import ImageDraw, ImageFont, ImageOps

    # 固定两套可区分的替代字形，使测试不依赖运行机器安装的中文字体。
    old_font, other_font = (
        ImageFont.load_default(size=39),
        ImageFont.load_default(size=20),
    )
    truetype = ImageFont.truetype

    def load_font(path, size, *args, **kwargs):
        if isinstance(path, str):
            if "NotoSansCJK" in path:
                raise OSError("No Noto")
            if "unifont.otf" in path:
                return old_font
            if "wqy-zenhei" in path:
                return other_font
        return truetype(path, size, *args, **kwargs)

    monkeypatch.setattr(artwork, "_font", artwork._font.__wrapped__)
    monkeypatch.setattr(ImageFont, "truetype", load_font)
    gradient = Image.linear_gradient("L").resize((600, 900))
    im = ImageOps.colorize(gradient, (55, 66, 118), (15, 18, 33))
    draw = ImageDraw.Draw(im)
    for i in range(5):
        x = 288 + i * 48
        draw.arc((x - 300, -495, x + 390, 585), 25, 165, fill=(100, 111, 163), width=3)
    draw.line((42, 793, 92, 793), fill=(221, 211, 157), width=3)
    draw.text((42, 805), "专题", font=old_font, fill="white")
    task = {"target": str(tmp_path)}
    dest = tmp_path / artwork.locations(ROW)["poster"]
    dest.parent.mkdir(parents=True)
    im.save(dest, "JPEG", quality=88, optimize=True)
    assert artwork.is_generated_cover(task, ROW, "poster", dest)


def test_series_covers_request_native_title_and_keep_all_four_edges(monkeypatch, tmp_path):
    from app.plugins.localseriesorganizer.cover_draft import CoverDraft
    requests = []
    def provider(url, headers, payload, cancelled=None):
        requests.append(payload)
        size = (144, 81) if len(requests) == 2 else (80, 120)
        canvas = Image.new("RGB", size, "green")
        from PIL import ImageDraw
        ImageDraw.Draw(canvas).rectangle((0, 0, size[0]-1, size[1]-1), outline="red", width=5)
        result = io.BytesIO()
        canvas.save(result, "PNG")
        return {"data":[{"b64_json":base64.b64encode(result.getvalue()).decode()}]}
    monkeypatch.setattr(artwork, "request_image_json", provider)
    draft = CoverDraft(("binding",), ["自然笔记"], "test")
    draft.generate({"ai_url":"https://example.test/v1", "ai_model":"gpt-image-1"}, "gold watercolor",
                   ["自然笔记"], lambda *args:None, lambda:False)
    assert len(requests) == 2 and requests[0]["size"] != requests[1]["size"]
    assert all("自然笔记" in r["prompt"] and "gold watercolor" in r["prompt"] and "No lettering" not in r["prompt"] for r in requests)
    for kind in ("poster", "fanart"):
        with Image.open(draft.files["自然笔记", kind]) as im:
            assert im.size == artwork.SIZES[kind]
            w, h = im.size
            for point in ((1,h//2), (w-2,h//2), (w//2,1), (w//2,h-2)):
                assert im.getpixel(point)[0] > 230


def test_rejected_wide_size_falls_back_without_changing_the_title_or_cropping(monkeypatch):
    from app.plugins.localseriesorganizer.cover_draft import fit_canvas
    raw = io.BytesIO()
    Image.new("RGB", (150, 100), "green").save(raw, "PNG")
    payloads = []
    def request(url, headers, payload, cancelled=None):
        payloads.append(payload)
        if len(payloads) == 1:
            raise artwork.UnsupportedImageSize("size")
        return {"data": [{"b64_json": base64.b64encode(raw.getvalue()).decode()}]}
    monkeypatch.setattr(artwork, "request_image_json", request)
    with artwork.generate({"ai_url":"https://example.test/v1", "ai_model":"gpt-image-1"}, "水彩", "fanart", title="自然笔记") as im:
        from PIL import ImageDraw
        ImageDraw.Draw(im).rectangle((0, 0, 149, 99), width=5, outline="red")
        canvas = fit_canvas(im, (160, 90))
        assert canvas.size == (160, 90) and canvas.getpixel((80,0))[0] > 230 and canvas.getpixel((80,89))[0] > 230
    assert [p["size"] for p in payloads] == ["1792x1024","1536x1024"]
    assert payloads[0]["prompt"] == payloads[1]["prompt"]

@pytest.mark.parametrize("failure,expected", [
    ("connect_timeout", "连接图像服务超时"),
    ("read_timeout", "等待图像服务返回图片超时"),
    ("connect_error", "无法连接图像服务"),
    ("http_error", "HTTP 500"),
    ("size", "不支持请求的尺寸"),
    ("ok", None),
])
def test_image_request_distinguishes_failures_without_retry(monkeypatch, failure, expected):
    httpx = artwork.httpx
    calls = []
    async def handle(request):
        calls.append(request)
        assert request.extensions["timeout"]["connect"] == 8
        assert request.extensions["timeout"]["read"] == 300
        assert request.headers["Authorization"] == "Bearer fixture"
        if failure == "ok":
            return httpx.Response(200, json={"data": ["image"]})
        if failure == "size":
            return httpx.Response(422, json={"error": {"param":"size"}})
        if failure == "http_error":
            return httpx.Response(500, json={"error": {"message":"private diagnostics"}})
        exception = {"connect_timeout": httpx.ConnectTimeout, "read_timeout": httpx.ReadTimeout,
                     "connect_error": httpx.ConnectError}[failure]
        raise exception("private diagnostics")
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    args = "https://images.test/generate", {"Authorization": "Bearer fixture"}, {"n": 1}
    if expected:
        with pytest.raises(ValueError, match=expected) as err:
            artwork.request_image_json(*args)
        assert "private diagnostics" not in str(err.value)
    else:
        assert artwork.request_image_json(*args) == {"data":["image"]}
    assert len(calls) == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_slow_image_can_be_cancelled_and_has_total_time_limit(monkeypatch, cancel):
    entered, closed = [], []
    async def slow(*args):
        entered.append(True)
        try:
            await asyncio.sleep(10)
        finally:
            closed.append(True)
    monkeypatch.setattr(artwork, "_image_response", slow)
    monkeypatch.setattr(artwork, "IMAGE_REQUEST_SECONDS", 2 if cancel else 0.05)
    with pytest.raises(InterruptedError if cancel else ValueError, match="已取消" if cancel else "等待图像服务"):
        artwork.request_image_json("https://images.test", {}, {}, lambda: cancel and bool(entered))
    assert entered == [True] and closed == [True]
