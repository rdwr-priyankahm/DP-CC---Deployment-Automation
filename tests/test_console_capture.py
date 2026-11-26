import base64
import io
import unittest
from unittest.mock import MagicMock

from PIL import Image

from console_profile import CanvasReader, ConsoleSessionExpired


class CaptureTests(unittest.TestCase):
    def test_uses_native_pixels_not_viewport_screenshot(self):
        buffer = io.BytesIO()
        Image.new("RGB", (800, 600)).save(buffer, format="PNG")
        canvas = MagicMock()
        canvas.evaluate.return_value = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
        reader = CanvasReader.__new__(CanvasReader)
        reader.image = Image
        reader.engine = MagicMock()
        reader.engine.image_to_string.return_value = "captured"
        self.assertEqual(reader.read(canvas), "captured")
        self.assertEqual(reader.engine.image_to_string.call_args.args[0].size, (2400, 1800))
        canvas.screenshot.assert_not_called()
        self.assertEqual(canvas.evaluate.call_args.kwargs["timeout"], 5000)

    def test_expired_host_session_stops_before_canvas_read(self):
        reader = CanvasReader.__new__(CanvasReader)
        reader.session_check = MagicMock(side_effect=ConsoleSessionExpired("Host session expired"))
        canvas = MagicMock()
        with self.assertRaises(ConsoleSessionExpired):
            reader.read(canvas)
        canvas.evaluate.assert_not_called()

    def test_session_is_checked_again_when_canvas_disappears(self):
        reader = CanvasReader.__new__(CanvasReader)
        reader.session_check = MagicMock(side_effect=[None, ConsoleSessionExpired("Host session expired")])
        canvas = MagicMock()
        canvas.evaluate.side_effect = RuntimeError("missing canvas")
        with self.assertRaises(ConsoleSessionExpired):
            reader.read(canvas)
        self.assertEqual(reader.session_check.call_count, 2)

    def test_invalid_capture_stops(self):
        reader = CanvasReader.__new__(CanvasReader)
        canvas = MagicMock()
        canvas.evaluate.return_value = "data:,"
        with self.assertRaisesRegex(RuntimeError, "native console pixels"):
            reader.read(canvas)

    def test_grayscale_prompt_pass_preserves_same_frame_detail(self):
        reader = CanvasReader.__new__(CanvasReader)
        reader.image = Image
        reader.engine = MagicMock()
        reader.review_image = Image.new("L", (800, 600), 120)
        reader.engine.image_to_string.return_value = "recognized prompt"
        self.assertEqual(reader.read_grayscale(), "recognized prompt")
        image = reader.engine.image_to_string.call_args.args[0]
        self.assertEqual(image.size, (3200, 2400))
        self.assertEqual(image.getpixel((10, 10)), 135)

    def test_interface_row_uses_same_frame_grayscale_without_value_substitution(self):
        reader = CanvasReader.__new__(CanvasReader)
        reader.image = Image
        reader.engine = MagicMock()
        reader.review_image = Image.new("L", (800, 600), 120)
        reader.ocr_image = Image.new("L", (2400, 1800), 255)
        reader.engine.image_to_data.return_value = {
            "text": ["Management", "Interface", "Gl"],
            "block_num": [1, 1, 1], "par_num": [1, 1, 1], "line_num": [1, 1, 1],
            "top": [1500, 1500, 1500], "height": [30, 30, 30],
            "left": [0, 300, 630], "width": [240, 240, 42],
        }
        for observed in ("Management Interface G1", "Management Interface G2", "Management Interface Gl"):
            reader.engine.image_to_string.return_value = observed
            self.assertEqual(reader.read_review_interface(), observed)
            row = reader.engine.image_to_string.call_args.args[0]
            self.assertEqual(row.size, (912, 56))
            self.assertEqual(row.getpixel((10, 10)), 135)
            self.assertEqual(reader.engine.image_to_string.call_args.kwargs["config"], "--psm 7")

    def test_ambiguous_or_input_prompt_rows_do_not_trigger_fallback(self):
        reader = CanvasReader.__new__(CanvasReader)
        reader.engine = MagicMock()
        reader.ocr_image = Image.new("L", (2400, 1800))
        for words, lines in [(["Physical", "Management", "Interface", "G1"], [1]*4),
                             (["Management", "Interface", "Gl"]*2, [1]*3 + [2]*3)]:
            reader.engine.image_to_data.return_value = {
                "text": words, "block_num": [1]*len(words), "par_num": [1]*len(words), "line_num": lines,
            }
            self.assertEqual(reader.read_review_interface(), "")
        reader.engine.image_to_string.assert_not_called()