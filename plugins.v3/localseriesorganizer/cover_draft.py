"""从同一张无字原画排版剧和季的封面。草稿仅在用户确认后进入已发布底图缓存。"""
import hashlib
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from PIL import Image

from . import artwork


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
        draft = CoverDraft(self.binding, self.shows, self.task_id)
        for show, old in self.files.items():
            path = Path(draft.storage.name) / (uuid4().hex + ".jpg")
            path.hardlink_to(old)
            draft.files[show] = path
        draft.prompts = self.prompts.copy()
        return draft

    def generate(self, config, prompt, shows, progress, cancelled):
        for index, show in enumerate(shows):
            if cancelled():
                return
            progress(index, len(shows), f"正在为《{show}》生成横竖封面的共用底图")
            with artwork.generate(config, prompt, "series") as image:
                image.thumbnail((1792, 1792), Image.Resampling.LANCZOS)
                path = Path(self.storage.name) / (uuid4().hex + ".jpg")
                image.convert("RGB").save(path, format="JPEG", quality=95)
            self.files[show] = path
            self.prompts[show] = prompt
        self.id = uuid4().hex

    def render(self, show, kind, title):
        with Image.open(self.files[show]) as background:
            return artwork.cover(kind, title, show, background, fixed_backdrop=True)

    def store_master(self, show, directory):
        """用内容摘要去重。缓存写入先于数据库记录，保留撤销后仍可复用的旧底图。"""
        path = self.files[show]
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / (digest + ".jpg")
        if not target.exists():
            temp = directory / (uuid4().hex + ".tmp")
            try:
                shutil.copyfile(path, temp)
                os.replace(temp, target)
            finally:
                temp.unlink(missing_ok=True)
        return digest
