"""分别生成并确认剧横竖海报，季海报复用已确认的剧竖图。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from PIL import Image, ImageOps, ImageStat

from . import artwork


def fit_canvas(image, size):
    """保留模型画面的完整边界。非标准比例按边缘颜色补边。"""
    fitted = ImageOps.contain(image.convert("RGB"), size, Image.Resampling.LANCZOS)
    if fitted.size == size:
        return fitted
    w, h = fitted.size
    border = fitted.crop((0, 0, w, 1)) if w == size[0] else fitted.crop((0, 0, 1, h))
    matte = tuple(ImageStat.Stat(border).median)
    canvas = Image.new("RGB", size, matte)
    canvas.paste(fitted, ((size[0] - w) // 2, (size[1] - h) // 2))
    return canvas


class CoverDraft:
    def __init__(self, binding, shows, task_id, season=None):
        self.binding = binding
        self.shows = shows
        self.task_id = task_id
        self.season = season
        self.job_id = self.id = ""
        self.storage = TemporaryDirectory(prefix="localseries-covers-")
        self.files = {}
        self.prompts = {}
        self.titles = {}

    def copy_for_edit(self):
        draft = CoverDraft(self.binding, self.shows, self.task_id, self.season)
        for key, old in self.files.items():
            path = Path(draft.storage.name) / old.name
            path.hardlink_to(old)
            draft.files[key] = path
        draft.prompts = self.prompts.copy()
        return draft

    def generate(self, config, prompt, shows, progress, cancelled):
        total = 2 * len(shows)
        for index, show in enumerate(shows):
            for offset, (kind, label) in enumerate((("poster", "竖图"), ("fanart", "横图"))):
                if cancelled():
                    return index * 2 + offset
                progress(index * 2 + offset, total, f"正在为《{show}》生成带剧名的{label}")
                with artwork.generate(config, prompt, kind, title=show, cancelled=cancelled) as image:
                    cover = fit_canvas(image, artwork.SIZES[kind])
                    self.files[show, kind] = artwork.save_jpeg(cover, Path(self.storage.name))
            self.prompts[show] = prompt
        self.id = uuid4().hex
        return total

    def use_poster(self, show, data):
        # 也接受旧版本或手动上传的剧海报，保留其原始字节供季复制。
        with artwork._load(data):
            pass
        path = Path(self.storage.name) / (uuid4().hex + ".jpg")
        path.write_bytes(data)
        self.files[show, "poster"] = path
