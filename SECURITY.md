# Security policy

## Supported versions

Sounding is a preview (0.x). Only the latest release gets security fixes; update with the installer (README 「更新」). `main` between releases is not supported.

## Reporting a vulnerability

Please do not open a public issue. Report it privately on GitHub: **Security → Report a vulnerability** in [pathvector-studio/sounding](https://github.com/pathvector-studio/sounding/security/advisories/new). Japanese or English is fine.

Include the version (`docker compose exec sounding-worker cat /app/VERSION`), how you run it (this machine only, LAN, Tailscale, Cloudflare Tunnel) and the steps to reproduce. Do not include real API keys, webhook URLs, passwords or the contents of your `.env`; if one was exposed, revoke it first.

This is a small project maintained in spare time. We aim to acknowledge a report within a week and to publish a fix as a PATCH release with a GitHub security advisory; we cannot promise a timeline.

## What is in scope

- The web UI and API (`sounding-web`): authentication, session cookies, the Atom feed token, anything that lets an unauthenticated client read data or the read-only database role write.
- The worker: handling of fetched mail and feeds (parsing, size limits, redirects), what is sent to the LLM provider, leaking secrets into logs, `job_runs` or `deliveries`.
- `install.sh`, `scripts/backup.sh` and `scripts/restore.sh`: file permissions of `.env` and backups, secrets in process arguments.
- The compose setup: ports exposed beyond `BIND_ADDRESS`, sidecars reaching the database.

Out of scope: running with `WEB_PASSWORD_HASH` empty on a network you do not trust (the UI warns about this), weaknesses of your own reverse proxy, Tailscale or Cloudflare configuration, and the content of summaries an LLM writes.

## How Sounding handles data

See README (「設計上の前提」, 「LLM による要約」, 「配信」). In short: secrets stay in `.env`; e-mail addresses of senders are stored only as HMAC identifiers; with `LLM_PROVIDER=none` (the default) nothing is sent to an LLM; fetched bodies are deleted after `CONTENT_RETENTION_DAYS`.
