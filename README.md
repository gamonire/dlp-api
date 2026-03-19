# dlp-api

Minimal production-oriented FastAPI backend for a Telegram bot that downloads a YouTube video with `yt-dlp`, merges streams with `ffmpeg`, uploads the result to Telegram as a document, and removes the temporary file afterward.

## Features

- Python 3.11 + FastAPI service.
- Docker-ready single-container deployment.
- Uses `yt-dlp` with `ffmpeg` to prefer adaptive streams and merge to MP4.
- Limits output to MP4 up to 720p.
- Uploads strictly through Telegram `sendDocument`.
- Rejects files larger than 1.99 GB.
- No database, auth, or background workers.

## API

### `POST /download`

Request body:

```json
{
  "url": "https://youtube.com/...",
  "chat_id": 123456,
  "user_message_id": 10,
  "status_message_id": 11,
  "bot_token": "123:ABC"
}
```

Successful response:

```json
{
  "ok": true,
  "title": "Example title",
  "size": 12345678
}
```

## Run locally

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8777
```

## Docker

```bash
docker build -t dlp-api .
docker run --rm -p 8777:8777 dlp-api
```

## Example curl request

```bash
curl -X POST http://localhost:8777/download \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "chat_id": 123456,
    "user_message_id": 10,
    "status_message_id": 11,
    "bot_token": "123:ABC"
  }'
```
