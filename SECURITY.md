# Security Policy

## Reporting a vulnerability

Please **do not** open a public issue for security problems. Use GitHub's
[private vulnerability reporting](../../security/advisories/new) instead.

## Protecting your own keys

This bot signs requests with your Kalshi API private key. Keep it safe:

- Never commit `.env`, `*.pem` files or `kalshi_bot.db` (all are gitignored).
- If a key is ever exposed, revoke it immediately in Kalshi under
  **Account → Settings → API Keys** and create a new one.
- Test changes against the demo environment (`KALSHI_ENV=demo`) before using real funds.
