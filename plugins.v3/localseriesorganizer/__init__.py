"""MoviePilot V3 local series organizer."""

from typing import Annotated, Any

from fastapi import Depends
from app.api.dependencies.auth import get_current_active_superuser
from app.plugins import _PluginBase

from .runtime import Engine

Admin = Annotated[Any, Depends(get_current_active_superuser)]


class LocalSeriesOrganizer(_PluginBase):
    plugin_name = "通用视频剧集整理"
    plugin_desc = (
        "将课程、讲座和个人视频按目录和编号整理为剧集，生成本地 NFO、海报和分集缩略图。"
    )
    plugin_icon = "https://raw.githubusercontent.com/htian89/MoviePilot-Plugins/main/icons/localseriesorganizer.png"
    plugin_version = "1.13.4"
    plugin_author = "htian89"
    author_url = "https://github.com/htian89"
    plugin_config_prefix = "localseriesorganizer_"
    plugin_order = 20
    auth_level = 1

    def init_plugin(self, config=None):
        self.stop_service()
        submitted = config if config is not None else self.get_config()
        self.engine = Engine(self.get_data_path(), submitted)
        if submitted is not None:
            safe = self.engine.form()
            safe.pop("form_error")
            if submitted != safe:
                self.update_config(safe)

    def stop_service(self):
        if getattr(self, "engine", None):
            self.engine.stop()

    def get_state(self):
        return bool(
            getattr(self, "engine", None)
            and not self.engine.stopped
            and self.engine.config["tasks"]
        )

    def get_service(self):
        if not self.get_state():
            return []
        return [
            dict(
                id="LocalSeriesOrganizer_" + t["id"],
                name="剧集整理 · " + t["name"],
                trigger="interval",
                func=self.engine.start,
                func_kwargs={"kind": "scheduled", "args": {"task_id": t["id"]}},
                kwargs={"minutes": t["interval"], "max_instances": 1, "coalesce": True},
            )
            for t in self.engine.config["tasks"]
            if t["interval"]
        ] + [
            dict(id="cleanup." + t["id"], name="清理到期撤销备份 · " + t["name"],
                 trigger="interval", func=self.engine.cleanup_backups, func_kwargs={"task_id": t["id"]},
                 kwargs={"hours": 1, "max_instances": 1, "coalesce": True})
            for t in self.engine.config["tasks"]
        ]

    @staticmethod
    def get_render_mode():
        return "vue", "dist/assets"

    def get_form(self):
        return [], self.engine.form()

    def get_page(self):
        return []

    def status(self, _user: Admin = None):
        return self.engine.status()

    def get_api(self):
        def action(kind):
            def endpoint(payload: dict, _user: Admin = None):
                if kind == "source_directories":
                    return self.engine.source_directories(payload)
                if kind == "directory_records":
                    return self.engine.directory_records(payload)
                if kind == "cover_preview":
                    return self.engine.cover_preview(payload)
                if kind == "cancel":
                    return self.engine.cancel(payload)
                if kind == "forget_show":
                    return self.engine.forget_show(payload)
                if kind == "mappings":
                    return self.engine.mappings(payload)
                if kind in ("art_preview", "art_replace"):
                    return self.engine.poster(payload, replace=kind == "art_replace")
                return self.engine.start(kind, payload)

            endpoint.__name__ = "localseries_" + kind
            return endpoint

        apis = [
            dict(
                path="/status",
                endpoint=self.status,
                methods=["GET"],
                auth="bear",
                summary="读取整理任务及预览",
            )
        ]
        for kind, label in [
            ("source_directories", "列出源目录的一级子目录"),
            ("directory_records", "读取一级目录的已存记录"),
            ("preview", "扫描预览"),
            ("retry_preview", "重试忽略与失败项预览"),
            ("execute", "执行整理"),
            ("cancel", "取消运行"),
            ("mappings", "查询文件映射"),
            ("forget_show", "清理已删除剧的整理记录"),
            ("rollback", "撤销发布"),
            ("prepare_covers", "生成待确认的封面"),
            ("cover_preview", "读取本次横竖封面预览"),
            ("test_image", "测试图像服务"),
            ("artwork", "生成图片"),
            ("art_preview", "查看图片"),
            ("art_replace", "更换图片"),
        ]:
            apis.append(
                dict(
                    path="/" + kind,
                    endpoint=action(kind),
                    methods=["POST"],
                    auth="bear",
                    summary=label,
                )
            )
        return apis
