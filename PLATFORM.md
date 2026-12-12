# Platform HTTP services

**One image runs a login service or a single-account MCP service.** Select the service with the module entrypoint:

```sh
python -m telegram_mcp.platform login
python -m telegram_mcp.platform connection
```

Both services listen on `0.0.0.0:$PORT` (default `8000`). `GET /healthz` reports liveness, and `GET /readyz` reports readiness. These probes are public. Other routes require `Authorization: Bearer <service key>`; authentication errors return `401 {"error":"unauthorized"}`. HTTP errors contain a stable `error` code. Provider exception text and tracebacks stay out of responses and logs.

Both services require `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`. Runtime state is ephemeral: the entrypoint defaults `XDG_STATE_HOME` to `/tmp` and `TELEGRAM_TRANSCRIPT_CACHE_DIR` to `/tmp/telegram-mcp/transcripts`. The container runs as `appuser`. The image's default command retains the standalone HTTP runner; override the command to select a platform service.

## Login API reference

**The login service exchanges a completed Telegram login for a portable session string.** Set `LOGIN_SERVICE_KEY` to the service key. Each attempt owns an in-memory Telethon client and expires after 600 seconds. Expiration and cancellation interrupt active RPC operations, disconnect the client, and remove the attempt. Credential-free terminal metadata allows a subsequent poll to report `expired` or `cancelled`.

| Request | Request body | Response |
| --- | --- | --- |
| `POST /login` | `{}` | `{attemptId, step:"qr", qrUrl, qrExpiresAt}` |
| `GET /login/:id` | — | Current step and its fields |
| `POST /login/:id/phone` | `{phone}` | `code`, or `phone` with `error:"invalid_phone"` / `"flood"` |
| `POST /login/:id/code` | `{code}` | `done`, `password`, or `code` with `error:"invalid_code"` / `"code_expired"` |
| `POST /login/:id/password` | `{password}` | `done`, or `password` with `error:"invalid_password"` |
| `DELETE /login/:id` | — | `204` |
| `POST /check` | `{session}` | `{account}`, or `401 {"error":"session_revoked"}` |

The service refreshes expired QR tokens in the background. `qrUrl` is a `tg://login?token=...` URL; `qrExpiresAt` is an ISO timestamp. Polls can observe `scanned` while Telegram completes authorization. A `password` step can include a `hint`. Submitting a phone number from `qr` selects phone login.

```text
qr -> scanned -> done
             -> password -> done
qr -> phone -> code -> done
                   -> password -> done
any active step -> failed
```

A `done` result contains `{account, session}`. The service disconnects the client before returning this result and preserves the Telegram authorization. Only one request can consume the session; subsequent requests for the attempt return `404`. The account contains a decimal-string `id` and optional `username`, `firstName`, and `lastName` strings.

A failed attempt contains `reason:"expired"`, `"cancelled"`, or `"telegram_unreachable"`. Login operations use the smaller of 30 seconds and the attempt's remaining lifetime. Completion and session delivery both require an active, unexpired attempt. A session check always disconnects its temporary client. A transient check failure returns `503 {"error":"telegram_unreachable"}`. Passwords, login codes, and session strings belong in request bodies, never in URLs or application logs.

## Connection API reference

**Each connection process owns one Telegram session and exposes the fork's complete tool catalog.** The console gateway enforces agent permissions. The connection service requires these environment variables:

| Variable | Value |
| --- | --- |
| `MCP_AUTH_TOKEN` | Bearer key for MCP and internal routes |
| `TELEGRAM_SESSION_STRING` | Authorized Telegram session |
| `CONNECTION_ID` | Console connection identifier |
| `CONSOLE_STATUS_URL` | Console callback URL |
| `MEDIA_DIR` | Ephemeral media directory; default `/tmp/media` |
| `MEDIA_MAX_BYTES` | Media storage budget; default `419430400` bytes |

The service reads the unsuffixed session string as its sole account. `POST /mcp` implements stateless Streamable HTTP. Responses use the MCP protocol without `Mcp-Session-Id`. Dialog-cache warmup runs in the background. Readiness requires a connected, authorized client. After bearer authentication, `/mcp` rejects unavailable clients with `503 {"error":"not_ready"}` and revoked sessions with `503 {"error":"session_revoked"}`. Health probes, file delivery, and logout retain their own route behavior.

`download_media` stores a file under a random identifier in `MEDIA_DIR` and returns `agentek-file://<fileId>` with its original name and byte size. A supplied `file_path` does not change this destination. Fetch the file with `GET /internal/files/<fileId>` and the service bearer key. The response streams the file with `Content-Type` and attachment `Content-Disposition`, then deletes it after successful delivery. Repeated fetches return `404`. Range requests receive the complete file because delivery consumes it. Storage pressure evicts the oldest files; individual downloads also retain the standalone tool's size limit.

Revoked or deactivated sessions make readiness fail and trigger one status report to `CONSOLE_STATUS_URL`, authenticated with `MCP_AUTH_TOKEN`:

```json
{"status":"needs_relogin","reason":"session_revoked"}
```

Reasons also distinguish `auth_key_duplicated`, `session_expired`, and `user_deactivated`. Network errors and server errors trigger retries with a bounded delay. `POST /internal/logout` logs the session out in Telegram and returns `204`. After logout, all routes except `/healthz` return `401 {"error":"session_revoked"}`.

## Container publication

**The Docker workflow publishes `ghcr.io/windbit/telegram-mcp` after its image and Compose checks pass.** Pushes to `main` publish `main` and `latest`. Tags matching `v*.*.*` publish the tag and its version without the leading `v`. Publication uses the workflow's `GITHUB_TOKEN` with package-write permission. Pull requests run build checks.
