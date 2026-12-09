import os, json, logging, hashlib, tempfile, csv
from pathlib import Path
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters
import asyncpg

logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"))
log=logging.getLogger("dbot")
TOKEN=os.environ["TELEGRAM_BOT_TOKEN"]
WEBHOOK_SECRET_RAW=os.environ.get("WEBHOOK_SECRET","")
# Telegram accepts only A-Z, a-z, 0-9, underscore and hyphen in webhook secrets.
# Hashing the Render-generated value guarantees a valid, fixed-length secret.
WEBHOOK_SECRET=hashlib.sha256(WEBHOOK_SECRET_RAW.encode("utf-8")).hexdigest() if WEBHOOK_SECRET_RAW else ""
DATABASE_URL=os.environ["DATABASE_URL"]
DATA_DIR=Path(os.getenv("DATA_DIR","/var/data"))
DATA_DIR.mkdir(parents=True,exist_ok=True)
MAX_DOWNLOAD=int(os.getenv("MAX_TELEGRAM_DOWNLOAD_MB","19"))*1024*1024
ALLOWED_CHAT_IDS={int(x.strip()) for x in os.getenv("ALLOWED_CHAT_IDS","").split(",") if x.strip()}
ALLOWED_USER_IDS={int(x.strip()) for x in os.getenv("ALLOWED_USER_IDS","").split(",") if x.strip()}
app=FastAPI(title="Telegram Database Assistant",version="0.1.0")
tg=Application.builder().token(TOKEN).build()
pool=None

async def init_db():
    global pool
    pool=await asyncpg.create_pool(DATABASE_URL)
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
        """)

def allowed_chat(update:Update):
    return bool(ALLOWED_CHAT_IDS) and update.effective_chat and update.effective_chat.id in ALLOWED_CHAT_IDS

def allowed(update:Update):
    # Commands/search remain restricted to explicitly approved user accounts.
    return (allowed_chat(update) and bool(ALLOWED_USER_IDS)
            and update.effective_user and update.effective_user.id in ALLOWED_USER_IDS)

async def chat_id(update:Update, context:ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Chat ID: {update.effective_chat.id}. Add this ID to ALLOWED_CHAT_IDS in Render to authorize this chat.")

async def start(update:Update, context:ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.message.reply_text("This chat is not authorized. Ask the bot owner to allowlist this chat. Use /id to display its chat ID."); return
    await update.message.reply_text("Database bot online. Send a supported file (CSV, TSV, JSON, JSONL, TXT). Use /search your query to search indexed records.")

async def help_cmd(update:Update, context:ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.message.reply_text("This chat is not authorized."); return
    await update.message.reply_text("/start — status\n/search words — search indexed records\n/status — ingestion totals\nGroup files are detected automatically when the bot can see group messages. Supported: CSV, TSV, JSON, JSONL, TXT. Current download cap: 19 MB.")

async def status(update:Update, context:ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.message.reply_text("This chat is not authorized."); return
    async with pool.acquire() as c:
        row=await c.fetchrow("SELECT count(*) files,coalesce(sum(bytes),0) bytes FROM ingested_files")
        count=await c.fetchval("SELECT count(*) FROM records")
    await update.message.reply_text(f"Stored files: {row['files']}\nStored bytes: {row['bytes']:,}\nIndexed records: {count:,}")

async def search_cmd(update:Update, context:ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await update.message.reply_text("This chat is not authorized."); return
    q=" ".join(context.args).strip()
    if len(q)<2:
        await update.message.reply_text("Use: /search your search words"); return
    async with pool.acquire() as c:
        rows=await c.fetch("""SELECT f.file_name,r.row_no,left(r.content,900) snippet
          FROM records r JOIN ingested_files f ON f.id=r.file_id
          WHERE r.search_text @@ plainto_tsquery('simple',$1)
          ORDER BY ts_rank(r.search_text,plainto_tsquery('simple',$1)) DESC LIMIT 8""",q)
    if not rows:
        await update.message.reply_text("No matches found. Try different keywords."); return
    await update.message.reply_text("\n\n".join(f"File: {r['file_name']} · row {r['row_no']}\n{r['snippet']}" for r in rows)[:3900])

def rows_from_file(path:Path):
    suffix=path.suffix.lower()
    if suffix in (".csv",".tsv"):
        with path.open("r",encoding="utf-8-sig",errors="replace",newline="") as f:
            for row in csv.DictReader(f,delimiter="\t" if suffix==".tsv" else ","):
                yield json.dumps(row,ensure_ascii=False)
    elif suffix==".jsonl":
        with path.open("r",encoding="utf-8",errors="replace") as f:
            for line in f:
                if line.strip(): yield line.strip()
    elif suffix==".json":
        obj=json.loads(path.read_text(encoding="utf-8",errors="replace"))
        if isinstance(obj,list):
            for item in obj: yield json.dumps(item,ensure_ascii=False)
        else: yield json.dumps(obj,ensure_ascii=False)
    elif suffix==".txt":
        with path.open("r",encoding="utf-8",errors="replace") as f:
            for line in f:
                if line.strip(): yield line.rstrip()
    else: raise ValueError("Unsupported file type")

async def index_path(path:Path, original_name:str, update:Update):
    digest=hashlib.sha256(path.read_bytes()).hexdigest()
    target=DATA_DIR/(digest+Path(original_name).suffix.lower())
    if not target.exists(): path.replace(target)
    async with pool.acquire() as c:
        if await c.fetchval("SELECT id FROM ingested_files WHERE sha256=$1",digest):
            await update.message.reply_text("This exact file was already ingested (duplicate detected)."); return
        fid=await c.fetchval("""INSERT INTO ingested_files(file_name,sha256,stored_path,bytes,source_chat,source_user)
          VALUES($1,$2,$3,$4,$5,$6) RETURNING id""",original_name,digest,str(target),target.stat().st_size,
          update.effective_chat.id,update.effective_user.id if update.effective_user else None)
        batch=[]
        for i,record in enumerate(rows_from_file(target),1):
            batch.append((fid,i,record[:50000]))
            if len(batch)>=500:
                await c.executemany("INSERT INTO records(file_id,row_no,content) VALUES($1,$2,$3)",batch); batch=[]
        if batch: await c.executemany("INSERT INTO records(file_id,row_no,content) VALUES($1,$2,$3)",batch)
    await update.message.reply_text(f"Saved and indexed: {original_name}\nSHA-256: {digest[:16]}…\nFile ID: {fid}")

async def handle_document(update:Update, context:ContextTypes.DEFAULT_TYPE):
    # Automatically ingest documents posted by any member in the allowlisted group.
    # Search/admin commands remain restricted by allowed().
    if not allowed_chat(update):
        return
    doc=update.message.document
    if not doc: return
    if doc.file_size and doc.file_size>MAX_DOWNLOAD:
        await update.message.reply_text("File exceeds this bot's configured 19 MB download limit. Larger files require a separately configured local Telegram Bot API server or resumable external upload.")
        return
    name=Path(doc.file_name or "upload.bin").name
    suffix=Path(name).suffix.lower()
    if suffix not in {".csv",".tsv",".json",".jsonl",".txt"}:
        await update.message.reply_text("Supported formats: CSV, TSV, JSON, JSONL, TXT. ZIP extraction is disabled in this MVP."); return
    f=await doc.get_file()
    with tempfile.NamedTemporaryFile(dir=DATA_DIR,delete=False) as tmp: temp=Path(tmp.name)
    try:
        await f.download_to_drive(custom_path=str(temp))
        await index_path(temp,name,update)
    except Exception as e:
        temp.unlink(missing_ok=True); log.exception("ingestion failed")
        await update.message.reply_text(f"Ingestion failed: {type(e).__name__}. Check service logs.")
    finally: temp.unlink(missing_ok=True)

tg.add_handler(CommandHandler("id",chat_id))
tg.add_handler(CommandHandler("start",start))
tg.add_handler(CommandHandler("help",help_cmd))
tg.add_handler(CommandHandler("status",status))
tg.add_handler(CommandHandler("search",search_cmd))
tg.add_handler(MessageHandler(filters.Document.ALL,handle_document))

@app.on_event("startup")
async def startup():
    await init_db()
    await tg.initialize()
    await tg.start()
    webhook_base=os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL")
    if webhook_base:
        await tg.bot.set_webhook(webhook_base.rstrip("/")+"/telegram/webhook",secret_token=WEBHOOK_SECRET or None)

@app.on_event("shutdown")
async def shutdown():
    if tg.running: await tg.stop()
    await tg.shutdown()
    if pool: await pool.close()

@app.get("/")
async def health(): return {"ok":True,"service":"telegram-database-bot","version":"0.1.0"}

@app.post("/telegram/webhook")
async def webhook(request:Request):
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token")!=WEBHOOK_SECRET:
        raise HTTPException(403,"invalid webhook secret")
    await tg.process_update(Update.de_json(await request.json(),tg.bot))
    return JSONResponse({"ok":True})
