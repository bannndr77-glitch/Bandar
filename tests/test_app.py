import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app  # noqa: E402


class UrlValidationTests(unittest.TestCase):
    def test_supported_platforms(self):
        cases = {
            "https://www.youtube.com/watch?v=abc": "youtube",
            "https://youtu.be/abc": "youtube",
            "https://www.tiktok.com/@user/video/123": "tiktok",
            "https://www.instagram.com/reel/abc/": "instagram",
            "https://www.facebook.com/watch/?v=1": "facebook",
            "https://x.com/user/status/1": "x",
            "https://www.snapchat.com/spotlight/abc": "snapchat",
            "https://www.pinterest.com/pin/1/": "pinterest",
            "https://www.reddit.com/r/videos/comments/1/x/": "reddit",
            "https://vimeo.com/123": "vimeo",
            "https://www.dailymotion.com/video/x1": "dailymotion",
            "https://www.twitch.tv/videos/1": "twitch",
            "https://www.threads.net/@user/post/abc": "threads",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(app.detect_platform(url)[0], expected)

    def test_rejects_unsafe_or_unsupported(self):
        for url in [
            "http://www.youtube.com/watch?v=abc",          # not https
            "https://youtube.com.evil.example/watch?v=1",  # look-alike host
            "https://127.0.0.1/admin",                      # SSRF target
            "https://169.254.169.254/latest/meta-data/",    # cloud metadata
            "https://user:pass@www.youtube.com/watch?v=1",  # embedded creds
            "https://example.com/video.mp4",                # unsupported
            "",
        ]:
            with self.subTest(url=url):
                with self.assertRaises(app.ApiError):
                    app.detect_platform(url)

    def test_rights_confirmation_required(self):
        with self.assertRaises(app.ApiError):
            app.require_rights({})
        app.require_rights({"rightsConfirmed": True})  # no raise

    def test_only_real_formats_are_listed(self):
        info = {"formats": [
            {"format_id": "18", "height": 360, "width": 640, "ext": "mp4",
             "vcodec": "avc1", "acodec": "mp4a", "filesize": 1000},
            {"format_id": "137", "height": 1080, "width": 1920, "ext": "mp4",
             "vcodec": "avc1", "acodec": "none", "filesize": 5000},
            {"format_id": "140", "height": None, "ext": "m4a",
             "vcodec": "none", "acodec": "mp4a"},
        ]}
        formats = app.public_formats(info)
        labels = [f["label"] for f in formats]
        self.assertIn("1080p Full HD", labels)
        self.assertIn("360p", labels)
        self.assertNotIn("720p HD", labels)  # not offered: not really available
        exts = [f["ext"] for f in formats]
        self.assertIn("mp3", exts)
        self.assertIn("m4a", exts)
        # Leading entry is the best *real* quality (1080p here, not invented).
        self.assertEqual(formats[0]["formatId"], "best-video")
        self.assertEqual(formats[0]["height"], 1080)
        # H.264 MP4 is flagged as iOS-Photos compatible.
        f1080 = next(f for f in formats if f["height"] == 1080 and not f.get("isBest"))
        self.assertTrue(f1080["iosCompatible"])

    def test_gif_params_validation(self):
        ok = app.validate_gif_params(
            {"start": 2, "end": 7, "width": 480, "fps": 15, "quality": "high"}, 60)
        self.assertEqual((ok["start"], ok["end"], ok["width"]), (2.0, 7.0, 480))
        for bad in [
            {"start": 5, "end": 5},                    # empty segment
            {"start": 0, "end": 60},                   # over the 30s cap
            {"start": -1, "end": 3},                   # negative start
            {"start": 0, "end": 3, "width": 9999},     # unsupported width
            {"start": 0, "end": 3, "fps": 60},         # unsupported fps
            {"start": 90, "end": 95},                  # past video end
        ]:
            with self.subTest(bad=bad):
                with self.assertRaises(app.ApiError):
                    app.validate_gif_params(bad, 60)


if __name__ == "__main__":
    unittest.main()
