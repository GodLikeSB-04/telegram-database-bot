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
- ZIP extraction is enabled for supported text formats with strict entry-count, expansion-size, path, and record limits.
- The current Render Free deployment is not suitable for durable multi-GB storage or production-scale indexing.
- Existing historical group messages are not backfilled automatically; the bot only processes new document updates it receives.


## Owner-approved bot clones

The primary bot can accept clone requests from allowlisted admins in a **private chat**.
A request is not activated until an owner approves it. Clones run as separate Telegram bot
identities and share the same PostgreSQL index. Clone bots expose **search only**; ingestion
and owner/admin management stay on the primary bot. Existing chat and user allowlists still
apply to search.

### Required secret

Before using /clone, set `CLONE_TOKEN_ENCRYPTION_KEY` in the hosting service's environment.
Generate a Fernet key in a trusted local Python environment:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Paste the generated value directly into the hosting provider's secret/environment-variable
field. **Never put the key or a bot token in GitHub, source code, logs, or this chat.**
Keep a secure backup of the key. If it is lost or changed, stored clone tokens cannot be
decrypted and the clones cannot be restored. Do not rotate it without a planned re-encryption.

### Telegram commands

- Authorized admin, private chat: `/clone`, then send the new bot token as the next private message.
- Owner: `/pending_clones` to inspect requests.
- Owner: `/approve_clone ID` to activate a request.
- Owner: `/reject_clone ID` to reject a pending request.
- Owner: `/clones` to list clone records.
- Owner: `/revoke_clone ID` to revoke an active clone.
- Owner: `/clone_allow_file ID` to expose a reviewed, authorized, public/non-sensitive file to clone search.
- Owner: `/clone_block_file ID` to remove a file from clone search.

**Clone search is deny-by-default:** every existing and newly ingested file is hidden from clones unless the owner explicitly approves its file ID. Only approve files you are authorized to share and have verified contain public, non-sensitive data. This does not change the primary bot's existing search behavior.

Token messages are deleted where Telegram permits and are never intentionally logged or
echoed. Telegram deletion is best-effort, so use a private chat and avoid forwarding tokens.
A clone request stores the token encrypted at rest with Fernet. The encryption key must remain
stable across restarts. Clone webhook secrets are separately encrypted in PostgreSQL.

### Deployment notes

This feature is on the `feature/approved-bot-cloning` branch and is not live until merged and
deployed. The first deployment creates the `clone_bots` table. The Render service must have a
stable HTTPS webhook URL and the encryption key configured before admins can submit requests.
No live environment variables or current bot webhook are changed by branch development.
