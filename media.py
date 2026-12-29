"""Extract public video metadata and download a selected source format."""
from __future__ import annotations

from dataclasses import dataclass
from io import StringIO
import re
import shutil
import subprocess
from urllib.parse import parse_qs, urlsplit

import imageio_ffmpeg
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError


VIDEO_EXTS = {"mp4", "webm", "mkv", "mov"}
EXTRACTORS = ["^youtube$", "^twitter$", "^tiktok$", "^vm[.]tiktok$"]
YOUTUBE = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
TWITTER = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
TIKTOK = {"tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"}
YT_ID = re.compile(r"[A-Za-z0-9_-]{11}")


class MediaError(Exception):
    """An actionable message safe to display to a visitor."""


def normalize_link(raw):
    if not isinstance(raw, str) or len(raw) > 2048:
        raise MediaError("Введите ссылку на видео длиной до 2048 символов.")
    raw = raw.strip()
    if not raw:
        raise MediaError("Вставьте ссылку на видео.")
    if re.search(r"[\s\x00-\x1f\x7f\\]", raw):
        raise MediaError("Вставьте одну полную ссылку на видео.")
    try:
        url = urlsplit(raw if "://" in raw else "https://" + raw)
        host = url.hostname
        if url.scheme not in {"http", "https"} or url.username is not None or url.password is not None or url.port not in {None, 443}:
            raise ValueError()
    except ValueError:
        raise MediaError("Вставьте корректную ссылку на видео.") from None
    path = url.path.rstrip("/")
    if host in YOUTUBE or host == "youtu.be":
        if host == "youtu.be":
            code = path.removeprefix("/")
        elif path == "/watch":
            code = parse_qs(url.query).get("v", [""])[0]
        else:
            match = re.fullmatch(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]+)", path)
            code = match[1] if match else ""
        if not YT_ID.fullmatch(code):
            raise MediaError("Откройте отдельное видео или Shorts на YouTube и скопируйте его ссылку.")
        return "YouTube", f"https://www.youtube.com/watch?v={code}"
    if host in TWITTER:
        match = re.fullmatch(r"/([A-Za-z0-9_]+|i/web)/status/(\d{1,24})(/video/[1-9]\d?)?", path)
        if not match:
            raise MediaError("Вставьте ссылку на публикацию X с видео.")
        account, post, index = match.groups()
        return "X", f"https://x.com/{account}/status/{post}{index or ''}"
    if host in TIKTOK:
        match = re.fullmatch(r"/(@[A-Za-z0-9_.-]{1,100})/video/(\d{1,24})", path)
        if match and host not in {"vm.tiktok.com", "vt.tiktok.com"}:
            return "TikTok", f"https://www.tiktok.com{path}"
        if host in {"vm.tiktok.com", "vt.tiktok.com"} and re.fullmatch(r"/[A-Za-z0-9]{3,40}", path):
            return "TikTok", f"https://{host}{path}/"
        if host in {"www.tiktok.com", "tiktok.com"} and re.fullmatch(r"/t/[A-Za-z0-9]{3,40}", path):
            return "TikTok", f"https://www.tiktok.com{path}/"
        raise MediaError("Откройте видеоролик в TikTok и скопируйте его ссылку.")
    raise MediaError("Поддерживаются ссылки на YouTube, X и TikTok.")


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def supported_format(fmt):
    return (
        fmt.get("format_id") and fmt.get("ext") in VIDEO_EXTS | {"m4a", "aac", "opus", "mp3"}
        and isinstance(fmt.get("url"), str) and fmt["url"].startswith(("https://", "http://"))
        and not fmt.get("has_drm")
    )


def codec_is(value, *prefixes):
    return str(value).lower().startswith(prefixes)


@dataclass(frozen=True)
class Choice:
    video_id: str
    audio_id: str | None
    ext: str
    width: int
    height: int
    fps: int
    size: int
    approx: bool
    sound: bool

    @property
    def quality(self):
        return min(self.width, self.height) if self.width and self.height else self.height or self.width

    def public(self, key):
        return dict(id=key, width=self.width, height=self.height, quality=self.quality, fps=self.fps,
                    ext=self.ext.upper(), size=self.size or None, approximate=self.approx, sound=self.sound)


def format_choices(formats):
    formats = [f for f in formats if supported_format(f)]
    audio = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") != "none"]
    by_quality = {}
    for f in formats:
        if f.get("vcodec") == "none" or f.get("ext") not in VIDEO_EXTS:
            continue
        width, height = (int(number(f.get(axis))) for axis in ("width", "height"))
        muxed = f.get("acodec") != "none"
        track = None
        ext = f["ext"]
        if not muxed:
            if ext == "mp4":
                compatible = [a for a in audio if a["ext"] in {"mp4", "m4a", "aac"}]
            elif ext == "webm":
                compatible = [a for a in audio if a["ext"] in {"webm", "opus"}]
            else:
                compatible = audio
            if compatible:
                track = compatible[-1]
            elif audio:
                track = audio[-1]
                ext = "mkv"
        sources = [f, track] if track else [f]
        exact = [number(x.get("filesize")) for x in sources]
        sizes = [n or number(x.get("filesize_approx")) for n, x in zip(exact, sources)]
        size = int(sum(sizes)) if all(sizes) else 0
        choice = Choice(f["format_id"], track["format_id"] if track else None, ext, width, height,
                        round(number(f.get("fps"))), size, bool(size and not all(exact)), bool(muxed or track))
        web_friendly = ext == "mp4" and not codec_is(f.get("vcodec"), "vp9", "vp09", "hvc", "hev", "h265", "av01", "av1")
        rank = (choice.sound, web_friendly, choice.fps, muxed, str(f.get("protocol")) == "https", number(f.get("tbr")))
        if choice.quality not in by_quality or rank >= by_quality[choice.quality][0]:
            by_quality[choice.quality] = rank, choice
    if any(quality for quality in by_quality):
        by_quality.pop(0, None)
    return [by_quality[key][1] for key in sorted(by_quality, reverse=True)]


def video_info(info, source):
    if not info:
        raise MediaError("Площадка не вернула данные о видео.")
    if info.get("_type") in {"playlist", "multi_video"}:
        if source != "X":
            raise MediaError("Укажите ссылку на одно видео.")
        info = next((i for i in info.get("entries", []) if i), None) or {}
    if info.get("_type", "video") != "video" or not info.get("formats"):
        raise MediaError("По этой ссылке не найдено видео, доступное для скачивания.")
    if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
        raise MediaError("Для трансляции дождитесь, когда площадка опубликует запись.")
    return info


def thumbnail_url(raw, source):
    allowed = {"YouTube": ("ytimg.com",), "X": ("twimg.com",),
               "TikTok": ("tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktok.com", "byteoversea.com", "ibytedtos.com")}
    try:
        url = urlsplit(raw or "")
        host = url.hostname or ""
        if url.scheme == "https" and not url.username and url.port in {None, 443} and any(
                host == root or host.endswith("." + root) for root in allowed[source]):
            return raw
    except ValueError:
        pass
    return None


class Logger:
    def __init__(self):
        self.messages = StringIO()

    def debug(self, _):
        pass

    def warning(self, message):
        if self.messages.tell() < 5000:
            self.messages.write(message[:1500] + "\n")

    error = warning


def friendly_error(err, logger, source):
    message = f"{err}\n{logger.messages.getvalue()}".lower()
    if any(text in message for text in ("not a bot", "ip address is blocked", "captcha", "status code 429", "http error 429")):
        return MediaError(f"{source} ограничил доступ из этой сети. Попробуйте другой публичный ролик или повторите позже.")
    if any(text in message for text in ("private", "login required", "sign in", "log in", "age-restricted", "protected tweet")):
        return MediaError(f"{source} ограничил доступ к этому видео. Нужен ролик, доступный без входа в аккаунт.")
    if any(text in message for text in ("geo-restricted", "not available in your country", "not available in your region")):
        return MediaError(f"{source} ограничил доступ к этому видео в вашем регионе.")
    if any(text in message for text in ("drm", "no video", "no suitable extractor", "unsupported url")):
        return MediaError("Видео в этой публикации недоступно для скачивания.")
    if any(text in message for text in ("no supported javascript runtime", "no javascript runtime", "js challenge providers", "challenge solving failed")):
        return MediaError("YouTube не вернул форматы. Для проверки ссылок установите или обновите Deno либо Node.js 22+.")
    if "unavailable" in message or "not found" in message or "http error 404" in message:
        return MediaError("Видео недоступно. Проверьте ссылку и убедитесь, что ролик открывается на площадке.")
    if any(text in message for text in ("timed out", "could not resolve", "connection", "certificate_verify_failed")):
        return MediaError(f"Не удалось подключиться к {source}. Проверьте интернет и повторите попытку.")
    return MediaError(f"Не удалось получить видео с {source}. Проверьте ссылку или попробуйте другой ролик.")


def tool_opts(logger):
    runtimes = {name: {"path": path} for name in ("deno", "node") if (path := shutil.which(name))}
    return dict(quiet=True, logger=logger, noplaylist=True, playlist_items="1", allowed_extractors=EXTRACTORS,
                socket_timeout=18, retries=2, extractor_retries=1, fragment_retries=2, cachedir=False,
                skip_unavailable_fragments=False, js_runtimes=runtimes,
                ffmpeg_location=shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe())


def inspect_video(url, source):
    logger = Logger()
    try:
        with YoutubeDL(tool_opts(logger)) as ydl:
            info = video_info(ydl.extract_info(url, download=False), source)
    except DownloadError as err:
        raise friendly_error(err, logger, source) from None
    choices = format_choices(info["formats"])
    if not choices:
        raise MediaError("Площадка не вернула ни одного доступного варианта видео.")
    return dict(title=str(info.get("title") or "Видео")[:240], source=source,
                author=str(info.get("uploader") or info.get("channel") or "")[:120],
                duration=round(number(info.get("duration"))) or None,
                thumbnail=thumbnail_url(info.get("thumbnail"), source)), choices


def check_signature(path, ext):
    with path.open("rb") as stream:
        prefix = stream.read(24)
    return prefix[4:8] in {b"ftyp", b"moov", b"mdat", b"wide"} if ext in {"mp4", "mov"} else prefix.startswith(b"\x1a\x45\xdf\xa3")


def prepare_video(url, source, choice, folder, update):
    logger = Logger()
    options = tool_opts(logger)
    selector = choice.video_id + ("+" + choice.audio_id if choice.audio_id else "")
    # Formats originate in yt-dlp. Only tolerate simple IDs in its selector syntax.
    if not all(re.fullmatch(r"[A-Za-z0-9_.:-]+", v) for v in (choice.video_id, choice.audio_id) if v is not None):
        raise MediaError("Этот вариант больше недоступен. Проверьте ссылку заново.")
    progress = {}
    expected = 2 if choice.audio_id else 1
    next_check = 0

    def check_space(needed):
        if shutil.disk_usage(folder).free < needed + 32 * 1024**2:
            raise MediaError("Мало места для временного файла. Освободите место или выберите меньшее разрешение.")

    check_space(choice.size * expected if not choice.approx else 0)

    def hook(event):
        nonlocal next_check
        absolute = str(event.get("filename") or "file")
        current = number(event.get("downloaded_bytes"))
        total = number(event.get("total_bytes")) or number(event.get("total_bytes_estimate"))
        if event.get("status") == "finished":
            current = total = number(event.get("total_bytes")) or current
        if current:
            progress[absolute] = (current, total)
        written = sum(n for n, _ in progress.values())
        if written >= next_check:
            check_space(written if choice.audio_id else 0)
            next_check = written + 8 * 1024**2
        known_total = choice.size
        if len(progress) == expected and all(n for _, n in progress.values()):
            known_total = sum(n for _, n in progress.values())
        percent = min(98, round(written * 100 / known_total)) if known_total else None
        update("downloading", percent)

    def post_hook(event):
        if event.get("status") in {"started", "processing"}:
            update("finishing", None)
            if choice.audio_id and event.get("postprocessor") == "Merger" and event["status"] == "started":
                check_space(sum(n for n, _ in progress.values()))

    def match(info, *, incomplete=False):
        if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
            raise MediaError("Для трансляции дождитесь, когда площадка опубликует запись.")
        update("preparing", None)
        return None

    options.update(format=selector, merge_output_format=choice.ext, outtmpl=str(folder / "video.%(ext)s"),
                   progress_hooks=[hook], postprocessor_hooks=[post_hook], match_filter=match)
    try:
        with YoutubeDL(options) as ydl:
            video_info(ydl.extract_info(url, download=True), source)
    except DownloadError as err:
        if "requested format is not available" in str(err).lower():
            raise MediaError("Качество больше недоступно. Проверьте ссылку заново.") from None
        raise friendly_error(err, logger, source) from None
    completed = folder / f"video.{choice.ext}"
    if not completed.is_file() or completed.stat().st_size == 0:
        if len(list(folder.glob("video.f*"))) and choice.audio_id:
            raise MediaError("Не удалось объединить видео и звук. Попробуйте другое качество.")
        raise MediaError("Файл не был загружен полностью. Попробуйте другое качество.")
    if not check_signature(completed, choice.ext):
        # Some progressive streams have a transport container despite their extension.
        update("finishing", None)
        check_space(completed.stat().st_size)
        remuxed = folder / f"remuxed.{choice.ext}"
        result = subprocess.run([options["ffmpeg_location"], "-nostdin", "-v", "error", "-i", str(completed),
                                 "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", str(remuxed)],
                                capture_output=True, timeout=300)
        if result.returncode or not remuxed.is_file() or not check_signature(remuxed, choice.ext):
            raise MediaError("Площадка вернула файл в несовместимом формате. Попробуйте другое качество.")
        remuxed.replace(completed)
    return completed
