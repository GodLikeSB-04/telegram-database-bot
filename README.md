# Telegram Database Bot

Telegram group document ingestion and search bot.

## Current behavior
- `/files [page]` browses the saved-file catalogue with file size, ingestion status, and indexed row count.
- `/file ID` shows metadata and indexed row count for one saved file; it does not expose raw record contents.
- Detects new documents posted in the explicitly allowlisted Telegram group.
- Restricts search/status commands to explicitly allowlisted user IDs.
- Supports CSV, TSV, JSON, JSONL, and TXT.
- Computes SHA-256 in bounded chunks (does not read multi-GB files into RAM).
- Streams CSV, TSV, JSONL, TXT, and top-level JSON arrays during indexing.
- Stores file metadata and searchable record rows in PostgreSQL.

## Large-file support: configuration is required
The code now supports configurable Telegram Bot API endpoints and a configurable download cap. It does **not** mean multi-GB downloads work on the current Render Free deployment.

Telegram's hosted Bot API allows bot downloads up to 20 MB. To download larger files, Telegram documents the self-hosted Local Bot API Server mode. In that mode, file downloads have no documented size cap, but the local server and bot process must be deployed so the bot can access the downloaded file path.

Set these environment variables only after the Local Bot API Server is deployed and reachable:
- `TELEGRAM_API_BASE_URL`: Local Bot API endpoint ending in `/bot`.
- `TELEGRAM_FILE_BASE_URL`: Local Bot API file endpoint ending in `/file/bot`.
- `MAX_TELEGRAM_DOWNLOAD_MB`: Set to a deliberate limit (for example, 4096) after verifying available disk space.

If these custom endpoint variables are absent, the bot uses Telegram's hosted Bot API and the default 19 MB application cap.

## Storage and hosting warning
The current Render service is on the Free plan and uses ephemeral filesystem storage. Files written to `DATA_DIR` can disappear on restart, redeploy, or spin-down. Render Free web services do not support persistent disks. Do not treat the current deployment as durable storage for large files.

For real multi-GB ingestion, deploy the Local Bot API Server with a compatible shared file path, use persistent or object storage with enough free space, and size PostgreSQL for the extracted/indexed records. A single 2–3 GB source file can create a much larger database index. A durable background queue/worker and backup policy are also required before production use.

## Data safety
The catalogue is metadata-only. Alignment features must be limited to file/schema normalization, dataset-level summaries, and duplicate-file detection; do not build identity graphs or match private individuals using phone numbers, addresses, credentials, or other personal identifiers.

Only ingest files that you are authorized to process and that contain public or otherwise non-sensitive data. Do not use this bot to build searchable dossiers of private individuals, leaked personal records, credentials, or other sensitive information. Keep the source group access-controlled and restrict bot commands.

## Deploy
1. Connect this repository to Render.
2. Set `TELEGRAM_BOT_TOKEN`, `ALLOWED_CHAT_IDS`, `ALLOWED_USER_IDS`, and `DATABASE_URL` as environment variables.
3. Keep `MAX_TELEGRAM_DOWNLOAD_MB=19` until the Local Bot API Server and durable storage are actually configured.
4. Add the bot to the approved group and make sure it can receive document messages.
5. Test with a small, non-sensitive CSV before using any larger file.

## Known limitations
- ZIP extraction is disabled.
- The current Render Free deployment is not suitable for durable multi-GB storage or production-scale indexing.
- Existing historical group messages are not backfilled automatically; the bot only processes new document updates it receives.
