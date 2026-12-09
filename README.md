# Telegram Database Bot

Telegram bot + FastAPI webhook + PostgreSQL full-text search MVP.

## Included
- Telegram commands: /start, /help, /status, /search
- Ingest CSV, TSV, JSON, JSONL and TXT documents sent to the bot
- SHA-256 duplicate detection and file metadata
- PostgreSQL full-text search index
- Webhook secret validation, health endpoint, Docker and Render Blueprint

## Critical limitations
This is an initial MVP, NOT a production-ready 100 GB database pipeline.
- Standard Telegram Bot API file downloads are limited to 20 MB; this app caps downloads at 19 MB. Larger files need a separately hosted local Telegram Bot API server or independent resumable upload/storage workflow.
- Render free services have ephemeral storage. This Blueprint uses /tmp and is for a smoke test only. Do not use it as permanent source-file storage.
- Free PostgreSQL is not suitable for a 100 GB dataset. Production needs paid persistent object storage (S3-compatible), appropriately sized PostgreSQL, backups, worker/queue, resumable uploads and load tests.
- ZIP extraction is intentionally disabled to avoid unsafe archive extraction and uncontrolled disk use.
- Ingest only data you are authorized to process. Keep the Telegram group private. Never commit bot tokens.

## Deploy
1. Create a Render Blueprint from this repository and review the plan.
2. Set TELEGRAM_BOT_TOKEN from BotFather as a secret environment variable.
3. After deployment, set WEBHOOK_URL to the deployed service URL and redeploy.
4. Add the bot to the intended Telegram group. Test /start, /status, then send a small CSV.

## 100 GB production milestone
Choose S3-compatible object storage, provision persistent storage and PostgreSQL sized for the dataset, build resumable chunk uploads and a background indexing worker, add format-specific parsers, access control/retention policy, backups, and load tests. This MVP does not claim 100 GB ingestion.
