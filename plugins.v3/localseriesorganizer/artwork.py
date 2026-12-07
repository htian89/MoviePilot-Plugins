"""Generate local NFO sidecar images and optionally request artwork for an approved topic."""

import base64
import binascii
import hashlib
import io
import json
import math
import subprocess
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageStat

LIMIT = 16 * 1024 * 1024
SIZES = {
    "poster": (600, 900),
    "season": (600, 900),
    "fanart": (960, 540),
    "episode": (640, 360),
}
COLORS = [(24, 81, 84), (116, 57, 51), (55, 66, 118), (45, 86, 64), (102, 72, 40)]
MASK = "••••••••"


def image_endpoint(value):
    value = str(value or "").strip().rstrip("/")
    parts = urlsplit(value)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("图像接口请填写不含凭据和查询参数的 HTTP(S) 地址")
    suffix = parts.path.rstrip("/")
    if not suffix.endswith("/images/generations"):
        suffix += "/images/generations" if suffix else "/v1/images/generations"
    return urlunsplit((parts.scheme, parts.netloc.lower(), suffix, "", ""))


def _load(data):
    if not data or len(data) > LIMIT:
        raise ValueError("图片为空或超过 16 MiB")
    try:
        with Image.open(io.BytesIO(data)) as im:
            if (
                im.format not in ("PNG", "JPEG", "WEBP")
                or im.width * im.height > 32_000_000
            ):
                raise ValueError("图片尺寸或格式不受支持")
            return ImageOps.exif_transpose(im).convert("RGB")
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("无法解码图片") from exc


def decode_image(uri):
    if not isinstance(uri, str) or len(uri) > LIMIT * 4 // 3 + 100:
        raise ValueError("图片数据过大或格式错误")
    head, sep, body = uri.partition(",")
    if not sep or head.lower() not in (
        "data:image/png;base64",
        "data:image/jpeg;base64",
        "data:image/webp;base64",
    ):
        raise ValueError("请选择 JPG、PNG 或 WebP 图片")
    try:
        return _load(base64.b64decode(body, validate=True))
    except binascii.Error as exc:
        raise ValueError("无效的图片编码") from exc


def _bounded(response, maximum):
    if not 200 <= response.status_code < 300:
        raise ValueError(f"图像服务返回 HTTP {response.status_code}")
    data = bytearray()
    for chunk in response.iter_content(64 * 1024):
        if len(data) + len(chunk) > maximum:
            raise ValueError("图像服务返回的数据过大")
        data.extend(chunk)
    return bytes(data)


def request_image_json(url, headers, payload):
    try:
        with requests.post(
            url,
            headers=headers,
            json=payload,
            stream=True,
            timeout=(8, 100),
            allow_redirects=False,
        ) as response:
            return json.loads(_bounded(response, LIMIT * 4 // 3 + 65536))
    except requests.RequestException:
        raise ValueError("连接图像服务失败或超时") from None


def generate(config, theme, kind):
    url = image_endpoint(config.get("ai_url"))
    model = str(config.get("ai_model") or "").strip()
    theme = str(theme or "").strip()
    if not model or not theme:
        raise ValueError("请先填写图像模型和允许发送的主题词")
    shape = (
        "vertical cover illustration"
        if kind in ("poster", "season")
        else "widescreen editorial illustration"
    )
    payload = {
        "model": model,
        "n": 1,
        "size": "1024x1024",
        "prompt": f"{shape}. Topic: {theme}. No lettering. Leave the lower quarter clear for a title.",
    }
    key = config.get("ai_key")
    hdr = {"Authorization": "Bearer " + key} if key else {}
    data = request_image_json(url, hdr, payload)
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise ValueError("图像服务没有返回图片")
    item = items[0]
    if item.get("b64_json"):
        return decode_image("data:image/png;base64," + item["b64_json"])
    link = item.get("url")
    if not isinstance(link, str):
        raise ValueError("图像结果缺少图片数据")
    remote, origin = urlsplit(link), urlsplit(url)
    if (
        remote.scheme not in ("http", "https")
        or not remote.hostname
        or remote.username
        or remote.password
        or (
            remote.scheme != "https"
            and (remote.scheme, remote.netloc) != (origin.scheme, origin.netloc)
        )
    ):
        raise ValueError("不支持图像服务返回的下载地址")
    try:
        # Download URLs may be hosted on a CDN. Never forward the API key.
        with requests.get(
            link, stream=True, timeout=(8, 35), allow_redirects=False
        ) as response:
            return _load(_bounded(response, LIMIT))
    except requests.RequestException:
        raise ValueError("下载生成的图片失败") from None


@lru_cache(maxsize=16)
def _font(size):
    candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/unifont/unifont.otf",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def cover(kind, title, group, background=None):
    w, h = SIZES[kind]
    color = COLORS[hashlib.sha256(group.encode()).digest()[0] % len(COLORS)]
    if background is None:
        gradient = Image.linear_gradient("L").resize((w, h))
        im = ImageOps.colorize(
            gradient, color, tuple(max(10, int(c * 0.28)) for c in color)
        )
        draw = ImageDraw.Draw(im)
        edge = tuple(min(255, c + 45) for c in color)
        for i in range(5):
            x = w * 0.48 + i * w * 0.08
            draw.arc(
                (x - w * 0.5, -h * 0.55, x + w * 0.65, h * 0.65),
                25,
                165,
                fill=edge,
                width=max(2, w // 160),
            )
    else:
        im = ImageOps.fit(
            background.convert("RGB"), (w, h), method=Image.Resampling.LANCZOS
        )
        shade = (
            Image.linear_gradient("L")
            .resize((w, h))
            .point(lambda v: int((v / 255) ** 2 * 195))
        )
        im.paste((11, 18, 23), (0, 0, w, h), shade)
    draw = ImageDraw.Draw(im)
    font = _font(round(w * 0.065))
    margin = w // 14
    # Wrap by measured width for CJK, mixed scripts and long unbroken filenames.
    lines = [""]
    for ch in title[:200]:
        if lines[-1] and draw.textlength(lines[-1] + ch, font=font) > w - 2 * margin:
            if len(lines) == 3:
                lines[-1] = lines[-1][:-1] + "…"
                break
            lines.append("")
        lines[-1] += ch
    line_height = round(w * 0.089)
    y = h - margin - line_height * len(lines)
    draw.line((margin, y - 12, margin + w // 12, y - 12), fill=(221, 211, 157), width=3)
    for line in lines:
        draw.text((margin, y), line, font=font, fill="white")
        y += line_height
    return im


def frame(source, duration=None):
    try:
        seconds = float(duration or 0)
        start = (
            min(90, max(0, seconds * 0.22))
            if math.isfinite(seconds) and seconds > 0
            else 3
        )
        for moment in (start, 0):
            cmd = [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-ss",
                str(moment),
                "-i",
                str(source),
                "-map",
                "0:V:0",
                "-frames:v",
                "1",
                "-vf",
                "scale=640:360:force_original_aspect_ratio=decrease",
                "-threads",
                "1",
                "-f",
                "image2pipe",
                "-c:v",
                "mjpeg",
                "pipe:1",
            ]
            p = subprocess.run(cmd, capture_output=True, timeout=12)
            if not p.returncode and p.stdout:
                im = _load(p.stdout)
                if ImageStat.Stat(im.convert("L").resize((32, 18))).mean[0] > 14:
                    return ImageOps.fit(im, SIZES["episode"])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def locations(row):
    dest = Path(row["dest"])
    show = dest.parent.parent
    return {
        "poster": str(show / "poster.jpg"),
        "season": str(show / f"season{row['season']:02}-poster.jpg"),
        "fanart": str(show / "fanart.jpg"),
        "episode": str(dest.with_name(dest.stem + "-thumb.jpg")),
    }


def title_of(kind, row):
    if kind == "episode":
        return row["title"]
    if kind == "season":
        return row.get("season_name") or f"第 {row['season']} 季"
    return row["show"]


def source_art(task, row, source, kind):
    root = Path(task["source"]).resolve()
    rel = Path(row["rel"])
    show = root / rel.parts[0] if len(rel.parts) > 1 else root
    if kind == "episode":
        stems = [source.with_name(source.stem + "-thumb")]
    elif kind == "poster":
        stems = [show / "poster", show / "folder", show / "cover"]
    elif kind == "fanart":
        stems = [show / "fanart", show / "backdrop"]
    else:
        stems = [show / f"season{row['season']:02}-poster"]
        if len(rel.parts) >= 3:
            stems.extend(
                [show / rel.parts[1] / "poster", show / rel.parts[1] / "folder"]
            )
    for stem in stems:
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            pic = Path(str(stem) + ext)
            if (
                pic.is_symlink()
                or not pic.is_file()
                or not pic.resolve().is_relative_to(root)
            ):
                continue
            if pic.stat().st_size <= LIMIT:
                try:
                    return _load(pic.read_bytes())
                except (ValueError, OSError):
                    continue
    return None


def save_jpeg(im, temp):
    path = temp / (uuid4().hex + ".jpg")
    im.convert("RGB").save(path, format="JPEG", quality=88, optimize=True)
    return path


def local_image(task, row, source, media, kind):
    im = source_art(task, row, source, kind)
    if im is not None:
        return im
    background = None
    if kind == "episode":
        im = frame(media, row.get("duration"))
        if im is not None:
            return im
        root = Path(task["target"])
        season = root / locations(row)["season"]
        if (
            season.resolve() == season
            and season.is_file()
            and season.stat().st_size <= LIMIT
        ):
            try:
                background = _load(season.read_bytes())
            except (OSError, ValueError):
                pass
        if background is None:
            background = source_art(task, row, source, "season")
    return cover(kind, title_of(kind, row), row["show"], background)


def local_art(task, row, source, media, temp):
    result = {}
    for kind, rel in locations(row).items():
        if (Path(task["target"]) / rel).exists():
            continue
        result[rel] = save_jpeg(local_image(task, row, source, media, kind), temp)
    return result


def art_cache_key(config, task, row, kind):
    # A cached generation can be reused after failed publication or output deletion.
    fields = [
        config.get("ai_url"),
        config.get("ai_model"),
        task.get("ai_theme"),
        kind,
        row["show"],
        row["season"] if kind in ("season", "episode") else 0,
        row["episode"] if kind == "episode" else 0,
        title_of(kind, row),
        "v1",
    ]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()
