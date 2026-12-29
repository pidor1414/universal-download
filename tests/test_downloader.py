"""Offline tests, including a real local yt-dlp download and FFmpeg merge."""
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import app
import media


class Formats(unittest.TestCase):
    def test_share_links(self):
        for link, source, canonical in [
            ("https://youtu.be/jNQXAC9IVRw?si=a", "YouTube", "https://www.youtube.com/watch?v=jNQXAC9IVRw"),
            ("youtube.com/shorts/jNQXAC9IVRw", "YouTube", "https://www.youtube.com/watch?v=jNQXAC9IVRw"),
            ("https://twitter.com/test/status/123/video/2?s=19", "X", "https://x.com/test/status/123/video/2"),
            ("https://m.tiktok.com/@demo/video/12?x=y", "TikTok", "https://www.tiktok.com/@demo/video/12"),
            ("vt.tiktok.com/AbC123/", "TikTok", "https://vt.tiktok.com/AbC123/"),
        ]:
            with self.subTest(link=link):
                self.assertEqual(media.normalize_link(link), (source, canonical))

    def test_reject_other_hosts_and_non_video_links(self):
        for link in [
            "https://x.com@127.0.0.1/a/status/123", "https://x.com.test/a/status/123",
            "https://www.youtube.com/playlist?list=a", "file:///test.mp4", "https://tiktok.com/@demo",
            "https://x.com:1234/a/status/12", "https://[bad", "https://youtu.be/jNQXAC9IVRw bad",
        ]:
            with self.subTest(link=link), self.assertRaises(media.MediaError):
                media.normalize_link(link)

    def test_vertical_and_audio_choice(self):
        base = dict(url="https://example.test/a", height=1920, width=1080, vcodec="h264",
                    acodec="none", ext="mp4", filesize=100)
        choices = media.format_choices([
            dict(base, format_id="web", ext="webm", vcodec="vp9"),
            dict(base, format_id="high"),
            dict(base, format_id="protected", width=2160, height=3840, has_drm=True),
            dict(base, format_id="low", width=360, height=640, acodec="aac"),
            dict(base, format_id="audio", vcodec="none", acodec="aac", ext="m4a", filesize=20),
        ])
        self.assertEqual([x.quality for x in choices], [1080, 360])
        self.assertEqual((choices[0].video_id, choices[0].audio_id, choices[0].size), ("high", "audio", 120))
        self.assertTrue(all(x.sound for x in choices))
        self.assertIsNone(choices[1].audio_id)


class SilentHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/direct.mp4":
            self.send_response(200)
            self.send_header("Content-Length", str(len(self.server.content)))
            self.end_headers()
            self.wfile.write(self.server.content[:262144])
            self.server.resume.wait(timeout=10)
            self.wfile.write(self.server.content[262144:])
            return
        self.server.overlap.wait(timeout=8)
        super().do_GET()


@contextmanager
def local_media():
    with tempfile.TemporaryDirectory() as directory:
        ffmpeg = media.tool_opts(None)["ffmpeg_location"]
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=15:d=1",
                        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=1",
                        "-map", "0:v", "-c:v", "libx264", "video.mp4",
                        "-map", "1:a", "-c:a", "aac", "sound.m4a"], cwd=directory, check=True)
        with ThreadingHTTPServer(("127.0.0.1", 0), partial(SilentHandler, directory=directory)) as server:
            server.overlap = threading.Barrier(2)
            server.resume = threading.Event()
            server.content = (Path(directory) / "video.mp4").read_bytes() + bytes(524288)
            server.calls = 0
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}/"

            class LocalDL(media.YoutubeDL):
                def extract_info(self, url, download=True, **kwargs):
                    server.calls += 1
                    return self.process_ie_result(dict(
                        id="sample", title="Тест / пример", extractor_key="Fixture", extractor="fixture",
                        webpage_url=url, duration=1,
                        formats=[
                            dict(format_id="direct", ext="mp4", vcodec="h264", acodec="aac",
                                 width=80, height=45, url=base+"direct.mp4"),
                            dict(format_id="sound", ext="m4a", vcodec="none", acodec="aac", url=base+"sound.m4a"),
                            dict(format_id="high", ext="mp4", vcodec="h264", acodec="none",
                                 width=160, height=90, url=base+"video.mp4"),
                        ]
                    ), download=download)

            try:
                with patch.object(media, "YoutubeDL", LocalDL):
                    yield Path(directory), ffmpeg, server
            finally:
                server.resume.set()
                server.shutdown()
                thread.join()


class API(unittest.TestCase):
    def test_video_containers(self):
        with local_media() as (folder, ffmpeg, _):
            source = folder / "source.mp4"
            subprocess.run([ffmpeg, "-v", "error", "-i", "video.mp4", "-i", "sound.m4a",
                            "-c", "copy", str(source)], cwd=folder, check=True)
            for target in media.OUTPUTS:
                with self.subTest(target=target):
                    sample = folder / ("test-" + target + ".mp4")
                    sample.write_bytes(source.read_bytes())
                    video = media.convert_video(sample, target, {"duration": 1, "vcodec": "h264",
                                                "acodec": "aac"}, lambda *_: None)
                    self.assertEqual(video.suffix, "." + target)
                    subprocess.run([ffmpeg, "-v", "error", "-i", str(video), "-map", "0:v:0",
                                    "-map", "0:a:0", "-f", "null", "-"], check=True)

    def setUp(self):
        self.client = app.app.test_client()
        app.analyses.clear()

    def test_stream_before_completion(self):
        with local_media() as (_, _, server):
            info = self.client.post("/api/inspect", json={"url": "youtu.be/jNQXAC9IVRw"}).json
            start = self.client.post("/api/jobs", json={"id": info["id"], "format": "1"})
            key = start.json["id"]
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                state = self.client.get("/api/jobs/" + key).json
                if state["streaming"] or state["error"]:
                    break
                time.sleep(.05)
            self.assertTrue(state["streaming"], state)
            with self.client.get("/api/files/" + key, buffered=False) as response:
                first = next(response.response)
                self.assertEqual(first, server.content[:len(first)])
                self.assertEqual(app.jobs[key].stage, "downloading")
                server.resume.set()
                self.assertEqual(first + b"".join(response.response), server.content)
            self.assertEqual(app.jobs[key].readers, 0)
            self.assertEqual(server.calls, 1)

    def test_expired_cache(self):
        with local_media() as (_, _, server):
            def search():
                return self.client.post("/api/inspect", json={"url":"youtu.be/jNQXAC9IVRw"}).json["id"]
            key = search()
            app.analyses[key].expires = time.monotonic() - 1
            self.assertNotEqual(key, search())
            self.assertEqual(server.calls, 2)

    def test_origin_and_host(self):
        self.assertEqual(self.client.post("/api/inspect", json={}, headers={"Origin": "https://test.example"}).status_code, 403)
        self.assertEqual(self.client.get("/", headers={"Host": "test.example"}).status_code, 403)
        self.assertEqual(self.client.post("/api/jobs", data="{}").status_code, 415)
        self.assertEqual(self.client.post("/api/jobs", json={"id": "missing", "format": "1"}).status_code, 410)

    def test_full_download(self):
        with local_media() as (folder, ffmpeg, server):
            resp = self.client.post("/api/inspect", json={"url": "https://youtu.be/jNQXAC9IVRw"})
            self.assertEqual(resp.status_code, 200, resp.text)
            data = resp.json
            again = self.client.post("/api/inspect", json={"url":"youtube.com/watch?v=jNQXAC9IVRw"})
            self.assertEqual(again.json, data)
            self.assertEqual(data["formats"][0]["quality"], 90)
            self.assertNotIn("127.0.0.1", resp.text)
            self.assertEqual(self.client.post("/api/jobs", json={"id": data["id"], "format": "0", "output": "../bad"}).status_code, 422)
            self.assertEqual(self.client.post("/api/jobs", json={"id": data["id"], "format": "best"}).status_code, 422)
            start = self.client.post("/api/jobs", json={"id": data["id"], "format": data["formats"][0]["id"]})
            key = start.json["id"]
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                state = self.client.get("/api/jobs/" + key).json
                if state["stage"] in ("ready", "error"):
                    break
                time.sleep(.1)
            self.assertEqual(state["stage"], "ready", state)
            self.assertEqual(server.calls, 1)
            with self.client.get("/api/files/" + key) as response:
                self.assertEqual(response.status_code, 200)
                self.assertIn("attachment", response.headers["Content-Disposition"])
                self.assertEqual(len(response.data), state["size"])
                (folder / "test.mp4").write_bytes(response.data)
            subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", "test.mp4",
                            "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"], cwd=folder, check=True)
            app.jobs[key].expires = time.monotonic()
            app.expire()
            self.assertEqual(self.client.get("/api/files/" + key).status_code, 404)
