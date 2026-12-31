import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageSequence

from image_editor.core.image_document import Adjustments, ImageDocument, MAX_UNDO_DEPTH


class ImageDocumentTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / "source.png"
        Image.new("RGB", (3, 2), (80, 40, 20)).save(self.path)

    def test_load_initializes_clean_base_image(self):
        document = ImageDocument(str(self.path))
        self.assertEqual(document.size, (3, 2))
        self.assertFalse(document.dirty)
        self.assertEqual(document.original.tobytes(), document.base_image.tobytes())
        self.assertEqual(document.adjustments, Adjustments())

    def test_16_bit_grayscale_maps_the_full_range_without_clipping(self):
        ramp = np.arange(65536, dtype=np.uint16).reshape(256, 256)
        for extension in ("png", "tiff"):
            with self.subTest(extension=extension):
                path = self.path.with_suffix("." + extension)
                Image.fromarray(ramp).save(path)
                document = ImageDocument(str(path))
                self.assertEqual(document.base_image.mode, "RGB")
                for band in document.base_image.split():
                    np.testing.assert_array_equal(np.asarray(band), ramp >> 8)

    def test_animated_16_bit_png_scales_each_frame_and_protects_the_source(self):
        first = Image.fromarray(np.array([[0, 32768, 65535]], dtype=np.uint16))
        # Build the animation in Pillow's native 16-bit PNG mode (I on older versions).
        first.save(self.path)
        with Image.open(self.path) as image:
            first = image.copy()
        second = first.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        first.save(self.path, save_all=True, append_images=[second], duration=100)
        document = ImageDocument(str(self.path))
        self.assertTrue(document.is_animated)
        for frame, expected in zip(document.frames, ([0, 128, 255], [255, 128, 0])):
            self.assertEqual(list(frame.getchannel("R").tobytes()), expected)
        with self.assertRaisesRegex(ValueError, "Save As"):
            document.save()

    def test_signed_and_floating_point_grayscale_use_the_finite_range(self):
        path = self.path.with_suffix(".tiff")
        for dtype in (np.int32, np.float32):
            with self.subTest(dtype=dtype):
                Image.fromarray(np.array([[-500, 0, 500]], dtype=dtype)).save(path)
                document = ImageDocument(str(path))
                values = list(document.base_image.getchannel("R").tobytes())
                self.assertEqual(values, [0, 127, 255])

    def test_8_bit_edits_require_a_copy_of_a_high_depth_original(self):
        Image.fromarray(np.array([[0, 65535]], dtype=np.uint16)).save(self.path)
        original = self.path.read_bytes()
        document = ImageDocument(str(self.path))
        document.set_adjustments(brightness=-10)
        for target in (None, str(self.path)):
            with self.assertRaisesRegex(ValueError, "Save As"):
                document.save(target)
            self.assertEqual(self.path.read_bytes(), original)
            self.assertTrue(document.dirty)
            self.assertEqual(document.adjustments.brightness, -10)

        copy = self.path.with_name("copy.png")
        document.save(str(copy))
        self.assertFalse(document.dirty)
        with Image.open(copy) as saved:
            self.assertEqual(saved.mode, "RGB")
            self.assertEqual(saved.tobytes(), document.base_image.tobytes())
        document.save()
        with self.assertRaisesRegex(ValueError, "Save As"):
            document.save(str(self.path))
        self.assertEqual(self.path.read_bytes(), original)

    def test_edits_never_mutate_the_original_image(self):
        document = ImageDocument(str(self.path))
        original_bytes = document.original.tobytes()
        document.rotate90()
        document.flip_horizontal()
        document.set_adjustments(brightness=40)
        document.commit_adjustments()
        self.assertEqual(document.original.tobytes(), original_bytes)

    def test_preview_is_cached_until_adjustments_change(self):
        document = ImageDocument(str(self.path))
        document.set_adjustments(brightness=25)
        first = document.preview_image()
        second = document.preview_image()
        self.assertIs(first, second)

        document.set_adjustments(contrast=10)
        self.assertIsNot(document.preview_image(), first)

    def test_commit_adjustments_is_an_undoable_edit(self):
        document = ImageDocument(str(self.path))
        document.set_adjustments(brightness=100)
        self.assertTrue(document.commit_adjustments())
        self.assertEqual(document.adjustments, Adjustments())
        self.assertEqual(document.base_image.getpixel((0, 0)), (160, 80, 40))

        self.assertTrue(document.undo())
        self.assertEqual(document.base_image.getpixel((0, 0)), (80, 40, 20))
        self.assertTrue(document.redo())
        self.assertEqual(document.base_image.getpixel((0, 0)), (160, 80, 40))

    def test_identity_commit_is_a_noop(self):
        document = ImageDocument(str(self.path))
        self.assertFalse(document.commit_adjustments())
        self.assertFalse(document.can_undo())

    def test_geometry_commits_pending_adjustment_before_transform(self):
        document = ImageDocument(str(self.path))
        document.set_adjustments(brightness=100)
        document.rotate90()
        self.assertEqual(document.size, (2, 3))

        self.assertTrue(document.undo())
        self.assertEqual(document.size, (3, 2))
        self.assertEqual(document.base_image.getpixel((0, 0)), (160, 80, 40))
        self.assertTrue(document.undo())
        self.assertEqual(document.base_image.getpixel((0, 0)), (80, 40, 20))

    def test_new_edit_clears_redo_history(self):
        document = ImageDocument(str(self.path))
        document.flip_horizontal()
        document.undo()
        self.assertTrue(document.can_redo())
        document.flip_vertical()
        self.assertFalse(document.can_redo())

    def test_undo_history_is_bounded(self):
        document = ImageDocument(str(self.path))
        for _ in range(MAX_UNDO_DEPTH + 7):
            document.flip_horizontal()
        undo_count = 0
        while document.undo():
            undo_count += 1
        self.assertEqual(undo_count, MAX_UNDO_DEPTH)

    def test_save_bakes_live_adjustments_into_memory_and_disk(self):
        document = ImageDocument(str(self.path))
        document.set_adjustments(brightness=100)

        document.save()

        with Image.open(self.path) as saved:
            saved.load()
            self.assertEqual(list(saved.getdata()), list(document.base_image.getdata()))
        self.assertEqual(document.adjustments, Adjustments())
        self.assertFalse(document.dirty)
        self.assertIs(document.preview_image(), document.base_image)
        self.assertTrue(document.can_undo())

    def test_save_as_updates_path_and_flattens_alpha_for_jpeg(self):
        rgba_path = Path(self.tempdir.name) / "alpha.png"
        target = Path(self.tempdir.name) / "converted.jpg"
        Image.new("RGBA", (2, 2), (10, 20, 30, 40)).save(rgba_path)
        document = ImageDocument(str(rgba_path))

        self.assertEqual(document.save(str(target), quality=80), str(target))

        self.assertEqual(document.path, str(target))
        with Image.open(target) as saved:
            self.assertEqual(saved.mode, "RGB")

    def test_revert_restores_loaded_pixels_and_is_undoable(self):
        document = ImageDocument(str(self.path))
        document.flip_horizontal()
        edited = document.base_image.copy()
        document.revert_to_original()
        self.assertEqual(list(document.base_image.getdata()), list(document.original.getdata()))
        document.undo()
        self.assertEqual(list(document.base_image.getdata()), list(edited.getdata()))

    def test_unloaded_document_rejects_preview_and_save(self):
        document = ImageDocument()
        with self.assertRaises(RuntimeError):
            document.preview_image()
        with self.assertRaises(RuntimeError):
            document.save(str(Path(self.tempdir.name) / "out.png"))


class AnimatedGifDocumentTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / "anim.gif"
        frames = [
            Image.new("RGB", (4, 2), (255, 0, 0)),
            Image.new("RGB", (4, 2), (0, 255, 0)),
            Image.new("RGB", (4, 2), (0, 0, 255)),
        ]
        # Durations must be multiples of 10ms: the GIF format stores timing
        # in centiseconds, so anything finer gets silently rounded on save.
        frames[0].save(
            self.path,
            save_all=True,
            append_images=frames[1:],
            duration=[50, 70, 100],
            loop=0,
        )

    def test_load_reads_every_frame_with_its_duration(self):
        document = ImageDocument(str(self.path))
        self.assertTrue(document.is_animated)
        self.assertEqual(document.frame_count, 3)
        self.assertEqual(document.frame_durations, [50, 70, 100])
        self.assertEqual(document.current_frame_index, 0)
        self.assertEqual(document.base_image.getpixel((0, 0))[:3], (255, 0, 0))

    def test_set_current_frame_switches_the_displayed_frame(self):
        document = ImageDocument(str(self.path))
        document.set_current_frame(1)
        self.assertEqual(document.current_frame_index, 1)
        self.assertEqual(document.base_image.getpixel((0, 0))[:3], (0, 255, 0))

    def test_set_current_frame_clamps_out_of_range_indices(self):
        document = ImageDocument(str(self.path))
        document.set_current_frame(99)
        self.assertEqual(document.current_frame_index, 2)
        document.set_current_frame(-5)
        self.assertEqual(document.current_frame_index, 0)

    def test_rotate_applies_to_every_frame_and_is_undoable(self):
        document = ImageDocument(str(self.path))
        document.rotate90()
        self.assertEqual(document.size, (2, 4))
        for frame in document.frames:
            self.assertEqual(frame.size, (2, 4))

        self.assertTrue(document.undo())
        self.assertEqual(document.size, (4, 2))
        for frame in document.frames:
            self.assertEqual(frame.size, (4, 2))

    def test_commit_adjustments_bakes_into_every_frame(self):
        document = ImageDocument(str(self.path))
        originals = [frame.copy() for frame in document.frames]
        document.set_adjustments(brightness=-100)
        self.assertTrue(document.commit_adjustments())
        # Every frame should be darkened, not just the one that happened to
        # be on screen when the adjustment was committed.
        for frame, original in zip(document.frames, originals):
            self.assertNotEqual(list(frame.getdata()), list(original.getdata()))

    def test_save_as_gif_round_trips_frames_and_durations(self):
        document = ImageDocument(str(self.path))
        document.rotate90()
        out_path = Path(self.tempdir.name) / "out.gif"

        document.save(str(out_path))

        with Image.open(out_path) as saved:
            self.assertTrue(saved.is_animated)
            self.assertEqual(saved.n_frames, 3)
            durations = []
            for frame in ImageSequence.Iterator(saved):
                durations.append(frame.info.get("duration"))
            self.assertEqual(durations, [50, 70, 100])
        self.assertFalse(document.dirty)

    def test_save_as_webp_and_png_preserve_animation(self):
        for ext in (".webp", ".png"):
            with self.subTest(ext=ext):
                document = ImageDocument(str(self.path))
                document.rotate90()
                out_path = Path(self.tempdir.name) / f"out{ext}"

                document.save(str(out_path))

                with Image.open(out_path) as saved:
                    self.assertTrue(saved.is_animated)
                    self.assertEqual(saved.n_frames, 3)
                    colors = [
                        frame.convert("RGB").getpixel((0, 0))
                        for frame in ImageSequence.Iterator(saved)
                    ]
                self.assertEqual(colors, [(255, 0, 0), (0, 255, 0), (0, 0, 255)])
                self.assertFalse(document.dirty)

    def test_save_as_jpeg_exports_only_the_current_frame(self):
        document = ImageDocument(str(self.path))
        document.set_current_frame(1)
        out_path = Path(self.tempdir.name) / "frame.jpg"

        document.save(str(out_path))

        with Image.open(out_path) as saved:
            self.assertFalse(getattr(saved, "is_animated", False))
            r, g, b = saved.convert("RGB").getpixel((0, 0))
            self.assertGreater(g, 200)
            self.assertLess(r, 60)

    def test_revert_to_original_restores_all_frames(self):
        document = ImageDocument(str(self.path))
        document.rotate90()
        document.revert_to_original()
        self.assertEqual(document.size, (4, 2))
        self.assertEqual(document.frame_count, 3)
        self.assertEqual(document.base_image.getpixel((0, 0))[:3], (255, 0, 0))

    def test_save_failure_preserves_original_file_and_cleans_up_temp_file(self):
        still_path = Path(self.tempdir.name) / "still.png"
        Image.new("RGB", (3, 2), (80, 40, 20)).save(still_path)
        original_bytes = still_path.read_bytes()
        document = ImageDocument(str(still_path))
        document.rotate90()

        def failing_save(img_self, fp, *args, **kwargs):
            Path(fp).write_bytes(b"partial-corrupt")
            raise OSError("disk full")

        with patch.object(Image.Image, "save", failing_save):
            with self.assertRaises(OSError):
                document.save()

        self.assertEqual(still_path.read_bytes(), original_bytes)
        self.assertTrue(document.dirty)
        self.assertEqual(
            sorted(p.name for p in Path(self.tempdir.name).iterdir()),
            ["anim.gif", "still.png"],
        )

    def test_animated_gif_save_failure_preserves_original_file_and_cleans_up_temp_file(self):
        original_bytes = self.path.read_bytes()
        document = ImageDocument(str(self.path))
        document.rotate90()

        def failing_save(img_self, fp, *args, **kwargs):
            Path(fp).write_bytes(b"partial-gif")
            raise OSError("disk full")

        with patch.object(Image.Image, "save", failing_save):
            with self.assertRaises(OSError):
                document.save()

        self.assertEqual(self.path.read_bytes(), original_bytes)
        self.assertTrue(document.dirty)
        self.assertEqual(
            [p.name for p in Path(self.tempdir.name).iterdir()],
            ["anim.gif"],
        )


if __name__ == "__main__":
    unittest.main()
