"""Generate local NFO sidecar images and optionally request artwork for an approved topic."""

import asyncio
import base64
import binascii
import hashlib
import io
import json
import math
import os
import re
import stat
import subprocess
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageStat

from .request_wait import wait_for_response


IMAGE_CONNECT_SECONDS = 8
IMAGE_REQUEST_SECONDS = 300
LIMIT = 16 * 1024 * 1024
SIZES = {
    "poster": (600, 900),
    "season": (600, 900),
    "fanart": (960, 540),
    "episode": (640, 360),
}
# 深色底与亮色印记成对选用；同一剧名的海报、季封面与横版缩略图共享一套配色。
PALETTES = (
    ("#18544F", "#8DE5B1"),
    ("#214073", "#9EBFF9"),
    ("#703B30", "#FFAF76"),
    ("#43366D", "#CBABFF"),
    ("#344E32", "#D1E486"),
    ("#6C334D", "#FFADBC"),
    ("#174A61", "#83DEDA"),
    ("#654527", "#F7CE78"),
    ("#3F3C70", "#FFB38C"),
    ("#584060", "#EDB6DF"),
    ("#304F57", "#E2CE93"),
    ("#463F35", "#E9B870"),
    ("#2E4164", "#9EDBC7"),
    ("#523952", "#F3CB93"),
    ("#6C3C37", "#F7AB9C"),
    ("#254F40", "#ACCDBB"),
)
TITLE_INK = "#FFFDF7"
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


class UnsupportedImageSize(ValueError):
    pass


async def _image_response(url, headers, payload):
    timeout = httpx.Timeout(IMAGE_REQUEST_SECONDS, connect=IMAGE_CONNECT_SECONDS)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        async with client.stream("POST", url, headers=headers, json=payload) as response:
            status = response.status_code
            if status in (400, 422):
                body = bytearray()
                async for chunk in response.aiter_bytes(8192):
                    body.extend(chunk)
                    if len(body) >= 8192:
                        break
                try:
                    error = json.loads(body).get("error", {})
                except (ValueError, AttributeError):
                    error = {}
                if isinstance(error, dict) and error.get("param") == "size":
                    raise UnsupportedImageSize("图像服务不支持请求的尺寸")
            if not 200 <= status < 300:
                raise ValueError(f"图像服务返回 HTTP {status}")
            body = bytearray()
            async for chunk in response.aiter_bytes(65536):
                if len(body) + len(chunk) > LIMIT * 4 // 3 + 65536:
                    raise ValueError("图像服务返回的数据过大")
                body.extend(chunk)
            return json.loads(body)


def request_image_json(url, headers, payload, cancelled=None):
    try:
        return asyncio.run(wait_for_response(_image_response(url, headers, payload), cancelled,
                                             IMAGE_REQUEST_SECONDS, "已取消等待图像服务"))
    except httpx.ConnectTimeout:
        raise ValueError(f"连接图像服务超时（{IMAGE_CONNECT_SECONDS} 秒），请检查服务地址及网络") from None
    except (TimeoutError, httpx.ReadTimeout):
        raise ValueError(f"等待图像服务返回图片超时（{IMAGE_REQUEST_SECONDS} 秒）") from None
    except httpx.ConnectError:
        raise ValueError("无法连接图像服务，请检查服务地址及网络") from None
    except httpx.RequestError:
        raise ValueError("与图像服务传输数据失败，请检查服务及网络") from None


def generate(config, theme, kind, *, title=None, cancelled=None):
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
    size = "1024x1024"
    prompt = f"{shape}. Topic: {theme}. No lettering. Leave the lower quarter clear for a title."
    if title is not None:
        portrait = kind == "poster"
        size = "1024x1536" if portrait else "1792x1024"
        if model.lower() == "dall-e-2":
            size = "1024x1024"
        elif model.lower() == "dall-e-3" and portrait:
            size = "1024x1792"
        orientation = "2:3 vertical series poster" if portrait else "16:9 widescreen series key art"
        prompt = (
            f"Design a finished {orientation}, composed for that exact frame. "
            f"Series art direction for both editions: {theme}. "
            f"The only text is the exact series title {json.dumps(title, ensure_ascii=False)}. "
            "Typeset every character once, fully readable and inside the safe area. "
            "Integrate the lettering into the illustration using its palette, materials and natural negative space. "
            "Keep the complete focal subject and title inside the frame. Full bleed, no mockup, "
            "no generic white caption at the bottom, no subtitles, logos or border."
        )
    payload = {"model": model, "n": 1, "size": size, "prompt": prompt}
    key = config.get("ai_key")
    hdr = {"Authorization": "Bearer " + key} if key else {}
    try:
        data = request_image_json(url, hdr, payload, cancelled)
    except UnsupportedImageSize:
        if title is None or size != "1792x1024":
            raise
        data = request_image_json(url, hdr, dict(payload, size="1536x1024"), cancelled)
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


@lru_cache(maxsize=48)
def _font(size):
    """
    优先选用简体中文粗体字形，缺少字体时沿用可用的系统字体。
    """
    candidates = [
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 2),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 2),
        ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
        ("/usr/share/fonts/opentype/unifont/unifont.otf", 0),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
    ]
    for path, index in candidates:
        try:
            return ImageFont.truetype(path, size, index=index)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _wrap_title(units, font, width, limit):
    """
    按字形宽度换行，优先保留完整的英文单词及其后的标点。
    """
    lines = []
    line = ""
    for unit in units:
        chunks = [unit] if font.getlength(unit) <= width else unit
        for chunk in chunks:
            if line and font.getlength(line + chunk) > width:
                lines.append(line.rstrip())
                if len(lines) == limit:
                    return lines, False
                line = ""
            line = (line + chunk) if line else chunk.lstrip()
    if line:
        lines.append(line.rstrip())
    return lines, True


def _title_layout(title, size, margin):
    """
    按画幅与实际字宽选择最大合适字号，保留所有可容纳的文字。
    """
    w, h = size
    title = " ".join(title.split())
    # 中文闭合标点与前一个字一起换行，避免行首出现孤立的标点。
    units = re.findall(r"(?:[A-Za-z0-9]+|.)[，。、！？；：）】》,.!?;:]*", title[:320])
    maximum = round(min(w * 0.19, h * 0.18))
    minimum = round(min(w, h) * 0.067)
    width = w - 2 * margin
    for ratio in (1, 0.87, 0.75, 0.63, 0.53, 0.44, 0):
        font = _font(max(minimum, round(maximum * ratio)))
        advance = round(font.size * 1.16)
        limit = max(
            1, min(6 if h > w else 4, int(h * (0.56 if h > w else 0.68) / advance))
        )
        lines, complete = _wrap_title(units, font, width, limit)
        if complete:
            break
    if lines and (not complete or len(title) > 320):
        tail = lines[-1].rstrip()
        while tail and font.getlength(tail + "…") > width:
            tail = tail[:-1]
        lines[-1] = tail + "…"
    bounds = [font.getbbox(line, anchor="ls") for line in lines]
    last_baseline = h - margin - (bounds[-1][3] if bounds else 0)
    first = last_baseline - advance * max(0, len(lines) - 1)
    positions = [
        (line, (margin - box[0], first + i * advance))
        for i, (line, box) in enumerate(zip(lines, bounds))
    ]
    return font, positions, first + (bounds[0][1] if bounds else 0)


def cover(kind, title, group, background=None, *, centering=(0.5, 0.5)):
    """
    为同一剧名生成配色一致的封面。已有背景仅在文字附近渐暗以确保可读性。
    """
    w, h = SIZES[kind]
    margin = round(min(w, h) * 0.078)
    font, lines, top = _title_layout(title, (w, h), margin)
    seed = int.from_bytes(hashlib.sha256(group.encode("utf-8")).digest()[:4], "big")
    base, accent = PALETTES[seed % len(PALETTES)]
    if background is None:
        gradient = Image.linear_gradient("L").resize((w, h))
        im = ImageOps.colorize(gradient, base, "#101820")
        draw = ImageDraw.Draw(im)
        cx, cy = round(w * 0.94), -round(h * 0.08)
        radius = round(min(w * 0.76, h * 0.65))
        for r, thickness in (
            (radius, max(3, radius // 5)),
            (round(radius * 0.70), max(2, w // 240)),
        ):
            draw.ellipse(
                (cx - r, cy - r, cx + r, cy + r), outline=accent, width=thickness
            )
    else:
        im = ImageOps.fit(
            background.convert("RGB"),
            (w, h),
            method=Image.Resampling.LANCZOS,
            centering=centering,
        )
    if lines:
        # 衬底在第一行之前渐入，外部图片上部保持原色；白底即使在首行也有足够对比度。
        start = max(round(h * 0.04), top - round(h * 0.27))
        end = max(start + 1, top)
        shade = Image.new("L", (1, h))
        strength = 205 if background is not None else 148
        ramp = [min(1, max(0, (y - start) / (end - start))) for y in range(h)]
        shade.putdata([round(strength * t * t * (3 - 2 * t)) for t in ramp])
        im.paste((11, 17, 24), (0, 0, w, h), shade.resize((w, h)))
        draw = ImageDraw.Draw(im)
        y = top - max(12, round(font.size * 0.30))
        draw.rectangle(
            (margin, y, margin + round(w * 0.115), y + max(3, round(w * 0.007))),
            fill=accent,
        )
        for line, xy in lines:
            draw.text(xy, line, font=font, fill=TITLE_INK, anchor="ls")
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


def _write_jpeg(im, destination):
    """
    使用与已发布封面相同的 JPEG 编码参数。
    """
    im.convert("RGB").save(destination, format="JPEG", quality=88, optimize=True)


def save_jpeg(im, temp):
    path = temp / (uuid4().hex + ".jpg")
    _write_jpeg(im, path)
    return path


def _cover_110(kind, title, group):
    """
    仅供鉴别 1.1.0 自动生成的剧、季封面；保持旧版的字体顺序、坐标、取整和截字方式。
    """
    colors = [(24, 81, 84), (116, 57, 51), (55, 66, 118), (45, 86, 64), (102, 72, 40)]
    color = colors[hashlib.sha256(group.encode()).digest()[0] % len(colors)]
    w, h = SIZES[kind]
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
    for name in (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/unifont/unifont.otf",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            font = ImageFont.truetype(name, round(w * 0.065))
            break
        except OSError:
            continue
    else:
        font = ImageFont.load_default()
    margin = w // 14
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


def is_generated_cover(task, row, kind, dest):
    """
    逐字节核对已有剧、季海报，仅将可从当前或 1.1.0 本地模板完整复现的 JPEG 视为自动封面。

    :param task: 包含目标根目录的任务配置。
    :param row: 决定剧名、季名与图片位置的分集清单记录。
    :param kind: 图片用途，仅接受 poster 与 season。
    :param dest: 待核对的完整目标路径。
    :return: 目标为原始模板产物时返回真。
    """
    if kind not in ("poster", "season"):
        return False
    root = Path(task["target"]).absolute()
    path = Path(dest).absolute()
    if path != root / locations(row)[kind] or root not in path.parents:
        return False
    try:
        if path.resolve(strict=True) != path:
            return False
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= LIMIT:
                return False
            existing = file.read(info.st_size + 1)
        if not existing.startswith(b"\xff\xd8\xff") or len(existing) != info.st_size:
            return False
        for render in (cover, _cover_110):
            with io.BytesIO() as sample:
                _write_jpeg(render(kind, title_of(kind, row), row["show"]), sample)
                if sample.getvalue() == existing:
                    return True
    except (OSError, RuntimeError, ValueError):
        return False
    return False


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
    # 从竖版季海报提取上部横幅，避免把季标题再次印到分集标题下面。
    return cover(kind, title_of(kind, row), row["show"], background, centering=(0.5, 0))


def local_art(task, row, source, media, temp, *, only_paths=None):
    """生成缺失的本地图片；重试可限定已在预览内核对的目标路径。"""
    result = {}
    for kind, rel in locations(row).items():
        if task.get("_cover_draft") and kind != "episode":
            continue
        if only_paths is not None and rel not in only_paths:
            continue
        if (Path(task["target"]) / rel).exists():
            continue
        result[rel] = save_jpeg(local_image(task, row, source, media, kind), temp)
    return result
