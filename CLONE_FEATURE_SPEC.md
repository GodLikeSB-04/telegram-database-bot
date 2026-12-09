# Approved Multi-Bot Clone Feature

## Goal
Allow an authorized administrator to request a second Telegram bot that uses the same approved, non-sensitive dataset index and shared storage. The existing bot remains the primary bot and must continue working unchanged.

## Roles and approval
- The configured owner IDs are the only principals allowed to approve, reject, suspend, or revoke clones.
- Existing approved admins may start a clone request.
- A clone is never activated by its creator. It remains pending until the owner approves it.
- A clone creator cannot change its permissions, rotate its token, or activate it without owner approval.
- The owner can list pending/active clones and revoke any clone.

## Token handling
- Accept clone setup only in a private chat with the primary bot.
- Never accept a token as a command argument or in a group.
- Ask for the token as a one-time private message; delete the incoming token message immediately where Telegram permits.
- Validate the token with Telegram getMe before creating a pending request.
- Encrypt tokens at rest with Fernet using a dedicated CLONE_TOKEN_ENCRYPTION_KEY environment secret.
- Never log, echo, display, or include tokens in error messages, audit rows, or status output.
- If the encryption key is absent or invalid, fail closed and disable clone registration.
- Do not store the token in plaintext in PostgreSQL.

## Runtime architecture
- Keep the existing primary bot webhook and token unchanged.
- Give each approved clone its own webhook path and Telegram Application instance.
- Rehydrate approved clone instances from encrypted database records on service startup.
- Share PostgreSQL dataset tables and the configured durable storage backend; do not duplicate indexed records.
- Give each clone an independent bot identity, webhook secret, and per-bot rate limit.
- Ensure webhook requests are routed to the correct bot instance and authenticated.
- A clone must not be activated until its token has been validated and the owner has approved it.

## Data and access safety
- Shared search must be limited to datasets the owner is authorized to process and that are public or otherwise non-sensitive.
- Do not expose leaked/private personal records, credentials, private-person dossiers, or identity matching.
- Keep ingestion and administrative commands owner/admin-only; public clone users receive only the explicitly approved safe search experience.
- Apply per-user throttling and avoid high-volume bot replies to prevent Telegram flood control.
- Keep primary-bot permissions and clone permissions separate.

## Owner commands (proposed)
- /clone — begin a private clone request (approved admins only).
- /pending_clones — owner-only pending request list.
- /approve_clone ID — owner-only activation.
- /reject_clone ID — owner-only rejection and encrypted-token deletion.
- /clones — owner-only clone status list.
- /revoke_clone ID — owner-only suspension, webhook removal, and encrypted-token deletion.

## Acceptance checks
1. Existing primary bot token, webhook, handlers, and database rows remain unchanged.
2. Non-admin users cannot start clone registration.
3. Group token submissions are rejected and never persisted.
4. Invalid tokens are rejected without persistence.
5. Valid tokens are encrypted and remain pending until owner approval.
6. Only owner IDs can approve, reject, suspend, or revoke.
7. Pending clones never receive a webhook or process updates.
8. Approved clones work under their own bot identity and use the shared approved dataset index.
9. Restart restores approved clones without exposing tokens.
10. Revoke removes the clone webhook and makes its bot inactive.
11. Automated tests cover authorization, token encryption, approval, webhook routing, and restart recovery.
12. No deploy is performed until tests pass and the Render encryption secret is configured.
