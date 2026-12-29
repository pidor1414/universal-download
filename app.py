"""Universal Download, single user HTTP service on the loopback interface."""
from __future__ import annotations

import argparse
import _thread
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import threading
import time
from urllib.request import urlopen
from urllib.parse import quote
import webbrowser

from flask import Flask, Response, abort, jsonify, request, send_file
from waitress import create_server
from werkzeug.exceptions import HTTPException

from media import OUTPUTS, Choice, MediaError, inspect_video, normalize_link, prepare_video


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024
app.json.ensure_ascii = False
pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="video")
inspect_slots = threading.BoundedSemaphore(3)
lock = threading.RLock()
changes = threading.Condition(lock)
lookup_locks = [threading.Lock() for _ in range(32)]
TTL = 15 * 60
last_request = time.monotonic()
cache = tempfile.TemporaryDirectory(prefix="universal-download-", ignore_cleanup_errors=True)


@dataclass
class Analysis:
    url: str
    source: str
    metadata: dict
    snapshot: tuple = field(repr=False)
    formats: dict[str, Choice]
    expires: float = field(default_factory=lambda: time.monotonic() + TTL)


@dataclass
class Job:
    name: str
    folder: Path
    stage: str = "waiting"
    percent: int | None = None
    error: str | None = None
    file: Path | None = None
    expires: float | None = None
    cancelled: bool = False
    streaming: Path | None = None
    length: int = 0
    readers: int = 0

    def offer_stream(self, path, length):
        with lock:
            self.streaming, self.length = path, length

    def update(self, stage, percent):
        with lock:
            if self.cancelled:
                raise MediaError("Загрузка отменена.")
            self.stage, self.percent = stage, percent
            if self.readers:
                changes.notify_all()


analyses: dict[str, Analysis] = {}
jobs: dict[str, Job] = {}


def expire():
    now = time.monotonic()
    with lock:
        for key in list(analyses):
            if analyses[key].expires <= now:
                del analyses[key]
        for key, job in list(jobs.items()):
            if not job.readers and job.expires and job.expires <= now:
                try:
                    if job.folder.exists():
                        shutil.rmtree(job.folder)
                except OSError:
                    continue  # The browser can still be reading the file on Windows.
                del jobs[key]


def cleaner(idle_minutes):
    while True:
        time.sleep(60)
        expire()
        if idle_minutes and time.monotonic() - last_request > idle_minutes * 60:
            with lock:
                if not jobs:
                    _thread.interrupt_main()
                    return


def filename(title, choice, target):
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f\u202a-\u202e\u2066-\u2069]', ' ', title)
    base = " ".join(base.split()).encode("utf-8")[:180].decode("utf-8", "ignore").strip(" .")
    suffix = f" ({choice.quality}p)" if choice.quality else ""
    if re.fullmatch(r"(?i)(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?", base):
        base = "_" + base
    return f"{base or 'Video'}{suffix}.{target}"


def run_job(job, analysis, choice, target):
    try:
        job.update("preparing", None)
        job.folder.mkdir()
        result = prepare_video(analysis.snapshot, analysis.source, choice, job.folder,
                               job.update, job.offer_stream, target)
        with lock:
            job.update("ready", 100)
            job.file = result
            job.expires = time.monotonic() + TTL
    except Exception as exc:
        if not isinstance(exc, MediaError):
            app.logger.exception("Ошибка подготовки файла")
        with lock:
            if not job.readers:
                shutil.rmtree(job.folder, ignore_errors=True)
            if not job.cancelled and job.stage != "converting":
                for key, entry in list(analyses.items()):
                    if entry is analysis:
                        del analyses[key]
            job.error = str(exc) if isinstance(exc, MediaError) else "Не удалось подготовить файл. Проверьте свободное место и повторите попытку."
            job.stage = "error"
            job.expires = time.monotonic() + 60
            changes.notify_all()


@app.before_request
def local_requests():
    global last_request
    if not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::\d{1,5})?", request.host):
        abort(403)
    if request.path.startswith("/api/"):
        if request.headers.get("Sec-Fetch-Site") not in {None, "same-origin", "none"}:
            abort(403)
        if request.method == "POST":
            if request.headers.get("Origin", request.host_url[:-1]) != request.host_url[:-1]:
                abort(403)
            if not request.is_json:
                abort(415)
    last_request = time.monotonic()


@app.after_request
def headers(response):
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' https:; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "private, no-store"
    return response


@app.errorhandler(MediaError)
def problem(exc):
    return jsonify(error=str(exc)), 422


@app.errorhandler(HTTPException)
def http_error(exc):
    message = {413: "Ссылка слишком длинная.", 404: "Файл или страница не найдены.",
               403: "Откройте сайт по локальному адресу и повторите попытку."}.get(exc.code)
    return jsonify(error=message or "Не удалось выполнить запрос. Попробуйте ещё раз."), exc.code


@app.get("/")
def index():
    return app.send_static_file("index.html")


@app.get("/api/health")
def health():
    return "Universal Download"


def payload():
    data = request.get_json()
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        abort(400)
    return data


@app.post("/api/inspect")
def inspect():
    source, url = normalize_link(payload().get("url", ""))
    with lookup_locks[hash(url) % len(lookup_locks)]:
        return lookup(source, url)


def analysis_response(key, entry):
    return jsonify(**entry.metadata, id=key, url=entry.url, outputs=OUTPUTS,
                   formats=[f.public(i) for i, f in entry.formats.items()])


def lookup(source, url):
    with lock:
        for key, entry in analyses.items():
            if entry.url == url and entry.expires > time.monotonic():
                return analysis_response(key, entry)
    if not inspect_slots.acquire(blocking=False):
        return jsonify(error="Уже проверяем несколько ссылок. Попробуйте через минуту."), 429
    try:
        info, formats, snapshot = inspect_video(url, source)
    finally:
        inspect_slots.release()
    key = secrets.token_urlsafe(24)
    options = {str(i): f for i, f in enumerate(formats)}
    with lock:
        if len(analyses) >= 64:
            del analyses[next(iter(analyses))]
        entry = Analysis(url, source, info, snapshot, options)
        analyses[key] = entry
    return analysis_response(key, entry)


@app.post("/api/jobs")
def create_job():
    data = payload()
    expire()
    with lock:
        analysis = analyses.get(data.get("id"))
        if not analysis:
            return jsonify(error="Срок действия ссылки истёк. Найдите видео ещё раз."), 410
        choice = analysis.formats.get(data.get("format"))
        if not choice:
            raise MediaError("Выберите доступное качество видео.")
        target = data.get("output", choice.ext)
        if target not in OUTPUTS:
            raise MediaError("Выберите формат из списка.")
        if sum(job.expires is None for job in jobs.values()) >= 4:
            return jsonify(error="В очереди уже четыре видео. Дождитесь окончания загрузки."), 429
        key = secrets.token_urlsafe(24)
        job = Job(filename(analysis.metadata["title"], choice, target), Path(cache.name) / key)
        jobs[key] = job
        pool.submit(run_job, job, analysis, choice, target)
    return jsonify(id=key), 202


@app.get("/api/jobs/<key>")
def status(key):
    with lock:
        job = jobs.get(key)
        if not job:
            return jsonify(error="Файл больше не хранится на сервере. Скачайте видео заново."), 410
        return jsonify(stage=job.stage, percent=job.percent, error=job.error, streaming=bool(job.streaming),
                       size=job.file.stat().st_size if job.file else None)


@app.post("/api/jobs/<key>/cancel")
def cancel(key):
    with lock:
        if job := jobs.get(key):
            job.cancelled = True
            changes.notify_all()
            if job.expires:
                job.expires = time.monotonic()
    return "", 204


def growing_file(job):
    # Read only bytes already written by yt-dlp. A short response is an
    # interrupted transfer, never a successful truncated download.
    def chunks():
        with job.streaming.open("rb") as stream:
            while stream.tell() < job.length:
                with changes:
                    if job.error or job.cancelled:
                        break
                    ready = job.file is not None
                block = stream.read(min(128 * 1024, job.length - stream.tell()))
                if block:
                    yield block
                elif ready:
                    break
                else:
                    with changes:
                        changes.wait(timeout=.25)

    def release():
        with lock:
            job.readers -= 1

    response = Response(chunks(), mimetype="application/octet-stream")
    response.headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(job.name, safe="")
    response.content_length = job.length
    job.readers += 1
    response.call_on_close(release)
    return response


@app.get("/api/files/<key>")
def get_file(key):
    with lock:
        job = jobs.get(key)
        if not job or job.cancelled or job.error:
            abort(404)
        if not job.file:
            if job.streaming and request.method == "GET" and not job.readers:
                return growing_file(job)
            abort(409)
        job.expires = time.monotonic() + TTL
        return send_file(job.file, download_name=job.name, as_attachment=True, conditional=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--idle-minutes", type=int, default=0)
    args = parser.parse_args()
    address = f"http://127.0.0.1:{args.port}/"
    try:
        with urlopen(address + "api/health", timeout=1) as reply:
            if reply.read(64) == b"Universal Download":
                if args.open:
                    webbrowser.open(address)
                print("Universal Download уже запущен", address)
                return
    except OSError:
        pass
    try:
        server = create_server(app, host="127.0.0.1", port=args.port, threads=8, channel_timeout=300)
    except OSError:
        raise SystemExit(f"Порт {args.port} занят. Укажите другой порт с помощью --port.")
    threading.Thread(target=cleaner, args=(args.idle_minutes,), daemon=True).start()
    print(f"Universal Download   {address}\nОставьте это окно открытым. Для остановки нажмите Ctrl+C.", flush=True)
    if args.open:
        webbrowser.open(address)
    try:
        server.run()
    finally:
        with lock:
            for job in jobs.values():
                job.cancelled = True
        pool.shutdown(wait=True, cancel_futures=True)
        cache.cleanup()


if __name__ == "__main__":
    main()
