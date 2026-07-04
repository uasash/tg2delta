import tempfile
import unittest
from pathlib import Path
from unittest import mock

from golub import audio


class AudioTest(unittest.TestCase):
    def test_telegram_native_formats_pass_through(self):
        for ext in (".ogg", ".oga", ".opus"):
            self.assertEqual(audio.for_telegram(f"/tmp/v{ext}"), f"/tmp/v{ext}")

    def test_deltachat_native_formats_pass_through(self):
        for ext in (".m4a", ".aac", ".mp3"):
            self.assertEqual(audio.for_deltachat(f"/tmp/v{ext}"), f"/tmp/v{ext}")

    def test_no_ffmpeg_returns_original(self):
        with mock.patch.object(audio, "_ffmpeg", return_value=None):
            self.assertEqual(audio.for_telegram("/tmp/v.m4a"), "/tmp/v.m4a")
            self.assertEqual(audio.for_deltachat("/tmp/v.oga"), "/tmp/v.oga")

    def test_failed_conversion_returns_original(self):
        # ffmpeg «есть», но файла нет — subprocess упадёт, вернётся исходник.
        with mock.patch.object(audio, "_ffmpeg", return_value="/usr/bin/false"):
            self.assertEqual(audio.for_deltachat("/nonexistent/v.oga"),
                             "/nonexistent/v.oga")

    def test_cleanup_removes_only_converted(self):
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        audio.cleanup_converted(tmp.name, "/tmp/original.oga")
        self.assertFalse(Path(tmp.name).exists())
        # Если перекодировки не было (пути равны) — ничего не удаляется.
        tmp2 = tempfile.NamedTemporaryFile(delete=False)
        tmp2.close()
        audio.cleanup_converted(tmp2.name, tmp2.name)
        self.assertTrue(Path(tmp2.name).exists())
        Path(tmp2.name).unlink()


if __name__ == "__main__":
    unittest.main()
