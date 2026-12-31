"""Token-protected YouTube download service used by the FK-YT-Download shortcut.

Every response the shortcut reads is JSON with a "status" of working, done or error,
and errors always carry a "message" that can be shown to the user as is.

While a job runs, "text" describes what it is doing and "step" counts the changes. A client that
sends the last step it saw gets an answer, with "news" set to yes, as soon as there is a new text.
"""

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import signal
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import updater

API_TOKEN = os.environ.get("API_TOKEN", "")
JOBS_DIR = Path(os.environ.get("DATA_DIR", "/data")) / "jobs"
KEEP_SECONDS = int(os.environ.get("KEEP_MINUTES", "30")) * 60
JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT_MINUTES", "60")) * 60
UPDATE_SECONDS = 24 * 3600
LONG_POLL_SECONDS = 20
MAX_OPEN_JOBS = 10

if len(API_TOKEN) < 32:
    raise SystemExit("API_TOKEN must be set to at least 32 characters. Run ./setup.sh to create one.")

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
log = logging.getLogger("ytdl")

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
QUALITIES = {"1080", "720", "480", "audio"}


@dataclass
class Job:
    id: str
    video_id: str
    quality: str
    status: str = "working"
    message: str = ""
    file: Path | None = None
    filename: str = ""
    finished_at: float = 0
    text: str = ""
    step: int = 0
    percent: int = 0
    reported_at: float = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def dir(self) -> Path:
        return JOBS_DIR / self.id

    def public(self) -> dict:
        return {"id": self.id, "status": self.status, "message": self.message,
                "filename": self.filename, "text": self.text, "step": self.step}

    def wake(self) -> None:
        """Answer every request that is waiting for this job."""
        self.changed.set()
        self.changed = asyncio.Event()

    def report(self, text: str, percent: int = 0) -> None:
        self.text, self.percent, self.reported_at = text, percent, time.monotonic()
        self.step += 1
        self.wake()

    def report_percent(self, percent: int, text: str) -> None:
        """Each text becomes a notification, so only pass on progress worth interrupting for."""
        gained, waited = percent - self.percent, time.monotonic() - self.reported_at
        if percent < 95 and (gained >= 20 and waited >= 10 or gained >= 1 and waited >= 120):
            self.report(text, percent)


class JobError(Exception):
    """A failure whose text is safe and useful to show on the phone."""


jobs: dict[str, Job] = {}
tasks: set[asyncio.Task] = set()
download_slots = asyncio.Semaphore(2)  # so one long video does not hold up a short one


# --- Input -----------------------------------------------------------------

def extract_video_id(text: str) -> str | None:
    """Find the video ID in shared text. Only the ID is ever passed on to yt-dlp."""
    for url in re.findall(r"https?://[^\s<>\"']+", text):
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
        except ValueError:
            continue
        path = [p for p in parts.path.split("/") if p]
        candidate = None
        if host == "youtu.be" and path:
            candidate = path[0]
        elif host in YOUTUBE_HOSTS and path:
            if path[0] == "watch":
                candidate = parse_qs(parts.query).get("v", [None])[0]
            elif path[0] in {"shorts", "live", "embed"} and len(path) > 1:
                candidate = path[1]
        if candidate and VIDEO_ID.fullmatch(candidate):
            return candidate
    return None


def safe_filename(title: str, suffix: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title)
    name = re.sub(r"\s+", " ", name).strip(" .")
    while len(name.encode()) > 180:
        name = name[:-1]
    return (name.strip(" .") or "video") + suffix


def readable_size(size: float) -> str:
    if size >= 1e9:
        return f"{size / 1e9:.1f} GB"
    return f"{size / 1e6:.0f} MB" if size >= 1e7 else f"{max(size / 1e6, 0.1):.1f} MB"


def readable_time(seconds: float) -> str:
    return f"{max(round(seconds), 1)} s" if seconds < 90 else f"{round(seconds / 60)} min"


# --- Downloading -----------------------------------------------------------

async def run(*cmd: str, timeout: float,
              on_line: Callable[[str], None] | None = None) -> tuple[int, str, str]:
    """Run a command, killing its whole process group on timeout or cancellation."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        limit=2**20,
        env=updater.tool_env(),
    )

    async def read_output() -> str:
        lines = []
        async for raw in proc.stdout:
            lines.append(raw.decode(errors="replace"))
            if on_line:
                on_line(lines[-1].strip())
        return "".join(lines)

    try:
        out, err, _ = await asyncio.wait_for(
            asyncio.gather(read_output(), proc.stderr.read(), proc.wait()), timeout)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        raise
    return proc.returncode or 0, out, err.decode(errors="replace")


def ytdlp_command(job: Job, now: str) -> list[str]:
    cmd = [
        updater.tool("yt-dlp"),
        "--ignore-config", "--no-playlist", "--no-simulate",
        "--match-filters", "!is_live & live_status!=is_upcoming",
        "--retries", "5", "--socket-timeout", "30",
        # Every output line is a word saying what it is, followed by JSON.
        "--print", "video:info %(.{title,width,height,filesize,filesize_approx})j",
        "--print", "after_move:file %(filepath)j",
        "--progress", "--newline", "--progress-delta", "1",
        "--progress-template", "download:progress %(progress.{status,downloaded_bytes,speed})j",
        "--progress-template", "postprocess:processing %(progress.status)j",
        "--output", str(job.dir / "media.%(ext)s"),
    ]
    if job.quality == "audio":
        cmd += ["--format", "ba[acodec^=mp4a]/ba/b", "--extract-audio", "--audio-format", "m4a",
                "--embed-metadata"]
    else:
        # iPhones and Photos need H.264 + AAC. "res" is the shorter side, so Shorts work too.
        cmd += ["--format", "bv[vcodec^=avc1]+ba[acodec^=mp4a]/b[vcodec^=avc1]/bv*+ba/b",
                "--format-sort", f"res:{job.quality}",
                "--merge-output-format", "mp4", "--remux-video", "mp4",
                "--postprocessor-args",
                f"Merger+ffmpeg_o:-metadata creation_time={now} -movflags +faststart"]
    return cmd + ["--", f"https://www.youtube.com/watch?v={job.video_id}"]


class DownloadOutput:
    """Follows yt-dlp's output and reports what it is doing."""

    def __init__(self, job: Job):
        self.job = job
        self.title = ""
        self.path: Path | None = None
        self.total = 0.0
        self.earlier_files = 0.0  # Video and audio arrive as separate files.
        self.processing = False

    def __call__(self, line: str) -> None:
        kind, _, rest = line.partition(" ")
        try:
            data = json.loads(rest)
        except ValueError:
            return
        if kind == "info":
            self.title = data.get("title") or "video"
            self.total = data.get("filesize") or data.get("filesize_approx") or 0
            details = []
            if self.job.quality != "audio" and data.get("width") and data.get("height"):
                details.append(f"{min(data['width'], data['height'])}p")
            if self.total:
                details.append(f"about {readable_size(self.total)}")
            self.job.report(f"Downloading: {self.title[:80]}"
                            + (f" ({', '.join(details)})" if details else ""))
        elif kind == "progress":
            self.progress(data)
        elif kind == "processing" and not self.processing:
            self.processing = True
            self.job.report("Download finished. Processing the file.")
        elif kind == "file":
            self.path = Path(data)

    def progress(self, data: dict) -> None:
        loaded = self.earlier_files + (data.get("downloaded_bytes") or 0)
        if data.get("status") == "finished":
            self.earlier_files = loaded
        elif self.total:
            percent = int(100 * loaded / self.total)
            text = f"Downloading: {percent} %"
            if speed := data.get("speed"):
                left = max(self.total - loaded, 0) / speed
                text += f", {readable_size(speed)}/s, about {readable_time(left)} left"
            self.job.report_percent(percent, text)


async def prepare_for_photos(job: Job, path: Path, now: str) -> Path:
    """Make sure the iPhone can play the video and Photos sorts it as new.

    Merged downloads normally pass straight through. A single-file download still carries
    YouTube's old date and is rewritten without re-encoding. Real conversion happens only when
    YouTube offered no H.264 version, which is rare and slow on a Pi.
    """
    _, out, _ = await run("ffprobe", "-v", "error", "-show_entries",
                          "stream=codec_name:format=duration:format_tags=creation_time", "-of", "json",
                          str(path), timeout=60)
    info = json.loads(out)
    codecs = {stream.get("codec_name") for stream in info.get("streams", [])}
    created = info.get("format", {}).get("tags", {}).get("creation_time", "")
    if codecs - {"h264", "hevc", "aac"}:
        log.info("Converting to H.264, no compatible format was offered")
        job.report("Converting for iPhone. This can take a while.")
        encode = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                  "-c:a", "aac", "-b:a", "160k"]
    elif created[:19] != now[:19]:
        encode = ["-c", "copy"]
    else:
        return path
    duration = float(info.get("format", {}).get("duration") or 0)

    def converted(line: str) -> None:
        key, _, value = line.partition("=")
        if key == "out_time_us" and value.isdigit() and duration:
            percent = int(int(value) / 1e4 / duration)
            job.report_percent(percent, f"Converting for iPhone: {percent} %")

    target = path.with_name("prepared.mp4")
    code, _, err = await run(
        "ffmpeg", "-v", "error", "-progress", "pipe:1", "-y", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?", *encode,
        "-metadata", f"creation_time={now}", "-movflags", "+faststart", str(target),
        timeout=JOB_TIMEOUT, on_line=converted)
    if code:
        log.error("ffmpeg failed: %s", err[-2000:])
        raise JobError("The video could not be converted for iPhone.")
    path.unlink()
    return target


async def download(job: Job) -> None:
    job.dir.mkdir(parents=True)
    started = time.monotonic()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    output = DownloadOutput(job)
    code, _, err = await run(*ytdlp_command(job, now), timeout=JOB_TIMEOUT, on_line=output)
    if code:
        log.error("yt-dlp failed for %s: %s", job.video_id, err[-2000:])
        if "confirm you" in err and "not a bot" in err:
            raise JobError("YouTube is refusing downloads from your internet connection right now. "
                           "This usually passes, so try again in a few hours.")
        errors = re.findall(r"^ERROR: (?:\[[^\]]+\] )?(?:[\w-]{11}: )?(.+)$", err, re.M)
        raise JobError(errors[-1][:300] if errors else "The download failed.")
    if not output.path:
        raise JobError("Live streams and upcoming videos cannot be downloaded.")
    path = output.path
    if job.quality != "audio":
        path = await prepare_for_photos(job, path, now)
    job.file = path
    job.filename = safe_filename(output.title, path.suffix)
    size, took = readable_size(path.stat().st_size), readable_time(time.monotonic() - started)
    log.info("Job %s took %s for %s", job.id[:6], took, size)
    job.status = "done"
    job.report(f"Ready after {took}. Now sending {size} to your device.")


async def process(job: Job) -> None:
    try:
        if download_slots.locked():
            job.report("Waiting for other downloads to finish.")
        async with download_slots:
            log.info("Job %s started: %s at %s", job.id[:6], job.video_id, job.quality)
            await download(job)
    except JobError as exc:
        job.status, job.message = "error", str(exc)
    except TimeoutError:
        job.status, job.message = "error", "The download took too long and was stopped."
    except Exception:
        log.exception("Job %s crashed", job.id[:6])
        job.status, job.message = "error", "The service hit an unexpected error."
    finally:
        job.finished_at = time.monotonic()
        job.wake()
        if job.status != "done":
            shutil.rmtree(job.dir, ignore_errors=True)
        log.info("Job %s finished: %s %s", job.id[:6], job.status, job.message)


# --- Background upkeep -----------------------------------------------------

async def clean_up_forever() -> None:
    while True:
        await asyncio.sleep(60)
        for job in list(jobs.values()):
            if job.finished_at and time.monotonic() - job.finished_at > KEEP_SECONDS:
                shutil.rmtree(job.dir, ignore_errors=True)
                del jobs[job.id]


async def update_forever() -> None:
    while True:
        try:
            await asyncio.to_thread(updater.update)
        except Exception:
            log.exception("Update failed, keeping the current version")
        await asyncio.sleep(UPDATE_SECONDS)


@asynccontextmanager
async def lifespan(_: FastAPI):
    shutil.rmtree(JOBS_DIR, ignore_errors=True)
    JOBS_DIR.mkdir(parents=True)
    background = [asyncio.create_task(clean_up_forever()), asyncio.create_task(update_forever())]
    yield
    for task in [*background, *tasks]:
        task.cancel()


# --- HTTP ------------------------------------------------------------------

app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(HTTPException)
async def http_error(_: Request, exc: HTTPException):
    return JSONResponse({"status": "error", "message": exc.detail}, exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, __: RequestValidationError):
    return JSONResponse({"status": "error", "message": "The request was not valid."}, 422)


def require_token(request: Request) -> None:
    given = request.headers.get("authorization", "").encode()
    if not secrets.compare_digest(given, f"Bearer {API_TOKEN}".encode()):
        raise HTTPException(401, "This shortcut is not authorised. Its token may be out of date.")


def find_job(job_id: str) -> Job:
    if job_id not in jobs:
        raise HTTPException(404, "This download no longer exists. Please start it again.")
    return jobs[job_id]


class NewJob(BaseModel):
    url: str
    quality: str


@app.post("/jobs", status_code=202, dependencies=[Depends(require_token)])
async def create_job(body: NewJob) -> dict:
    video_id = extract_video_id(body.url)
    if not video_id:
        raise HTTPException(422, "That is not a link to a YouTube video.")
    if body.quality not in QUALITIES:
        raise HTTPException(422, "Unknown quality.")
    if sum(job.status == "working" for job in jobs.values()) >= MAX_OPEN_JOBS:
        raise HTTPException(429, "Too many downloads are waiting. Try again later.")
    job = Job(secrets.token_urlsafe(16), video_id, body.quality)
    jobs[job.id] = job
    task = asyncio.create_task(process(job))
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return job.public()


@app.get("/jobs/{job_id}", dependencies=[Depends(require_token)])
async def job_status(job_id: str, seen: str | None = None) -> dict:
    """Answers when the job finishes, when it has a step other than the one already seen,
    or after LONG_POLL_SECONDS. Without "seen", steps are ignored."""
    job = find_job(job_id)

    def has_news() -> bool:
        return seen is not None and seen != str(job.step)

    async def wait() -> None:
        while job.status == "working" and not has_news():
            await job.changed.wait()

    try:
        await asyncio.wait_for(wait(), LONG_POLL_SECONDS)
    except TimeoutError:
        pass
    news = has_news() and job.status != "error" and job.text
    return {**job.public(), "news": "yes" if news else "no"}


@app.get("/jobs/{job_id}/file", dependencies=[Depends(require_token)])
async def job_file(job_id: str) -> FileResponse:
    job = find_job(job_id)
    if job.status != "done" or not job.file:
        raise HTTPException(409, "The file is not ready.")
    return FileResponse(job.file, filename=job.filename,
                        media_type="audio/mp4" if job.quality == "audio" else "video/mp4")


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}
