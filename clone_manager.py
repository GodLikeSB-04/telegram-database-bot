"""Owner-approved secondary Telegram bot instances sharing the primary PostgreSQL index.

Clone tokens are encrypted at rest. Clones expose search only; ingestion and administration
remain on the primary bot. Access continues to use the existing chat/user allowlists.
"""
import hashlib
import logging
import os
from typing import Any

import asyncpg
from cryptography.fernet import Fernet, InvalidToken
from telegram import Bot, Update
from telegram.ext import Application, CommandHandler, ContextTypes

log = logging.getLogger("dbot.clones")
_RUNTIME: dict[int, Application] = {}


def _fernet() -> Fernet:
    key = os.getenv("CLONE_TOKEN_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("Clone encryption is not configured by the owner.")
    try:
        return Fernet(key.encode("ascii"))
    except Exception as exc:
        raise RuntimeError("CLONE_TOKEN_ENCRYPTION_KEY must be a valid Fernet key.") from exc


def _encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def _decrypt(value: str) -> str:
    try:
        return _fernet().decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError) as exc:
        raise RuntimeError("Stored clone credential cannot be decrypted.") from exc


def _secret_for(token_secret_cipher: str) -> str:
    # Derive a stable, non-token webhook secret from the encryption key and ciphertext.
    key = os.getenv("CLONE_TOKEN_ENCRYPTION_KEY", "").encode("ascii")
    return hashlib.sha256(key + b":" + token_secret_cipher.encode("ascii")).hexdigest()


def _is_owner(update: Update, owner_ids: set[int]) -> bool:
    return bool(
        update.effective_chat
        and update.effective_chat.type == "private"
        and update.effective_user
        and update.effective_user.id in owner_ids
    )


async def _private_admin(update: Update, admin_ids: set[int]) -> bool:
    return bool(
        update.effective_chat
        and update.effective_chat.type == "private"
        and update.effective_user
        and update.effective_user.id in admin_ids
    )


async def _validate_token(token: str) -> str:
    probe = Bot(token=token)
    await probe.initialize()
    try:
        me = await probe.get_me()
        if not me.is_bot or not me.username:
            raise ValueError("That token does not belong to a valid Telegram bot.")
        return me.username
    finally:
        await probe.shutdown()


async def clone_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _private_admin(update, context.application.bot_data["clone_admin_ids"]):
        await update.effective_message.reply_text("Use /clone in a private chat with an authorized admin account.")
        return
    try:
        _fernet()
    except RuntimeError:
        await update.effective_message.reply_text(
            "Clone setup is not ready. The owner must configure CLONE_TOKEN_ENCRYPTION_KEY in the hosting environment first."
        )
        return
    context.user_data["awaiting_clone_token"] = True
    await update.effective_message.reply_text(
        "Send the new bot token as your next private message. It will be validated and the message will be deleted where Telegram permits. Do not send it in a group."
    )


async def capture_clone_token(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.user_data.get("awaiting_clone_token"):
        return
    if not await _private_admin(update, context.application.bot_data["clone_admin_ids"]):
        context.user_data.pop("awaiting_clone_token", None)
        return
    message = update.effective_message
    token = (message.text or "").strip()
    context.user_data.pop("awaiting_clone_token", None)
    try:
        await message.delete()
    except Exception:
        log.info("Could not delete clone-token message; Telegram may retain it in chat history.")
    if len(token) < 30 or ":" not in token or len(token) > 256:
        await context.bot.send_message(update.effective_chat.id, "That does not look like a valid bot token. Start again with /clone.")
        return
    try:
        username = await _validate_token(token)
        encrypted = _encrypt(token)
        async with context.application.bot_data["clone_pool"].acquire() as conn:
            existing = await conn.fetchval(
                "SELECT id FROM clone_bots WHERE lower(username)=lower($1) AND status IN ('pending','active')",
                username,
            )
            if existing:
                await context.bot.send_message(update.effective_chat.id, f"That bot is already registered (request ID {existing}).")
                return
            clone_id = await conn.fetchval(
                """INSERT INTO clone_bots(username, token_ciphertext, status, requested_by)
                   VALUES($1,$2,'pending',$3) RETURNING id""",
                username, encrypted, update.effective_user.id,
            )
        await context.bot.send_message(
            update.effective_chat.id,
            f"Request #{clone_id} for @{username} is pending owner approval. It is not active yet.",
        )
        for owner_id in context.application.bot_data["clone_owner_ids"]:
            try:
                await context.bot.send_message(owner_id, f"New clone request #{clone_id} for @{username}. Review with /pending_clones.")
            except Exception:
                log.info("Could not notify an owner about clone request %s", clone_id)
    except Exception as exc:
        # Never log or echo the submitted token or Telegram API exception text.
        log.warning("Clone token validation/request failed: %s", type(exc).__name__)
        await context.bot.send_message(update.effective_chat.id, f"Token validation failed ({type(exc).__name__}). No clone was activated.")


async def pending_clones(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, context.application.bot_data["clone_owner_ids"]):
        return
    async with context.application.bot_data["clone_pool"].acquire() as conn:
        rows = await conn.fetch("SELECT id,username,requested_by,created_at FROM clone_bots WHERE status='pending' ORDER BY id")
    if not rows:
        await update.effective_message.reply_text("No pending clone requests.")
        return
    lines = [f"#{r['id']} @{r['username']} · admin {r['requested_by']} · {r['created_at']:%Y-%m-%d %H:%M UTC}" for r in rows]
    await update.effective_message.reply_text("\n".join(lines)[:3900])


async def approve_clone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, context.application.bot_data["clone_owner_ids"]):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Use: /approve_clone ID")
        return
    clone_id = int(context.args[0])
    async with context.application.bot_data["clone_pool"].acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM clone_bots WHERE id=$1 AND status='pending'", clone_id)
    if not row:
        await update.effective_message.reply_text("No pending clone found with that ID.")
        return
    try:
        await activate_clone(
            clone_id=clone_id,
            token=_decrypt(row["token_ciphertext"]),
            pool=context.application.bot_data["clone_pool"],
            webhook_base=context.application.bot_data["clone_webhook_base"],
            approved_by=update.effective_user.id,
        )
        await update.effective_message.reply_text(f"Clone #{clone_id} (@{row['username']}) approved and activated.")
    except Exception as exc:
        log.error("Clone activation failed for id=%s: %s", clone_id, type(exc).__name__)
        await update.effective_message.reply_text(f"Activation failed ({type(exc).__name__}). Request remains pending.")


async def reject_clone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, context.application.bot_data["clone_owner_ids"]):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Use: /reject_clone ID")
        return
    async with context.application.bot_data["clone_pool"].acquire() as conn:
        result = await conn.execute(
            "UPDATE clone_bots SET status='rejected',token_ciphertext='' WHERE id=$1 AND status='pending'",
            int(context.args[0]),
        )
    await update.effective_message.reply_text("Clone request rejected." if result.endswith("1") else "No pending clone found.")


async def list_clones(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, context.application.bot_data["clone_owner_ids"]):
        return
    async with context.application.bot_data["clone_pool"].acquire() as conn:
        rows = await conn.fetch("SELECT id,username,status,requested_by,approved_by FROM clone_bots ORDER BY id DESC LIMIT 50")
    if not rows:
        await update.effective_message.reply_text("No clone records.")
        return
    await update.effective_message.reply_text("\n".join(
        f"#{r['id']} @{r['username']} · {r['status']} · requested by {r['requested_by']}"
        for r in rows
    )[:3900])


async def revoke_clone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, context.application.bot_data["clone_owner_ids"]):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Use: /revoke_clone ID")
        return
    clone_id = int(context.args[0])
    async with context.application.bot_data["clone_pool"].acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE clone_bots SET status='revoked',token_ciphertext='',secret_ciphertext=NULL WHERE id=$1 AND status='active' RETURNING username",
            clone_id,
        )
    if not row:
        await update.effective_message.reply_text("No active clone found.")
        return
    instance = _RUNTIME.pop(clone_id, None)
    if instance:
        try:
            await instance.bot.delete_webhook()
        except Exception:
            log.warning("Could not remove webhook for clone %s", clone_id)
        if instance.running:
            await instance.stop()
        await instance.shutdown()
    await update.effective_message.reply_text(f"Clone #{clone_id} (@{row['username']}) revoked.")


def _is_public_clone_request(update: Update) -> bool:
    # Clones are public-facing: any Telegram user may use them in a DM or group.
    # Keep this separate from the primary bot's chat/user allowlist.
    return bool(
        update
        and update.effective_chat
        and update.effective_user
        and update.effective_message
    )


async def clone_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_public_clone_request(update):
        return
    await update.effective_message.reply_text(
        "Public database search bot online. Use /search your query. "
        "Search is limited to datasets explicitly approved by the owner for public, non-sensitive sharing."
    )


async def clone_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_public_clone_request(update):
        return
    await update.effective_message.reply_text(
        "/start — bot status\\n"
        "/search words — search owner-approved public datasets\\n"
        "Available in private chats and groups. Private or unapproved datasets are not searchable."
    )


async def clone_search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from main import search_reply, OWNER_USER_IDS, pool as shared_pool
    if not _is_public_clone_request(update):
        return
    schedule = context.application.create_task
    from main import delete_message_later
    schedule(delete_message_later(context.bot, update.effective_chat.id, update.effective_message.message_id))
    query = " ".join(context.args).strip()
    if len(query) < 2:
        await search_reply(update, context, "Use: /search your search words")
        return
    user_id = update.effective_user.id
    chat = update.effective_chat.id
    async with shared_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", int(user_id))
            await conn.execute("DELETE FROM search_audit WHERE created_at < now() - interval '30 days'")
            if user_id not in OWNER_USER_IDS:
                recent = await conn.fetchval(
                    "SELECT count(*) FROM search_audit WHERE user_id=$1 AND created_at >= now() - interval '10 minutes'",
                    user_id,
                )
                if recent >= 5:
                    await search_reply(update, context, "Search limit reached: maximum 5 searches per 10 minutes.")
                    return
            audit_id = await conn.fetchval(
                "INSERT INTO search_audit(chat_id,user_id) VALUES($1,$2) RETURNING id",
                chat, user_id,
            )
        rows = await conn.fetch(
            """SELECT f.file_name,r.row_no,left(r.content,900) snippet
               FROM records r JOIN ingested_files f ON f.id=r.file_id
               WHERE f.clone_public=TRUE
                 AND r.search_text @@ plainto_tsquery('simple',$1)
               ORDER BY ts_rank(r.search_text,plainto_tsquery('simple',$1)) DESC
               LIMIT 8""",
            query,
        )
        await conn.execute("UPDATE search_audit SET result_count=$1 WHERE id=$2", len(rows), audit_id)
    if not rows:
        await search_reply(update, context, "No matches in owner-approved public datasets.")
        return
    await search_reply(
        update, context,
        "\n\n".join(f"File: {r['file_name']} · row {r['row_no']}\n{r['snippet']}" for r in rows)[:3900],
    )


async def clone_review_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner attests that a dataset has been reviewed and is safe to share."""
    if not _is_owner(update, context.application.bot_data["clone_owner_ids"]):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text(
            "Use /clone_review_file ID only after you have personally checked that the file "
            "contains no personal, credential, account, or other private data."
        )
        return
    file_id = int(context.args[0])
    async with context.application.bot_data["clone_pool"].acquire() as conn:
        result = await conn.execute(
            "UPDATE ingested_files SET clone_reviewed=TRUE WHERE id=$1",
            file_id,
        )
    await update.effective_message.reply_text(
        f"File #{file_id} marked as reviewed. It is NOT public yet; use /clone_allow_bulk N "
        "to approve reviewed files in bulk."
        if result.endswith("1") else "No file found with that ID."
    )


async def clone_review_bulk(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner attests that each explicitly listed file was manually reviewed."""
    if not _is_owner(update, context.application.bot_data["clone_owner_ids"]):
        return
    if not context.args or len(context.args) > 10 or any(not arg.isdigit() for arg in context.args):
        await update.effective_message.reply_text(
            "Use /clone_review_bulk ID1 ID2 ... (maximum 10 IDs). "
            "Only include files you personally checked and verified contain no personal, "
            "credential, account, or other private data. This marks them reviewed; it does not publish them."
        )
        return
    file_ids = list(dict.fromkeys(int(arg) for arg in context.args))
    async with context.application.bot_data["clone_pool"].acquire() as conn:
        rows = await conn.fetch(
            "UPDATE ingested_files SET clone_reviewed=TRUE WHERE id=ANY($1::bigint[]) RETURNING id",
            file_ids,
        )
    reviewed = sorted(row["id"] for row in rows)
    missing = sorted(set(file_ids) - set(reviewed))
    parts = []
    if reviewed:
        parts.append(f"Marked reviewed: {', '.join(map(str, reviewed))}")
    if missing:
        parts.append(f"Not found: {', '.join(map(str, missing))}")
    if reviewed:
        parts.append("These files are NOT public yet. Use /clone_allow_bulk N only after confirming they are safe to share.")
    await update.effective_message.reply_text("\\n".join(parts) if parts else "No matching files found.")


async def clone_allow_bulk(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Approve up to N owner-reviewed files, never unreviewed files."""
    if not _is_owner(update, context.application.bot_data["clone_owner_ids"]):
        return
    if not context.args or not context.args[0].isdigit() or int(context.args[0]) < 1:
        await update.effective_message.reply_text(
            "Use /clone_allow_bulk N. This approves up to N files previously marked "
            "with /clone_review_file; unreviewed files are never included."
        )
        return
    limit = min(int(context.args[0]), 100)
    async with context.application.bot_data["clone_pool"].acquire() as conn:
        rows = await conn.fetch(
            """WITH chosen AS (
                 SELECT id FROM ingested_files
                 WHERE clone_reviewed=TRUE AND clone_public=FALSE
                 ORDER BY id ASC LIMIT $1
               )
               UPDATE ingested_files f SET clone_public=TRUE
               FROM chosen WHERE f.id=chosen.id
               RETURNING f.id""",
            limit,
        )
    ids = [str(row["id"]) for row in rows]
    if ids:
        await update.effective_message.reply_text(
            f"Approved {len(ids)} reviewed file(s): {', '.join(ids)}"
        )
    else:
        await update.effective_message.reply_text(
            "No reviewed, unapproved files available. Review files first with /clone_review_file ID."
        )


async def set_clone_file_visibility(update: Update, context: ContextTypes.DEFAULT_TYPE, visible: bool) -> None:
    if not _is_owner(update, context.application.bot_data["clone_owner_ids"]):
        return
    if not context.args or not context.args[0].isdigit():
        command = "/clone_allow_file ID" if visible else "/clone_block_file ID"
        await update.effective_message.reply_text(f"Use: {command}. Only approve files you own or are authorized to share and have verified contain public, non-sensitive data.")
        return
    file_id = int(context.args[0])
    async with context.application.bot_data["clone_pool"].acquire() as conn:
        result = await conn.execute(
            "UPDATE ingested_files SET clone_public=$2 WHERE id=$1",
            file_id, visible,
        )
    await update.effective_message.reply_text(
        f"File #{file_id} is now {'approved for clone search' if visible else 'blocked from clone search'}."
        if result.endswith("1") else "No file found with that ID."
    )


async def clone_allow_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await set_clone_file_visibility(update, context, True)


async def clone_block_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await set_clone_file_visibility(update, context, False)


def _build_clone(token: str, pool: Any, admin_ids: set[int], owner_ids: set[int]) -> Application:
    instance = Application.builder().token(token).build()
    instance.add_handler(CommandHandler("start", clone_start))
    instance.add_handler(CommandHandler("help", clone_help))
    instance.add_handler(CommandHandler("search", clone_search_cmd))
    instance.bot_data["clone_pool"] = pool
    instance.bot_data["clone_admin_ids"] = admin_ids
    instance.bot_data["clone_owner_ids"] = owner_ids
    return instance


async def activate_clone(
    clone_id: int, token: str, pool: Any, webhook_base: str, approved_by: int
) -> None:
    if not webhook_base:
        raise RuntimeError("WEBHOOK_URL or RENDER_EXTERNAL_URL is not configured.")
    instance = _build_clone(token, pool, set(), set())
    try:
        await instance.initialize()
        await instance.start()
        async with pool.acquire() as conn:
            stored = await conn.fetchval("SELECT token_ciphertext FROM clone_bots WHERE id=$1 AND status='pending'", clone_id)
        if not stored:
            raise RuntimeError("Pending clone request no longer exists.")
        secret = _secret_for(stored)
        encrypted_secret = _encrypt(secret)
        async with pool.acquire() as conn:
            changed = await conn.fetchval(
                """UPDATE clone_bots
                   SET status='active',approved_by=$2,approved_at=now(),secret_ciphertext=$3
                   WHERE id=$1 AND status='pending' RETURNING id""",
                clone_id, approved_by, encrypted_secret,
            )
        if not changed:
            raise RuntimeError("Clone request was already processed.")
        _RUNTIME[clone_id] = instance
        await instance.bot.set_webhook(
            f"{webhook_base.rstrip('/')}/telegram/clones/{clone_id}/webhook",
            secret_token=secret,
            allowed_updates=["message"],
        )
    except Exception:
        _RUNTIME.pop(clone_id, None)
        try:
            await instance.bot.delete_webhook()
        except Exception:
            pass
        async with pool.acquire() as conn:
            await conn.execute(
                """UPDATE clone_bots SET status='pending',approved_by=NULL,approved_at=NULL,secret_ciphertext=NULL
                   WHERE id=$1 AND status='active'""",
                clone_id,
            )
        try:
            if instance.running:
                await instance.stop()
            await instance.shutdown()
        except Exception:
            log.warning("Clone cleanup after activation failure also failed for id=%s", clone_id)
        raise


async def restore_active_clones(pool: Any, webhook_base: str, admin_ids: set[int], owner_ids: set[int]) -> None:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id,username,token_ciphertext,secret_ciphertext FROM clone_bots WHERE status='active' ORDER BY id")
    for row in rows:
        instance = None
        try:
            token = _decrypt(row["token_ciphertext"])
            instance = _build_clone(token, pool, admin_ids, owner_ids)
            await instance.initialize()
            await instance.start()
            secret = _decrypt(row["secret_ciphertext"]) if row["secret_ciphertext"] else _secret_for(row["token_ciphertext"])
            await instance.bot.set_webhook(
                f"{webhook_base.rstrip('/')}/telegram/clones/{row['id']}/webhook",
                secret_token=secret,
                allowed_updates=["message"],
            )
            if not row["secret_ciphertext"]:
                async with pool.acquire() as conn:
                    await conn.execute("UPDATE clone_bots SET secret_ciphertext=$2 WHERE id=$1", row["id"], _encrypt(secret))
            _RUNTIME[row["id"]] = instance
        except Exception as exc:
            try:
                if instance is not None and instance.running:
                    await instance.stop()
                if instance is not None:
                    await instance.shutdown()
            except Exception:
                pass
            _RUNTIME.pop(row["id"], None)
            log.error("Could not restore clone id=%s: %s", row["id"], type(exc).__name__)


async def process_clone_update(clone_id: int, payload: dict) -> bool:
    instance = _RUNTIME.get(clone_id)
    if not instance:
        return False
    await instance.process_update(Update.de_json(payload, instance.bot))
    return True


async def stop_clones() -> None:
    # Keep Telegram webhooks registered across graceful restarts; startup restores
    # each active bot's in-process Application before accepting updates.
    for clone_id, instance in list(_RUNTIME.items()):
        if instance.running:
            await instance.stop()
        await instance.shutdown()
        _RUNTIME.pop(clone_id, None)


def register_clone_handlers(application: Application, pool: Any, admin_ids: set[int], owner_ids: set[int], webhook_base: str) -> None:
    application.bot_data["clone_pool"] = pool
    application.bot_data["clone_admin_ids"] = admin_ids
    application.bot_data["clone_owner_ids"] = owner_ids
    application.bot_data["clone_webhook_base"] = webhook_base
    application.add_handler(CommandHandler("clone", clone_command))
    application.add_handler(CommandHandler("pending_clones", pending_clones))
    application.add_handler(CommandHandler("approve_clone", approve_clone))
    application.add_handler(CommandHandler("reject_clone", reject_clone))
    application.add_handler(CommandHandler("clones", list_clones))
    application.add_handler(CommandHandler("revoke_clone", revoke_clone))
    application.add_handler(CommandHandler("clone_review_file", clone_review_file))
    application.add_handler(CommandHandler("clone_review_bulk", clone_review_bulk))
    application.add_handler(CommandHandler("clone_allow_bulk", clone_allow_bulk))
    application.add_handler(CommandHandler("clone_allow_file", clone_allow_file))
    application.add_handler(CommandHandler("clone_block_file", clone_block_file))
    from telegram.ext import MessageHandler, filters
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, capture_clone_token))
