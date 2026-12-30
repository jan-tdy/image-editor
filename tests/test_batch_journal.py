import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageCms
from PIL.ExifTags import Base

from image_editor.workers.batch_journal import (
    JOURNAL_PREFIX,
    journal_directory,
    read_journal,
    undo_journal,
    write_journal,
)
from image_editor.workers.batch_worker import (
    BatchFileJob,
    BatchLogEntry,
    BatchSettings,
    process_one,
)


class BatchJournalTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.folder = Path(self.tempdir.name)

    def make_png(self, name, color=(80, 40, 20)):
        path = self.folder / name
        Image.new("RGB", (4, 4), color).save(path)
        return path

    def test_round_trip_preserves_entries(self):
        log = [
            BatchLogEntry("/a/x.png", "/a/x.png", mode="overwritten", backup_path="/a/x.png.bak"),
            BatchLogEntry("/a/y.png", "/out/y.jpg", mode="copied"),
            BatchLogEntry("/a/z.png", "", mode="error", error="boom"),
        ]
        path = write_journal(log, self.folder)
        self.assertTrue(path.name.startswith(JOURNAL_PREFIX))
        self.assertEqual(read_journal(path), log)

    def test_journal_is_hidden_and_versioned(self):
        path = write_journal([BatchLogEntry("/a/x.png", "/a/x.png", mode="copied")], self.folder)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertTrue(path.name.startswith("."))
        self.assertEqual(list(self.folder.glob("*.tmp")), [])

    def test_read_rejects_foreign_or_broken_files(self):
        bad_version = self.folder / "v.json"
        bad_version.write_text(json.dumps({"version": 99, "entries": []}), encoding="utf-8")
        broken = self.folder / "b.json"
        broken.write_text("{not json", encoding="utf-8")
        malformed = self.folder / "m.json"
        malformed.write_text(json.dumps({"version": 1, "entries": [{"src_path": 5}]}), encoding="utf-8")
        for path in (bad_version, broken, malformed):
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                read_journal(path)

    def test_journal_directory_prefers_output_folder(self):
        jobs = [BatchFileJob(str(self.folder / "a" / "x.png"))]
        settings = BatchSettings(output_mode="folder", output_folder=str(self.folder / "out"))
        self.assertEqual(journal_directory(jobs, settings), self.folder / "out")

    def test_journal_directory_uses_common_parent_for_overwrite(self):
        jobs = [
            BatchFileJob(str(self.folder / "a" / "x.png")),
            BatchFileJob(str(self.folder / "a" / "y.png")),
        ]
        self.assertEqual(journal_directory(jobs, BatchSettings()), self.folder / "a")
        mixed = jobs + [BatchFileJob(str(self.folder / "b" / "z.png"))]
        self.assertEqual(journal_directory(mixed, BatchSettings()), self.folder)

    def test_undo_journal_restores_overwritten_original_and_removes_journal(self):
        source = self.make_png("photo.png")
        original_bytes = source.read_bytes()
        settings = BatchSettings(do_adjust=True, brightness=40, backup_before_overwrite=True)
        entry = process_one(BatchFileJob(str(source)), settings)
        self.assertEqual(entry.mode, "overwritten")
        self.assertNotEqual(source.read_bytes(), original_bytes)

        journal = write_journal([entry], self.folder)
        self.assertEqual(undo_journal(journal), [])

        self.assertEqual(source.read_bytes(), original_bytes)
        self.assertFalse(Path(entry.backup_path).exists())
        self.assertFalse(journal.exists())

    def test_undo_journal_keeps_journal_when_a_step_cannot_be_reverted(self):
        source = self.make_png("photo.png")
        entry = BatchLogEntry(str(source), str(source), mode="overwritten", backup_path=None)
        journal = write_journal([entry], self.folder)
        warnings = undo_journal(journal)
        self.assertEqual(len(warnings), 1)
        self.assertTrue(journal.exists())

    def test_undo_keeps_a_new_import_and_can_be_retried(self):
        for mode in ("renamed", "renamed_and_edited", "overwritten"):
            with self.subTest(mode=mode):
                source = self.make_png("IMG_1.png")
                original = source.read_bytes()
                entry = process_one(
                    BatchFileJob(str(source), new_name="trip.png"),
                    BatchSettings(do_rename=mode != "overwritten", do_adjust=mode != "renamed", brightness=40),
                )
                self.assertEqual(entry.mode, mode)
                journal = write_journal([entry], self.folder)
                self.make_png(source.name, color=(20, 10, 90))
                before = {p.name: p.read_bytes() for p in self.folder.iterdir()}

                warnings = undo_journal(journal)
                self.assertEqual(len(warnings), 1)
                self.assertIn(source.name, warnings[0])
                self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, before)

                moved = source.with_name(f"{mode}.png")
                source.rename(moved)
                self.assertEqual(undo_journal(journal), [])
                self.assertEqual(source.read_bytes(), original)
                self.assertEqual(moved.read_bytes(), before[source.name])
                self.assertFalse(journal.exists())

    def test_retry_does_not_replay_a_completed_rename_chain(self):
        settings = BatchSettings(do_rename=True)
        a = self.make_png("a.png")
        b = self.make_png("b.png", color=(10, 50, 40))
        c = self.make_png("c.png", color=(40, 50, 10))
        originals = {p: p.read_bytes() for p in (a, b, c)}
        log = [
            process_one(BatchFileJob(str(a), new_name="free.png"), settings),
            process_one(BatchFileJob(str(b), new_name=a.name), settings),
            process_one(BatchFileJob(str(c), new_name="last.png"), settings),
        ]
        journal = write_journal(log, self.folder)
        self.make_png(c.name, color=(30, 30, 30))

        self.assertEqual(len(undo_journal(journal)), 1)
        self.assertEqual(read_journal(journal), [log[2]])
        self.assertEqual(a.read_bytes(), originals[a])
        self.assertEqual(b.read_bytes(), originals[b])

        c.rename(self.folder / "new.png")
        self.assertEqual(undo_journal(journal), [])
        self.assertEqual({p: p.read_bytes() for p in originals}, originals)
        self.assertFalse(journal.exists())

    def test_old_journal_cannot_verify_an_in_place_edit(self):
        source = self.make_png("photo.png")
        backup = self.folder / "photo.png.bak"
        backup.write_bytes(b"original contents")
        entry = {"src_path": str(source), "backup_path": str(backup), "mode": "overwritten"}
        journal = self.folder / "old.json"
        journal.write_text(json.dumps({"version": 1, "entries": [entry]}), encoding="utf-8")
        before = {p: p.read_bytes() for p in self.folder.iterdir()}

        self.assertEqual(len(undo_journal(journal)), 1)
        self.assertEqual({p: p.read_bytes() for p in self.folder.iterdir()}, before)
        source.rename(self.folder / "keep.png")
        self.assertEqual(undo_journal(journal), [])
        self.assertEqual(source.read_bytes(), before[backup])

    def test_retry_after_failed_cleanup_only_removes_the_edit(self):
        from unittest.mock import patch

        source = self.make_png("photo.png")
        original = source.read_bytes()
        entry = process_one(
            BatchFileJob(str(source), new_name="trip.png"),
            BatchSettings(do_rename=True, do_adjust=True, brightness=40),
        )
        journal = write_journal([entry], self.folder)
        with patch.object(Path, "unlink", side_effect=PermissionError("in use")):
            self.assertEqual(len(undo_journal(journal)), 1)
        self.assertEqual(source.read_bytes(), original)
        self.assertTrue(Path(entry.out_path).exists())
        self.assertEqual(undo_journal(journal), [])
        self.assertFalse(Path(entry.out_path).exists())
        self.assertEqual(source.read_bytes(), original)

    def test_retry_saves_progress_after_a_failed_journal_write(self):
        from unittest.mock import patch

        source = self.make_png("photo.png")
        original = source.read_bytes()
        entry = process_one(
            BatchFileJob(str(source), new_name="trip.png"),
            BatchSettings(do_rename=True, do_adjust=True, brightness=40),
        )
        log = [entry]
        journal = write_journal(log, self.folder)
        with patch.object(Path, "unlink", side_effect=PermissionError("output in use")):
            with patch("image_editor.workers.batch_journal._write_payload", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    undo_journal(journal, log)
            self.assertEqual(entry.mode, "copied")
            self.assertEqual(read_journal(journal)[0].mode, "renamed_and_edited")
            self.assertEqual(len(undo_journal(journal, log)), 1)

        self.assertEqual(read_journal(journal), log)
        self.assertEqual(undo_journal(journal), [])
        self.assertEqual(source.read_bytes(), original)
        self.assertFalse(Path(entry.out_path).exists())

    def test_undo_keeps_replacements_in_the_output_folder(self):
        source = self.make_png("photo.png")
        for kind in ("copy", "edit", "video"):
            with self.subTest(kind=kind):
                output = self.folder / kind
                output.mkdir()
                settings = BatchSettings(
                    output_mode="folder", output_folder=str(output), do_adjust=kind == "edit", brightness=40,
                )
                entry = process_one(BatchFileJob(str(source), is_video=kind == "video"), settings)
                self.assertEqual(entry.mode, "copied")
                journal = write_journal([entry], output)
                target = Path(entry.out_path)
                generated = target.read_bytes()
                target.write_bytes(b"later import")

                self.assertEqual(len(undo_journal(journal)), 1)
                self.assertEqual(target.read_bytes(), b"later import")
                target.rename(output / "keep.png")
                target.write_bytes(generated)
                self.assertEqual(undo_journal(journal), [])
                self.assertFalse(target.exists())
                self.assertEqual((output / "keep.png").read_bytes(), b"later import")

    def test_old_journal_leaves_an_unverified_copy_alone(self):
        source = self.make_png("photo.png")
        target = self.make_png("copy.png")
        entry = {"src_path": str(source), "out_path": str(target), "mode": "copied"}
        journal = self.folder / "old.json"
        journal.write_text(json.dumps({"version": 1, "entries": [entry]}), encoding="utf-8")
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}

        self.assertEqual(len(undo_journal(journal)), 1)
        self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, before)
        target.rename(self.folder / "keep.png")
        self.assertEqual(undo_journal(journal), [])
        self.assertFalse(journal.exists())

    def test_retry_keeps_a_new_photo_at_the_edited_name(self):
        source = self.make_png("photo.png")
        original = source.read_bytes()
        entry = process_one(
            BatchFileJob(str(source), new_name="trip.png"),
            BatchSettings(do_rename=True, do_adjust=True, brightness=40),
        )
        journal = write_journal([entry], self.folder)
        self.make_png(source.name, color=(20, 10, 90))
        self.assertEqual(len(undo_journal(journal)), 1)
        source.rename(self.folder / "keep.png")
        new_photo = self.make_png("trip.png", color=(10, 90, 20))
        imported = new_photo.read_bytes()

        self.assertEqual(len(undo_journal(journal)), 1)
        self.assertEqual(new_photo.read_bytes(), imported)
        new_photo.rename(self.folder / "other.png")
        self.assertEqual(undo_journal(journal), [])
        self.assertEqual(source.read_bytes(), original)

    def test_reencoded_batch_output_keeps_metadata_unless_disabled(self):
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        exif = Image.Exif()
        exif[Base.Make] = "TestCam"
        source = self.folder / "photo.jpg"
        Image.new("RGB", (10, 6), (5, 5, 5)).save(source, exif=exif.tobytes(), icc_profile=profile)
        out_dir = self.folder / "out"

        kept = process_one(
            BatchFileJob(str(source)),
            BatchSettings(output_mode="folder", output_folder=str(out_dir), do_adjust=True, brightness=5),
        )
        kept_img = Image.open(kept.out_path)
        self.assertEqual(kept_img.getexif().get(Base.Make), "TestCam")
        self.assertTrue(kept_img.info.get("icc_profile"))

        stripped = process_one(
            BatchFileJob(str(source)),
            BatchSettings(
                output_mode="folder", output_folder=str(out_dir / "bare"),
                do_adjust=True, brightness=5, keep_metadata=False,
            ),
        )
        bare_img = Image.open(stripped.out_path)
        self.assertIsNone(bare_img.getexif().get(Base.Make))
        self.assertFalse(bare_img.info.get("icc_profile"))


if __name__ == "__main__":
    unittest.main()
