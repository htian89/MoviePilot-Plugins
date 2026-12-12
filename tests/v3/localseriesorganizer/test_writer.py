from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from app.plugins.localseriesorganizer import writer


class WriterTests(unittest.TestCase):
    def setUp(self):
        self.writer = writer
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source = root / "source"
        self.target = root / "target"
        self.source.mkdir()
        self.target.mkdir()
        self.db = root / "state" / "ledger.db"
        self.task = dict(id="demo", name="Demo", source=str(self.source), target=str(self.target),
                         transfer="link", compat="original")

    def row(self, name, episode, content=b"sample"):
        rel = f"Topic/Lessons/{name}.mp4"
        src = self.source / rel
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(content)
        st = src.stat()
        return dict(rel=rel, dest=f"Topic/Season 01/Topic - S01E{episode:02} - {name}.mp4", show="Topic",
                    season=1, episode=episode, title=name, season_name="Lessons", group="", original=str(episode),
                    status="ready", reason="", action="link", size=st.st_size, mtime_ns=st.st_mtime_ns,
                    dev=st.st_dev, ino=st.st_ino)

    def publish(self, rows, run="first", art=None):
        return self.writer.publish(self.db, self.task, rows, run, lambda *args: None, lambda: False, art)

    def test_publication_retries_sidecars_and_preserves_manual_replacements(self):
        row = self.row("A & B", 1000)
        src = self.source / row["rel"]
        src.with_suffix(".zh-Hans.forced.srt").write_bytes(b"subtitle")
        dest = self.target / row["dest"]
        nfo = dest.with_suffix(".nfo")
        summary = self.publish([row])
        self.assertEqual(summary["written"], 1, summary)
        self.assertTrue(src.samefile(dest))
        self.assertEqual(ET.parse(nfo).findtext("title"), "A & B")
        self.assertEqual(ET.parse(nfo).findtext("episode"), "1000")
        self.assertEqual(dest.with_suffix(".zh-Hans.forced.srt").read_bytes(), b"subtitle")
        self.assertEqual(ET.parse(self.target / "Topic/tvshow.nfo").findtext("episode"), "1")
        self.assertEqual(len(self.writer.previous(self.db, self.task)), 1)
        inode = dest.stat().st_ino
        nfo.unlink()
        summary = self.publish([dict(row, status="existing")], run="retry")
        self.assertEqual(summary["failed"], 0, summary)
        self.assertEqual(dest.stat().st_ino, inode)
        self.assertTrue(nfo.is_file())
        nfo.unlink()
        nfo.write_text("manual")
        self.writer.rollback(self.db, self.task, "retry")
        self.assertEqual(nfo.read_text(), "manual")
        self.writer.rollback(self.db, self.task, "first")
        self.assertFalse(dest.exists())
        self.assertEqual(src.read_bytes(), b"sample")
        self.assertEqual(nfo.read_text(), "manual")
        self.assertEqual(self.writer.previous(self.db, self.task), [])

    def test_conflicts_do_not_overwrite_or_follow_symlinks(self):
        row = self.row("A", 1)
        dest = self.target / row["dest"]
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"personal video")
        summary = self.publish([row])
        self.assertEqual(summary["written"], 0)
        self.assertEqual(dest.read_bytes(), b"personal video")
        dest.unlink()
        dest.parent.rmdir()
        dest.parent.symlink_to((self.source / row["rel"]).parent)
        summary = self.publish([row])
        self.assertEqual(summary["written"], 0)
        self.assertEqual(list((self.source / row["rel"]).parent.iterdir()), [self.source / row["rel"]])
        self.assertFalse(self.writer.previous(self.db, self.task))

    def test_source_and_scope_validation(self):
        row = self.row("A", 1)
        (self.source / row["rel"]).write_bytes(b"changed")
        summary = self.publish([row])
        self.assertEqual(summary["written"], 0)
        self.assertFalse((self.target / row["dest"]).exists())
        row = self.row("B", 2)
        self.publish([row])
        other = dict(self.task, target=str(self.target.parent / "other"))
        self.assertEqual(self.writer.previous(self.db, other), [])
        self.assertEqual(self.writer.previous(self.db, dict(self.task, id="another")), [])

    def test_art_failure_leaves_library_and_refresh_preserves_manual_poster(self):
        row = self.row("A", 1)
        def outage(*args):
            raise RuntimeError("offline")
        summary = self.publish([row], art=outage)
        self.assertEqual(summary["written"], 1, summary)
        self.assertTrue(summary["errors"])
        self.assertTrue((self.target / row["dest"]).is_file())
        poster = self.target / "Topic/poster.jpg"
        poster.write_bytes(b"user art")
        new = self.target.parent / "generated.jpg"
        new.write_bytes(b"generated")
        self.writer.install_art(self.db, self.task, row, "images", {"Topic/poster.jpg": new}, replace=True)
        self.assertEqual(poster.read_bytes(), b"user art")

    def test_reorder_swaps_and_can_restore_both_episode_pins(self):
        a, b = self.row("A", 1, b"one"), self.row("B", 2, b"two")
        self.assertEqual(self.publish([a, b])["written"], 2)
        new_a = dict(a, dest=b["dest"], title="B", previous_dest=a["dest"], episode=2)
        new_b = dict(b, dest=a["dest"], title="A", previous_dest=b["dest"], episode=1)
        result = self.publish([new_a, new_b], "swap")
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual((self.target / a["dest"]).read_bytes(), b"two")
        self.assertEqual((self.target / b["dest"]).read_bytes(), b"one")
        self.writer.rollback(self.db, self.task, "swap")
        self.assertEqual((self.target / a["dest"]).read_bytes(), b"one")
        self.assertEqual((self.target / b["dest"]).read_bytes(), b"two")
        self.assertEqual({p["rel"]: p["episode"] for p in self.writer.previous(self.db, self.task)},
                         {a["rel"]: 1, b["rel"]: 2})

    def test_process_loss_recovers_pending_writes_and_unpublished_staging(self):
        import os
        from unittest.mock import patch
        row = dict(self.row("A", 1), action="copy")
        for point in ("_copy", "_move"):
            child = os.fork()
            if child == 0:
                real = getattr(self.writer, point)
                def terminate_after(*args):
                    real(*args)
                    os._exit(73)
                with patch.object(self.writer, point, terminate_after):
                    self.publish([row], "abandoned")
                os._exit(74)
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 73)
            self.assertEqual(self.writer.previous(self.db, self.task), [])
            self.assertFalse((self.target / row["dest"]).exists())
            self.assertEqual(list(self.target.glob(".localseries/*")), [])
        self.assertEqual(self.publish([row])["written"], 1)

    def test_cover_batch_recovers_after_process_exits_in_either_phase(self):
        import os
        from unittest.mock import patch
        row = self.row("A", 1)
        self.assertEqual(self.publish([row])["written"], 1)
        old = self.source / "old.jpg"
        old.write_bytes(b"original")
        names = ["Topic/poster.jpg", "Topic/fanart.jpg", "Topic/season01-poster.jpg"]
        initial = self.writer.install_art(self.db, self.task, row, "art", dict.fromkeys(names, old), together=True)
        self.assertEqual(initial["written"], 3)
        replacement = self.source / "new.jpg"
        replacement.write_bytes(b"replacement")
        for phase in ("backup", "install"):
            child = os.fork()
            if not child:
                move = self.writer._move
                def crash(src, name, dst, dest):
                    move(src, name, dst, dest)
                    if (name if phase == "backup" else dest) == "fanart.jpg":
                        os._exit(73)
                with self.writer._session(self.db, self.task) as store, patch.object(self.writer, "_move", crash):
                    target = self.writer._image_target(store, row)
                    self.writer.install_cover_batch(store, "interrupted", dict.fromkeys(names, (target, replacement)),
                                                    lambda: False, None)
                os._exit(2)
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 73)
            self.assertEqual(len(self.writer.previous(self.db, self.task)), 1)
            self.assertTrue(all((self.target / name).read_bytes() == b"original" for name in names))

    def test_rollback_releases_private_copies(self):
        row = dict(self.row("A", 1, b"private video bytes"), action="copy")
        self.publish([row])
        self.writer.rollback(self.db, self.task, "first")
        self.assertEqual([p for p in self.target.rglob("*") if p.is_file()], [])

    def test_replacement_requires_review_of_current_pin(self):
        row = self.row("A", 1)
        self.publish([row])
        source = self.source / row["rel"]
        source.unlink()
        replacement = self.row("A", 1, b"second")
        dest = self.target / row["dest"]
        proposed = dict(replacement, previous_rel=row["rel"], previous_dest=row["dest"], replace_confirmed=True)
        self.publish([dict(proposed, previous_identity={})], "stale")
        self.assertEqual(dest.read_bytes(), b"sample")
        original = {k: row[k] for k in ("ino", "dev", "mtime_ns", "size")}
        self.assertEqual(self.publish([dict(proposed, previous_identity=original)], "replace")["written"], 1)
        self.assertEqual(dest.read_bytes(), b"second")
        self.writer.rollback(self.db, self.task, "replace")
        self.assertEqual(dest.read_bytes(), b"sample")

    def test_overlap_lock_blocks_another_task(self):
        row = self.row("A", 1)
        nested = dict(self.task, target=str(self.target / "sub-library"), id="nested")
        def nested_attempt(*args):
            with self.assertRaises(RuntimeError):
                self.writer.publish(self.db, nested, [row], "nested", None, None)
            return {}
        result = self.publish([row], art=nested_attempt)
        self.assertEqual(result["errors"], [])
        self.assertFalse(Path(nested["target"]).exists())

    def test_conversion_keeps_audio_and_subtitle_tracks(self):
        import shutil
        import subprocess
        import json
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("FFmpeg binaries unavailable")
        row = self.row("A", 1)
        src = self.source / row["rel"]
        src.unlink()
        src = src.with_suffix(".mkv")
        subtitle = self.source / "input.srt"
        subtitle.write_text("1\n00:00:00,000 --> 00:00:00,700\nSubtitle\n")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=size=64x64:duration=1",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-i", str(subtitle),
                        "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s", "-c:v", "mpeg4",
                        "-c:a", "pcm_s16le", "-c:s", "srt", str(src)], check=True)
        st = src.stat()
        row.update(rel=str(src.relative_to(self.source)), dest=str(Path(row["dest"]).with_suffix(".mkv")),
                   dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)
        for action, video, audio in (("remux", "mpeg4", "pcm_s16le"), ("transcode", "h264", "aac")):
            result = self.publish([dict(row, action=action)], action)
            self.assertEqual(result["written"], 1, result)
            info = subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json",
                                            str(self.target / row["dest"])])
            self.assertEqual([s["codec_name"] for s in json.loads(info)["streams"]], [video, audio, audio, "subrip"])
            self.writer.rollback(self.db, self.task, action)

    def test_reorder_preserves_locked_thumbnail_and_published_subtitle(self):
        a = self.row("A", 1)
        src = self.source / a["rel"]
        sub = src.with_suffix(".en.srt")
        sub.write_bytes(b"captions")
        def artwork(task, row, source, dest, work):
            path = work / "thumb.jpg"
            path.write_bytes(b"locked generated thumbnail")
            return {str(Path(row["dest"]).with_name(dest.stem + "-thumb.jpg")): path}
        self.assertEqual(self.publish([a], art=artwork)["written"], 1)
        sub.unlink()
        new = dict(a, dest="Topic/Season 01/New name.mp4", episode=3, previous_dest=a["dest"])
        self.assertEqual(self.publish([new], "move")["failed"], 0)
        dest = self.target / new["dest"]
        self.assertEqual(dest.with_name("New name-thumb.jpg").read_bytes(), b"locked generated thumbnail")
        self.assertEqual(dest.with_suffix(".en.srt").read_bytes(), b"captions")
        self.assertFalse((self.target / a["dest"]).with_suffix(".en.srt").exists())

    def test_destination_may_not_change_after_preview_of_managed_file(self):
        row = self.row("A", 1)
        self.publish([row])
        self.writer.rollback(self.db, self.task, "first")
        result = self.publish([dict(row, previous_dest=row["dest"], previous_rel=row["rel"])], "stale")
        self.assertEqual(result["written"], 0)
        self.assertFalse((self.target / row["dest"]).exists())

    def test_failed_copy_never_publishes_partial_media_and_retry_succeeds(self):
        from unittest.mock import patch
        from collections import namedtuple
        disk = namedtuple("disk", "total used free")
        row = dict(self.row("A", 1), action="copy")
        with patch.object(self.writer.shutil, "disk_usage", return_value=disk(0, 0, 0)):
            result = self.publish([row])
        self.assertEqual(result["failed"], 1)
        self.assertEqual(list(self.target.rglob("*.mp4")), [])
        self.assertFalse(self.writer.previous(self.db, self.task))
        self.assertEqual(self.publish([row], "retry")["written"], 1)

    def test_late_user_hardlink_is_preserved_after_no_clobber_rejection(self):
        import os
        from unittest.mock import patch
        row = self.row("A", 1)
        dest = self.target / row["dest"]
        real_move = self.writer._move
        def concurrent_file(srcfd, name, dstfd, final):
            if final == dest.name and not dest.exists():
                os.link(self.source / row["rel"], dest)
            return real_move(srcfd, name, dstfd, final)
        with patch.object(self.writer, "_move", concurrent_file):
            result = self.publish([row])
        self.assertEqual(result["failed"], 1, result)
        self.assertTrue(dest.samefile(self.source / row["rel"]))
        self.assertFalse(self.writer.previous(self.db, self.task))

    def test_rollback_reorder_keeps_mapping_if_one_swap_member_has_changed(self):
        a, b = self.row("A", 1, b"one"), self.row("B", 2, b"two")
        self.publish([a, b])
        new_a = dict(a, dest=b["dest"], previous_dest=a["dest"], episode=2)
        new_b = dict(b, dest=a["dest"], previous_dest=b["dest"], episode=1)
        self.assertEqual(self.publish([new_a, new_b], "swap")["failed"], 0)
        changed = self.target / b["dest"]
        changed.unlink()
        changed.write_bytes(b"user video")
        result = self.writer.rollback(self.db, self.task, "swap")
        self.assertGreater(result["failed"], 0, result)
        self.assertEqual(changed.read_bytes(), b"user video")
        self.assertEqual((self.target / a["dest"]).read_bytes(), b"two")
        self.assertEqual({r["rel"]: r["episode"] for r in self.writer.previous(self.db, self.task)},
                         {a["rel"]: 2, b["rel"]: 1})

    def test_shared_counts_skip_invalid_old_outputs_and_return_successful_writes(self):
        row = self.row("A", 1)
        self.publish([row])
        dest = self.target / row["dest"]
        dest.unlink()
        dest.symlink_to(self.source / row["rel"])
        result = self.publish([self.row("B", 2)], "new")
        self.assertEqual(result["written"], 1)
        self.assertTrue(result["errors"])
        self.assertEqual(ET.parse(self.target / "Topic/tvshow.nfo").findtext("episode"), "1")
        self.assertTrue(dest.is_symlink())

    def test_previous_flags_external_images_before_generation(self):
        a, b = self.row("A", 1), self.row("B", 2)
        self.publish([a, b])
        external = self.target / "Topic/poster.jpg"
        external.write_bytes(b"user")
        (self.target / "Topic/fanart.jpg").symlink_to(external)
        generated = self.target.parent / "generated.jpg"
        generated.write_bytes(b"generated")
        self.writer.install_art(self.db, self.task, a, "art", {"Topic/season01-poster.jpg": generated})
        ours = self.target / a["dest"]
        edited = ours.with_name(ours.stem + "-thumb.jpg")
        edited.write_bytes(b"manual")
        snapshot = {r["rel"]: set(r["protected_art"]) for r in self.writer.previous(self.db, self.task)}
        self.assertEqual(snapshot[b["rel"]], {"Topic/poster.jpg", "Topic/fanart.jpg"})
        self.assertEqual(snapshot[a["rel"]], {"Topic/poster.jpg", "Topic/fanart.jpg",
                                              edited.relative_to(self.target).as_posix()})

    def test_cross_show_reorder_recounts_old_show_including_last_episode(self):
        a, b = self.row("A", 1), self.row("B", 2)
        self.publish([a, b])
        old_nfo = self.target / "Topic/tvshow.nfo"
        new_nfo = self.target / "Other/tvshow.nfo"
        def move(row):
            return dict(row, show="Other", dest=row["dest"].replace("Topic/", "Other/"),
                        previous_dest=row["dest"])
        self.assertEqual(self.publish([move(a)], "moveA")["written"], 1)
        self.assertEqual(ET.parse(old_nfo).findtext("episode"), "1")
        self.assertEqual(ET.parse(new_nfo).findtext("episode"), "1")
        self.assertEqual(self.publish([move(b)], "moveB")["written"], 1)
        self.assertEqual(ET.parse(old_nfo).findtext("episode"), "0")
        self.assertEqual(ET.parse(new_nfo).findtext("episode"), "2")
        self.writer.rollback(self.db, self.task, "moveB")
        self.assertEqual(ET.parse(old_nfo).findtext("episode"), "1")
        self.assertEqual(ET.parse(new_nfo).findtext("episode"), "1")

    def test_mutated_source_hardlink_is_reported_without_granting_ownership(self):
        row = self.row("A", 1)
        self.publish([row])
        (self.source / row["rel"]).write_bytes(b"changed in place")
        item, = self.writer.previous(self.db, self.task)
        self.assertIsNone(item["target_identity"])
        self.assertTrue(item["modified_hardlink"])

    def test_remux_reconstructs_missing_pts_and_preserves_mpeg_ps_packets(self):
        import json
        import shutil
        import subprocess

        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("FFmpeg binaries unavailable")

        def packets(path):
            raw = subprocess.check_output([
                "ffprobe", "-v", "error", "-show_packets", "-show_streams", "-show_data_hash", "sha256",
                "-show_entries", "stream=codec_name:packet=stream_index,pts,data_hash", "-of", "json", str(path)])
            data = json.loads(raw)
            streams = data["streams"]
            hashes = {stream["codec_name"]: [] for stream in streams}
            for packet in data["packets"]:
                hashes[streams[packet["stream_index"]]["codec_name"]].append(packet["data_hash"])
            return hashes, sum("pts" not in packet for packet in data["packets"])

        for episode, codec, mux, suffix in [(1, "mpeg1video", "mpeg", ".DAT"), (2, "mpeg2video", "vob", ".VOB")]:
            with self.subTest(codec=codec):
                row = self.row(codec, episode)
                source = (self.source / row["rel"]).with_suffix(suffix)
                subprocess.run([
                    "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x120:rate=25:duration=2.8", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=44100:duration=2.8", "-c:v", codec, "-bf", "2",
                    "-c:a", "mp2", "-b:a", "128k", "-f", mux, str(source)], check=True)
                original, missing_pts = packets(source)
                self.assertGreater(missing_pts, 0)
                st = source.stat()
                row.update(rel=str(source.relative_to(self.source)), dest=str(Path(row["dest"]).with_suffix(".mkv")),
                           dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns, action="remux")
                result = self.publish([row], codec)
                self.assertEqual(result["written"], 1, result)
                copied, missing_pts = packets(self.target / row["dest"])
                self.assertEqual(missing_pts, 0)
                self.assertEqual(copied, original)
