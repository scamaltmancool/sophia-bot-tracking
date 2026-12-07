# Security Policy

## Secrets

This project reads credentials from `.env`:

- `DISCORD_TOKEN` — full access to the Discord account.
- `WEBHOOK_URL` / `MIRROR_WEBHOOK_URL` — anyone holding one can post to that
  channel.

`.env` is git-ignored. Only `.env.example` with blank values belongs in the
repository. The terminal masks secrets in its output and checks that git ignores
`.env`.

## If a credential leaks

1. Change the Discord account password to invalidate the token.
2. Delete the leaked webhook in the channel settings and create a new one.
3. Put the new values in `.env` and restart the logger.
4. Remove the secret from git history before publishing (for example with
   `git filter-repo`), not just from the latest commit.

## Reporting

Do not open a public issue containing a token or webhook URL. Contact the
maintainer privately instead.
