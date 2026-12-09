"""Owner-approved secondary Telegram bot instances sharing the primary PostgreSQL index.

Clone tokens are encrypted at rest. Clones expose search only; ingestion and administration
remain on the primary bot. Access continues to use the existing chat/user allowlists.
"""
import hashlib
import logging
import os
import secrets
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
    return bool(update.effective_user and update.effective_user.id in owner_ids)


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
            username=row["username"],
            token=_decrypt(row["token_ciphertext"]),
            pool=context.application.bot_data["clone_pool"],
            webhook_base=context.application.bot_data["clone_webhook_base"],
        )
        async with context.application.bot_data["clone_pool"].acquire() as conn:
            await conn.execute(
                "UPDATE clone_bots SET status='active',approved_by=$2,approved_at=now() WHERE id=$1 AND status='pending'",
                clone_id, update.effective_user.id,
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
    instance = _RUNTIME.pop(clone_id, None)
    if instance:
        try:
            await instance.bot.delete_webhook()
        except Exception:
            log.warning("Could not remove webhook for clone %s", clone_id)
        if instance.running:
            await instance.stop()
        await instance.shutdown()
    async with context.application.bot_data["clone_pool"].acquire() as conn:
        result = await conn.execute(
            "UPDATE clone_bots SET status='revoked',token_ciphertext='',secret_ciphertext=NULL WHERE id=$1 AND status='active'",
            clone_id,
        )
    await update.effective_message.reply_text("Clone revoked." if result.endswith("1") else "No active clone found.")


def _build_clone(token: str, pool: Any, admin_ids: set[int], owner_ids: set[int]) -> Application:
    from main import search_cmd, start, help_cmd
    instance = Application.builder().token(token).build()
    instance.add_handler(CommandHandler("start", start))
    instance.add_handler(CommandHandler("help", help_cmd))
    instance.add_handler(CommandHandler("search", search_cmd))
    instance.bot_data["clone_pool"] = pool
    instance.bot_data["clone_admin_ids"] = admin_ids
    instance.bot_data["clone_owner_ids"] = owner_ids
    return instance


async def activate_clone(clone_id: int, username: str, token: str, pool: Any, webhook_base: str) -> None:
    if not webhook_base:
        raise RuntimeError("WEBHOOK_URL or RENDER_EXTERNAL_URL is not configured.")
    instance = _build_clone(token, pool, set(), set())
    await instance.initialize()
    await instance.start()
    async with pool.acquire() as conn:
        stored = await conn.fetchval("SELECT token_ciphertext FROM clone_bots WHERE id=$1", clone_id)
    if not stored:
        raise RuntimeError("Clone request record is missing.")
    secret = _secret_for(stored)
    try:
        await instance.bot.set_webhook(
            f"{webhook_base.rstrip('/')}/telegram/clones/{clone_id}/webhook",
            secret_token=secret,
            allowed_updates=["message"],
        )
        encrypted_secret = _encrypt(secret)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE clone_bots SET secret_ciphertext=$2 WHERE id=$1",
                clone_id, encrypted_secret,
            )
        _RUNTIME[clone_id] = instance
    except Exception:
        if instance.running:
            await instance.stop()
        await instance.shutdown()
        raise


async def restore_active_clones(pool: Any, webhook_base: str, admin_ids: set[int], owner_ids: set[int]) -> None:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id,username,token_ciphertext,secret_ciphertext FROM clone_bots WHERE status='active' ORDER BY id")
    for row in rows:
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
            log.error("Could not restore clone id=%s: %s", row["id"], type(exc).__name__)


async def process_clone_update(clone_id: int, payload: dict) -> bool:
    instance = _RUNTIME.get(clone_id)
    if not instance:
        return False
    await instance.process_update(Update.de_json(payload, instance.bot))
    return True


async def stop_clones() -> None:
    for clone_id, instance in list(_RUNTIME.items()):
        try:
            await instance.bot.delete_webhook()
        except Exception:
            pass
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
    from telegram.ext import MessageHandler, filters
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, capture_clone_token))
