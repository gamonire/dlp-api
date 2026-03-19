import glob
import logging
import os
import shlex
import subprocess
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

APP_NAME = "dlp-api"
TMP_ROOT = Path("/tmp/ytdl")
MAX_FILE_SIZE = 1_990 * 1024 * 1024
YTDLP_TIMEOUT = 60 * 20
REQUEST_TIMEOUT = (10, 1800)
ALLOWED_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "www.youtu.be",
}

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(APP_NAME)

app = FastAPI(title=APP_NAME)


class DownloadRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2_048)
    chat_id: int
    user_message_id: int
    status_message_id: int
    bot_token: str = Field(..., min_length=1, max_length=256)


class TelegramError(RuntimeError):
    pass


class DownloadError(RuntimeError):
    pass


class FileTooLargeError(RuntimeError):
    pass


class DownloadTimeoutError(RuntimeError):
    pass


class DownloadResult(BaseModel):
    ok: bool
    title: str
    size: int


@app.get("/healthz")
def healthz() -> dict[str, bool]:
    return {"ok": True}


@app.post("/download", response_model=DownloadResult)
def download(payload: DownloadRequest) -> DownloadResult:
    if not is_valid_youtube_url(payload.url):
        raise HTTPException(status_code=400, detail="Invalid YouTube URL")

    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    job_id = uuid.uuid4().hex
    output_template = TMP_ROOT / f"{job_id}.%(ext)s"
    logger.info("starting download job_id=%s url=%s chat_id=%s", job_id, payload.url, payload.chat_id)

    title = "video"
    final_path: Path | None = None

    try:
        try:
            title = fetch_title(payload.url)
        except (DownloadError, DownloadTimeoutError):
            logger.warning("title lookup failed job_id=%s", job_id)
        final_path = download_video(payload.url, output_template)
        file_size = final_path.stat().st_size
        logger.info("download complete job_id=%s path=%s size=%s", job_id, final_path, file_size)

        if file_size > MAX_FILE_SIZE:
            send_telegram_message(payload.bot_token, payload.chat_id, "❌ File is larger than 1.99GB")
            raise FileTooLargeError(f"downloaded file exceeds limit: {file_size}")

        send_document(payload.bot_token, payload.chat_id, final_path)
        delete_message(payload.bot_token, payload.chat_id, payload.user_message_id)
        delete_message(payload.bot_token, payload.chat_id, payload.status_message_id)

        return DownloadResult(ok=True, title=title, size=file_size)
    except FileTooLargeError:
        raise HTTPException(status_code=413, detail="File is larger than 1.99GB")
    except (DownloadError, DownloadTimeoutError):
        send_telegram_message(payload.bot_token, payload.chat_id, "❌ Download failed")
        raise HTTPException(status_code=502, detail="Download failed")
    except TelegramError as exc:
        logger.exception("telegram api failure job_id=%s", job_id)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        cleanup_files(job_id, final_path)


def is_valid_youtube_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False

    return parsed.scheme in {"http", "https"} and parsed.netloc.lower() in ALLOWED_HOSTS


def fetch_title(url: str) -> str:
    command = [
        "yt-dlp",
        "--print",
        "%(title)s",
        "--no-playlist",
        "--skip-download",
        url,
    ]
    completed = run_command(command, timeout=120)
    title = completed.stdout.strip().splitlines()
    return sanitize_title(title[-1] if title else "video")


def download_video(url: str, output_template: Path) -> Path:
    command = [
        "yt-dlp",
        "--no-playlist",
        "--restrict-filenames",
        "--socket-timeout",
        "30",
        "--merge-output-format",
        "mp4",
        "-f",
        "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720]",
        "-o",
        str(output_template),
        url,
    ]
    run_command(command, timeout=YTDLP_TIMEOUT)

    matches = sorted(glob.glob(str(output_template).replace(".%(ext)s", ".*")))
    mp4_matches = [Path(path) for path in matches if path.endswith(".mp4")]
    if not mp4_matches:
        raise DownloadError("yt-dlp did not produce an mp4 file")
    return mp4_matches[0]


def run_command(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    logger.info("running command: %s", shlex.join(command))
    try:
        completed = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if completed.stdout:
            logger.info("command stdout: %s", completed.stdout.strip())
        if completed.stderr:
            logger.info("command stderr: %s", completed.stderr.strip())
        return completed
    except subprocess.TimeoutExpired as exc:
        logger.exception("command timeout: %s", shlex.join(command))
        raise DownloadTimeoutError("download timed out") from exc
    except subprocess.CalledProcessError as exc:
        logger.exception("command failed: %s", shlex.join(command))
        raise DownloadError(exc.stderr.strip() or exc.stdout.strip() or "yt-dlp failed") from exc


def telegram_url(bot_token: str, method: str) -> str:
    return f"https://api.telegram.org/bot{bot_token}/{method}"


def send_telegram_message(bot_token: str, chat_id: int, text: str) -> None:
    payload = {"chat_id": chat_id, "text": text}
    response = post_telegram(telegram_url(bot_token, "sendMessage"), json=payload)
    ensure_telegram_ok(response)


def send_document(bot_token: str, chat_id: int, path: Path) -> None:
    with path.open("rb") as file_handle:
        response = post_telegram(
            telegram_url(bot_token, "sendDocument"),
            data={
                "chat_id": str(chat_id),
                "disable_content_type_detection": "true",
            },
            files={"document": (path.name, file_handle, "application/octet-stream")},
        )
    ensure_telegram_ok(response)


def delete_message(bot_token: str, chat_id: int, message_id: int) -> None:
    payload = {"chat_id": chat_id, "message_id": message_id}
    response = post_telegram(telegram_url(bot_token, "deleteMessage"), json=payload)
    ensure_telegram_ok(response)


def post_telegram(url: str, **kwargs: Any) -> requests.Response:
    try:
        return requests.post(url, timeout=REQUEST_TIMEOUT, **kwargs)
    except requests.RequestException as exc:
        raise TelegramError("Telegram API request failed") from exc


def ensure_telegram_ok(response: requests.Response) -> dict[str, Any]:
    try:
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise TelegramError("Telegram API request failed") from exc

    if not payload.get("ok"):
        raise TelegramError(payload.get("description", "Telegram API returned an error"))
    return payload


def sanitize_title(title: str) -> str:
    safe = "".join(char if char.isalnum() or char in {" ", "-", "_", "."} else "_" for char in title)
    return safe.strip()[:200] or "video"


def cleanup_files(job_id: str, final_path: Path | None) -> None:
    seen: set[Path] = set()
    for candidate in glob.glob(str(TMP_ROOT / f"{job_id}.*")):
        seen.add(Path(candidate))
    if final_path is not None:
        seen.add(final_path)

    for path in seen:
        try:
            if path.exists():
                path.unlink()
                logger.info("removed file %s", path)
        except OSError:
            logger.exception("failed to remove file %s", path)
