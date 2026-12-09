import os, json, logging, hashlib, tempfile, csv, asyncio, zipfile, html
from pathlib import Path
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters
import asyncpg
import ijson

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("dbot")
# Avoid HTTP client debug logs that can include Telegram API request URLs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
WEBHOOK_SECRET_RAW = os.environ.get("WEBHOOK_SECRET", "")
WEBHOOK_SECRET = hashlib.sha256(WEBHOOK_SECRET_RAW.encode("utf-8")).hexdigest() if WEBHOOK_SECRET_RAW else ""
DATABASE_URL = os.environ["DATABASE_URL"]
DATA_DIR = Path(os.getenv("DATA_DIR", "/var/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
MAX_DOWNLOAD_MB = int(os.getenv("MAX_TELEGRAM_DOWNLOAD_MB", "19"))
MAX_DOWNLOAD = MAX_DOWNLOAD_MB * 1024 * 1024
# For files above Telegram's hosted Bot API download limit, point both URLs
# at a self-hosted Local Bot API Server.
TELEGRAM_API_BASE_URL = os.getenv("TELEGRAM_API_BASE_URL", "https://api.telegram.org/bot")
TELEGRAM_FILE_BASE_URL = os.getenv("TELEGRAM_FILE_BASE_URL", "https://api.telegram.org/file/bot")
ALLOWED_CHAT_IDS = {int(x.strip()) for x in os.getenv("ALLOWED_CHAT_IDS", "").split(",") if x.strip()}
ALLOWED_USER_IDS = {int(x.strip()) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip()}
OWNER_USER_IDS = {7573779703, 7867275916}
app = FastAPI(title="Telegram Database Assistant", version="0.2.0")
tg = Application.builder().token(TOKEN).base_url(TELEGRAM_API_BASE_URL).base_file_url(TELEGRAM_FILE_BASE_URL).build()
pool = None

async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=int(os.getenv("DB_POOL_MAX", "5")))
    async with pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS ingested_files(
          id BIGSERIAL PRIMARY KEY, file_name TEXT NOT NULL, sha256 TEXT NOT NULL UNIQUE,
          stored_path TEXT NOT NULL, bytes BIGINT NOT NULL, source_chat BIGINT,
          source_user BIGINT, created_at TIMESTAMPTZ DEFAULT now(), status TEXT DEFAULT 'stored');
        CREATE TABLE IF NOT EXISTS records(
          id BIGSERIAL PRIMARY KEY, file_id BIGINT REFERENCES ingested_files(id) ON DELETE CASCADE,
          row_no BIGINT, content TEXT NOT NULL, search_text TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple',content)) STORED);
        CREATE INDEX IF NOT EXISTS records_search_idx ON records USING GIN(search_text);
        CREATE INDEX IF NOT EXISTS records_file_idx ON records(file_id);
        CREATE TABLE IF NOT EXISTS search_audit(
          id BIGSERIAL PRIMARY KEY, chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT now(), result_count INTEGER);
        CREATE INDEX IF NOT EXISTS search_audit_user_time_idx ON search_audit(user_id, created_at DESC);
        """)

def allowed_chat(update: Update):
    return bool(ALLOWED_CHAT_IDS) and update.effective_chat and update.effective_chat.id in ALLOWED_CHAT_IDS

def allowed(update: Update):
    if not update.effective_user or update.effective_user.id not in ALLOWED_USER_IDS:
        return False
    if update.effective_chat and update.effective_chat.type == "private":
        return True
    return allowed_chat(update)

def is_owner_private(update: Update):
    return bool(update.effective_chat and update.effective_chat.type == "private"
                and update.effective_user and update.effective_user.id in OWNER_USER_IDS)

async def auth_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ALLOWED_USER_IDS
    if not is_owner_private(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Use: /auth_search TELEGRAM_USER_ID")
        return
    user_id = int(context.args[0])
    if user_id in OWNER_USER_IDS:
        await update.effective_message.reply_text("Owner already has search access.")
        return
    async with pool.acquire() as c:
        await c.execute(
            "INSERT INTO search_authorizations(user_id,granted_by) VALUES($1,$2) "
            "ON CONFLICT(user_id) DO UPDATE SET granted_by=EXCLUDED.granted_by, granted_at=now()",
            user_id, update.effective_user.id
        )
    ALLOWED_USER_IDS.add(user_id)
    await update.effective_message.reply_text(
        f"Search access granted to user {user_id}. In groups, the group must also be allowlisted."
    )

async def unauth_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ALLOWED_USER_IDS
    if not is_owner_private(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Use: /unauth_search TELEGRAM_USER_ID")
        return
    user_id = int(context.args[0])
    if user_id in OWNER_USER_IDS:
        await update.effective_message.reply_text("Owner access cannot be revoked with this command.")
        return
    async with pool.acquire() as c:
        await c.execute("DELETE FROM search_authorizations WHERE user_id=$1", user_id)
    ALLOWED_USER_IDS.discard(user_id)
    await update.effective_message.reply_text(f"Search access revoked for user {user_id}.")

async def chat_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(f"Chat ID: {update.effective_chat.id}. Add this ID to ALLOWED_CHAT_IDS in Render to authorize this chat.")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.effective_message.reply_text("This chat is not authorized. Ask the bot owner to allowlist this chat. Use /id to display its chat ID."); return
    await update.effective_message.reply_text("Database bot online. Group documents are detected automatically when the bot can see group messages. Use /search your query to search indexed records.")

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.effective_message.reply_text("This chat is not authorized."); return
    await update.effective_message.reply_text(
        "/start — status\n/search words — search indexed records\n/status — ingestion totals\n"
        "/files [page] — browse saved file catalogue\n/file ID — view saved file details and indexed row count\n"
        "Group files are detected automatically when the bot can see group messages. "
        "Authorized admins can request a secondary bot with /clone (owner approval required). "
        "Owner commands: /pending_clones, /approve_clone ID, /reject_clone ID, /clones, /revoke_clone ID, /clone_allow_file ID, /clone_block_file ID. "
        f"Configured download cap: {MAX_DOWNLOAD_MB} MB. Files above Telegram's hosted Bot API limit need a Local Bot API Server. "
        "Supported: CSV, TSV, JSON, JSONL, TXT, ZIP (safe text-file extraction). ZIP limits: 50 entries, 100 MB total extracted, 25 MB per file; nested archives are skipped."
    )

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.effective_message.reply_text("This chat is not authorized."); return
    async with pool.acquire() as c:
        row = await c.fetchrow("SELECT count(*) files,coalesce(sum(bytes),0) bytes FROM ingested_files")
        count = await c.fetchval("SELECT count(*) FROM records")
    size_mb = row["bytes"] / (1024 * 1024)
    message = (
        "<b>📊 DATABASE OVERVIEW</b>\n"
        "<blockquote>"
        f"📁 <b>Stored files</b>   <code>{row['files']:,}</code>\n"
        f"💾 <b>Storage used</b>   <code>{size_mb:,.2f} MB</code>\n"
        f"🧾 <b>Indexed rows</b>   <code>{count:,}</code>"
        "</blockquote>"
        "<i>Database status: operational</i>"
    )
    await update.effective_message.reply_text(message, parse_mode="HTML")

async def files_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.effective_message.reply_text("This chat is not authorized."); return
    page = 1
    if context.args:
        try:
            page = max(1, min(int(context.args[0]), 100000))
        except ValueError:
            await update.effective_message.reply_text("Use: /files or /files 2"); return
    page_size = 8
    offset = (page - 1) * page_size
    async with pool.acquire() as c:
        total = await c.fetchval("SELECT count(*) FROM ingested_files")
        rows = await c.fetch("""
            SELECT f.id, f.file_name, f.bytes, f.created_at, f.status,
                   (SELECT count(*) FROM records r WHERE r.file_id=f.id) AS row_count
            FROM ingested_files f
            ORDER BY f.created_at DESC, f.id DESC
            LIMIT $1 OFFSET $2
        """, page_size, offset)
    if not rows:
        await update.effective_message.reply_text("No saved files on this page. Use /files to see the catalogue.")
        return
    lines = [
        f"<b>🗂 SAVED FILES</b>  <i>Page {page}</i>",
        f"<i>{total:,} file(s) in catalogue</i>",
        ""
    ]
    for row in rows:
        size_mb = row["bytes"] / (1024 * 1024)
        safe_name = html.escape(str(row["file_name"]))
        safe_status = html.escape(str(row["status"]))
        lines.append(
            "<blockquote>"
            f"<b>#{row['id']} · {safe_status}</b>\n"
            f"📄 {safe_name}\n"
            f"💾 <code>{size_mb:.2f} MB</code>  ·  "
            f"🧾 <code>{row['row_count']:,} rows</code>\n"
            f"↳ <code>/file {row['id']}</code>"
            "</blockquote>"
        )
    if offset + len(rows) < total:
        lines.append(f"➡️ Next page: <code>/files {page + 1}</code>")
    await update.effective_message.reply_text("\n".join(lines)[:3900], parse_mode="HTML")

async def file_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.effective_message.reply_text("This chat is not authorized."); return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Use: /file FILE_ID (get IDs from /files)")
        return
    file_id = int(context.args[0])
    async with pool.acquire() as c:
        row = await c.fetchrow("""
            SELECT f.id, f.file_name, f.sha256, f.bytes, f.created_at, f.status,
                   count(r.id) AS row_count
            FROM ingested_files f
            LEFT JOIN records r ON r.file_id=f.id
            WHERE f.id=$1
            GROUP BY f.id
        """, file_id)
    if not row:
        await update.effective_message.reply_text("No saved file found with that ID.")
        return
    safe_name = html.escape(str(row["file_name"]))
    safe_status = html.escape(str(row["status"]))
    size_mb = row["bytes"] / (1024 * 1024)
    await update.effective_message.reply_text(
        "<b>📄 FILE DETAILS</b>\n"
        "<blockquote>"
        f"<b>File #{row['id']}</b>\n"
        f"🗃 <b>Name:</b> {safe_name}\n"
        f"💾 <b>Size:</b> <code>{size_mb:.2f} MB</code>\n"
        f"🧾 <b>Indexed rows:</b> <code>{row['row_count']:,}</code>\n"
        f"⚙️ <b>Status:</b> {safe_status}\n"
        f"🕒 <b>Saved:</b> <code>{row['created_at'].strftime('%Y-%m-%d %H:%M UTC')}</code>\n"
        f"🔐 <b>SHA-256:</b> <code>{row['sha256'][:20]}…</code>"
        "</blockquote>",
        parse_mode="HTML"
    )

async def delete_message_later(bot, chat_id: int, message_id: int):
    await asyncio.sleep(120)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as exc:
        log.info("Timed search-message cleanup could not delete message %s: %s", message_id, type(exc).__name__)

def schedule_search_cleanup(context: ContextTypes.DEFAULT_TYPE, message):
    if message:
        context.application.create_task(
            delete_message_later(context.bot, message.chat_id, message.message_id)
        )

async def search_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    message = await update.effective_message.reply_text(text)
    schedule_search_cleanup(context, message)
    return message

async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.effective_message.reply_text("This chat is not authorized."); return

    # Expire the user's /search command and all bot replies after 120 seconds.
    schedule_search_cleanup(context, update.effective_message)
    q = " ".join(context.args).strip()
    if len(q) < 2:
        await search_reply(update, context, "Use: /search your search words"); return

    user_id = update.effective_user.id
    chat = update.effective_chat.id
    async with pool.acquire() as c:
        async with c.transaction():
            await c.execute("SELECT pg_advisory_xact_lock($1)", int(user_id))
            await c.execute("DELETE FROM search_audit WHERE created_at < now() - interval '30 days'")
            if user_id not in OWNER_USER_IDS:
                recent = await c.fetchval(
                    "SELECT count(*) FROM search_audit WHERE user_id=$1 AND created_at >= now() - interval '10 minutes'",
                    user_id
                )
                if recent >= 5:
                    await search_reply(update, context, "Search limit reached: maximum 5 searches per 10 minutes. Please try again later.")
                    return
            audit_id = await c.fetchval(
                "INSERT INTO search_audit(chat_id,user_id) VALUES($1,$2) RETURNING id",
                chat, user_id
            )

        rows = await c.fetch("""SELECT f.file_name,r.row_no
          FROM records r JOIN ingested_files f ON f.id=r.file_id
          WHERE r.search_text @@ plainto_tsquery('simple',$1)
          ORDER BY ts_rank(r.search_text,plainto_tsquery('simple',$1)) DESC LIMIT 8""", q)
        match_count = await c.fetchval("""SELECT count(*)
          FROM records r
          WHERE r.search_text @@ plainto_tsquery('simple',$1)""", q)
        await c.execute("UPDATE search_audit SET result_count=$1 WHERE id=$2", match_count, audit_id)

    if not match_count:
        await search_reply(update, context, "<b>🔎 SEARCH</b>\\n<blockquote>No matches found.</blockquote>Try different keywords.")
        return

    lines = [
        "<b>🔎 SEARCH RESULTS</b>",
        f"<blockquote>✅ <b>{match_count:,} matching records</b></blockquote>",
        "<b>Top matches</b>"
    ]
    for index, row in enumerate(rows, 1):
        safe_file = html.escape(str(row["file_name"]))
        lines.append(
            f"\\n<b>{index}.</b> 📄 {safe_file}\\n"
            f"   🧾 Row <code>{row['row_no']}</code>"
        )
    if match_count > len(rows):
        lines.append(f"\\n<i>Showing top {len(rows)} matches.</i>")
    lines.append("\\n<i>Record contents are hidden in search previews.</i>")
    await search_reply(update, context, "\\n".join(lines)[:3900])

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def rows_from_file(path: Path):
    suffix = path.suffix.lower()
    if suffix in (".csv", ".tsv"):
        csv.field_size_limit(50 * 1024 * 1024)
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
            for row in csv.DictReader(f, delimiter="\t" if suffix == ".tsv" else ","):
                yield json.dumps(row, ensure_ascii=False)
    elif suffix == ".jsonl":
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip():
                    yield line.strip()
    elif suffix == ".json":
        # Stream top-level JSON arrays one item at a time; do not load multi-GB JSON into RAM.
        with path.open("rb") as f:
            found = False
            for item in ijson.items(f, "item"):
                found = True
                yield json.dumps(item, ensure_ascii=False)
            if not found:
                f.seek(0)
                for item in ijson.items(f, ""):
                    yield json.dumps(item, ensure_ascii=False)
    elif suffix == ".txt":
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip():
                    yield line.rstrip()
    else:
        raise ValueError("Unsupported file type")

async def index_path(path: Path, original_name: str, update: Update, max_records: int | None = None):
    # Hash in bounded chunks; never read a multi-GB file into memory.
    digest = sha256_file(path)
    target = DATA_DIR / (digest + Path(original_name).suffix.lower())
    if not target.exists():
        path.replace(target)
    else:
        path.unlink(missing_ok=True)
    async with pool.acquire() as c:
        if await c.fetchval("SELECT id FROM ingested_files WHERE sha256=$1", digest):
            await update.effective_message.reply_text("This exact file was already ingested (duplicate detected)."); return
        fid = await c.fetchval("""INSERT INTO ingested_files(file_name,sha256,stored_path,bytes,source_chat,source_user)
          VALUES($1,$2,$3,$4,$5,$6) RETURNING id""", original_name, digest, str(target), target.stat().st_size,
          update.effective_chat.id, update.effective_user.id if update.effective_user else None)
        batch = []
        for i, record in enumerate(rows_from_file(target), 1):
            if max_records is not None and i > max_records:
                break
            batch.append((fid, i, record[:50000]))
            if len(batch) >= 500:
                await c.executemany("INSERT INTO records(file_id,row_no,content) VALUES($1,$2,$3)", batch)
                batch = []
        if batch:
            await c.executemany("INSERT INTO records(file_id,row_no,content) VALUES($1,$2,$3)", batch)
    await update.effective_message.reply_text(f"Saved and indexed: {original_name}\nSize: {target.stat().st_size:,} bytes\nSHA-256: {digest[:16]}…\nFile ID: {fid}")

async def index_zip(path: Path, archive_name: str, update: Update):
    """Extract only supported text datasets with strict archive-bomb/path safeguards."""
    allowed_suffixes = {".csv", ".tsv", ".json", ".jsonl", ".txt"}
    max_entries = 50
    max_total_unpacked = 100 * 1024 * 1024
    max_member_unpacked = 25 * 1024 * 1024
    max_records_per_member = 100_000

    try:
        with zipfile.ZipFile(path) as archive:
            members = [m for m in archive.infolist() if not m.is_dir()]
            if len(members) > max_entries:
                raise ValueError(f"ZIP contains more than {max_entries} files")
            accepted = []
            declared_total = 0
            for member in members:
                raw_name = member.filename.replace("\\", "/")
                parts = raw_name.split("/")
                mode = (member.external_attr >> 16) & 0o170000
                if raw_name.startswith("/") or any(p == ".." for p in parts) or member.flag_bits & 0x1 or mode == 0o120000:
                    continue
                suffix = Path(raw_name).suffix.lower()
                if suffix not in allowed_suffixes:
                    continue
                if member.file_size > max_member_unpacked:
                    continue
                if member.file_size and member.compress_size == 0:
                    continue
                if member.compress_size and member.file_size / member.compress_size > 100:
                    continue
                declared_total += member.file_size
                if declared_total > max_total_unpacked:
                    raise ValueError("ZIP expands beyond the 100 MB safety limit")
                accepted.append(member)

            if not accepted:
                await update.effective_message.reply_text("ZIP received, but it contains no supported CSV/TSV/JSON/JSONL/TXT files.")
                return
            await update.effective_message.reply_text(f"ZIP contains {len(accepted)} supported text file(s). Extracting safely…")
            completed = 0
            actual_total = 0
            for member in accepted:
                safe_name = Path(member.filename.replace("\\", "/")).name
                if not safe_name:
                    continue
                temp_path = None
                try:
                    with tempfile.NamedTemporaryFile(dir=DATA_DIR, delete=False) as tmp:
                        temp_path = Path(tmp.name)
                        actual_member = 0
                        with archive.open(member, "r") as source:
                            while True:
                                chunk = source.read(1024 * 1024)
                                if not chunk:
                                    break
                                actual_member += len(chunk)
                                actual_total += len(chunk)
                                if actual_member > max_member_unpacked or actual_total > max_total_unpacked:
                                    raise ValueError("ZIP exceeded its extraction safety limit")
                                tmp.write(chunk)
                    await index_path(temp_path, safe_name, update, max_records=max_records_per_member)
                    completed += 1
                except Exception as exc:
                    if temp_path:
                        temp_path.unlink(missing_ok=True)
                    log.warning("Skipping ZIP member %s: %s", safe_name, type(exc).__name__)
                    await update.effective_message.reply_text(f"Skipped {safe_name}: {type(exc).__name__}")
            await update.effective_message.reply_text(f"ZIP processing finished. Successfully indexed {completed} file(s).")
    except zipfile.BadZipFile:
        await update.effective_message.reply_text("This ZIP file is invalid or damaged.")
    except Exception as exc:
        log.warning("ZIP processing rejected: %s", type(exc).__name__)
        await update.effective_message.reply_text(f"ZIP processing stopped: {type(exc).__name__}.")

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed_chat(update):
        return
    doc = update.effective_message.document
    if not doc:
        return
    if doc.file_size and doc.file_size > MAX_DOWNLOAD:
        await update.effective_message.reply_text(
            f"File is larger than this bot's configured {MAX_DOWNLOAD_MB} MB cap. "
            "For multi-GB files, configure a self-hosted Local Telegram Bot API Server and persistent storage first."
        )
        return
    name = Path(doc.file_name or "upload.bin").name
    suffix = Path(name).suffix.lower()
    if suffix not in {".csv", ".tsv", ".json", ".jsonl", ".txt", ".zip"}:
        await update.effective_message.reply_text("Supported formats: CSV, TSV, JSON, JSONL, TXT, ZIP (supported text files only)."); return
    await update.effective_message.reply_text(f"Received {name}. Downloading and indexing…")
    f = await doc.get_file()
    with tempfile.NamedTemporaryFile(dir=DATA_DIR, delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        # python-telegram-bot streams the HTTP response to disk; it is not held in RAM.
        await f.download_to_drive(custom_path=str(temp), write_timeout=3600, read_timeout=3600, connect_timeout=30)
        if suffix == ".zip":
            await index_zip(temp, name, update)
        else:
            await index_path(temp, name, update)
    except Exception as e:
        temp.unlink(missing_ok=True)
        log.exception("ingestion failed")
        await update.effective_message.reply_text(f"Ingestion failed: {type(e).__name__}. Check service logs.")
    finally:
        temp.unlink(missing_ok=True)

tg.add_handler(CommandHandler("id", chat_id))
tg.add_handler(CommandHandler("auth_search", auth_search))
tg.add_handler(CommandHandler("unauth_search", unauth_search))
tg.add_handler(CommandHandler("start", start))
tg.add_handler(CommandHandler("help", help_cmd))
tg.add_handler(CommandHandler("status", status))
tg.add_handler(CommandHandler("files", files_cmd))
tg.add_handler(CommandHandler("file", file_cmd))
tg.add_handler(CommandHandler("search", search_cmd))
tg.add_handler(MessageHandler(filters.Document.ALL, handle_document))

@app.on_event("startup")
async def startup():
    await init_db()
    async with pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS search_authorizations(
          user_id BIGINT PRIMARY KEY, granted_by BIGINT NOT NULL,
          granted_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE TABLE IF NOT EXISTS clone_bots(
          id BIGSERIAL PRIMARY KEY, username TEXT NOT NULL,
          token_ciphertext TEXT NOT NULL, secret_ciphertext TEXT,
          status TEXT NOT NULL CHECK(status IN ('pending','active','rejected','revoked')),
          requested_by BIGINT NOT NULL, approved_by BIGINT,
          created_at TIMESTAMPTZ NOT NULL DEFAULT now(), approved_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS clone_bots_status_idx ON clone_bots(status);
        CREATE UNIQUE INDEX IF NOT EXISTS clone_bots_unique_live_username_idx
          ON clone_bots(lower(username)) WHERE status IN ('pending','active');
        ALTER TABLE ingested_files ADD COLUMN IF NOT EXISTS clone_public BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE ingested_files ADD COLUMN IF NOT EXISTS clone_reviewed BOOLEAN NOT NULL DEFAULT FALSE;
        """)
    async with pool.acquire() as c:
        authorized_rows = await c.fetch("SELECT user_id FROM search_authorizations")
    ALLOWED_USER_IDS.update(int(row["user_id"]) for row in authorized_rows)
    from clone_manager import register_clone_handlers, restore_active_clones
    webhook_base = os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
    register_clone_handlers(tg, pool, ALLOWED_USER_IDS | OWNER_USER_IDS, OWNER_USER_IDS, webhook_base)
    await tg.initialize()
    await tg.start()
    webhook_base = os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL")
    if webhook_base:
        await tg.bot.set_webhook(webhook_base.rstrip("/") + "/telegram/webhook", secret_token=WEBHOOK_SECRET or None, allowed_updates=["message", "channel_post"])
        from clone_manager import restore_active_clones
        await restore_active_clones(pool, webhook_base, ALLOWED_USER_IDS | OWNER_USER_IDS, OWNER_USER_IDS)

@app.on_event("shutdown")
async def shutdown():
    from clone_manager import stop_clones
    await stop_clones()
    if tg.running:
        await tg.stop()
    await tg.shutdown()
    if pool:
        await pool.close()

@app.get("/")
async def health():
    return {"ok": True, "service": "telegram-database-bot", "version": "0.2.0"}

@app.post("/telegram/webhook")
async def webhook(request: Request):
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        raise HTTPException(403, "invalid webhook secret")
    await tg.process_update(Update.de_json(await request.json(), tg.bot))
    return JSONResponse({"ok": True})

@app.post("/telegram/clones/{clone_id}/webhook")
async def clone_webhook(clone_id: int, request: Request):
    from clone_manager import process_clone_update, _RUNTIME
    instance = _RUNTIME.get(clone_id)
    if instance is None:
        raise HTTPException(404, "clone is not active")
    async with pool.acquire() as c:
        row = await c.fetchrow("SELECT secret_ciphertext FROM clone_bots WHERE id=$1 AND status='active'", clone_id)
    if not row or not row["secret_ciphertext"]:
        raise HTTPException(404, "clone is not active")
    from clone_manager import _decrypt
    expected = _decrypt(row["secret_ciphertext"])
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != expected:
        raise HTTPException(403, "invalid webhook secret")
    if not await process_clone_update(clone_id, await request.json()):
        raise HTTPException(404, "clone is not active")
    return JSONResponse({"ok": True})
