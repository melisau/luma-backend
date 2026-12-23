# Liora API

The FastAPI backend of [Liora](https://liora.melisauyar.com): digital invitations, RSVPs, and moderated photos and messages from guests.

**Live site:** [liora.melisauyar.com](https://liora.melisauyar.com) · **Frontend:** [liora-frontend-repo](https://github.com/melisau/liora-frontend-repo)

[![CI](https://github.com/melisau/liora-backend-repo/actions/workflows/ci.yml/badge.svg)](https://github.com/melisau/liora-backend-repo/actions/workflows/ci.yml)
[![Uptime](https://github.com/melisau/liora-backend-repo/actions/workflows/uptime.yml/badge.svg)](https://github.com/melisau/liora-backend-repo/actions/workflows/uptime.yml)

The frontend README has [screenshots and the product overview](https://github.com/melisau/liora-frontend-repo#readme).

## Highlights

**Accounts and sessions**
- Passwords hashed with bcrypt, and short-lived JWTs that the frontend renews while the host is active.
- Each account has a session version, so changing or resetting the password signs out every device.
- Email verification and password reset with single-use, time-limited links. Only a hash of each link is stored.
- Rate limits on sign-in, RSVP, messages and uploads, shared through PostgreSQL in production.

**Guest access**
- Every guest can get a personal invitation link. Issuing a new link revokes the old one, and only SHA-256 hashes are stored.
- An optional access code per event, exchanged for an HttpOnly, SameSite cookie.
- A private album switch, and team roles (owner, editor, viewer) for shared events.

**Photos**
- Stored in a private bucket and served only through the API, which checks access on every request.
- Uploads are rotated by EXIF, resized and compressed, with HEIC support, duplicate detection by content hash and a guard against decompression bombs.
- Hosts approve, hide or favourite photos and messages, and can download the whole album as a ZIP.

**Personal data**
- Account export and account deletion.
- Opt-in automatic deletion of photos and messages after a date the host chooses.
- Terms acceptance stored with the version of the text that was shown.

**Operations**
- 27 Alembic migrations, applied on startup, with a test that checks the migration chain.
- In production the app refuses to start with a weak secret, a non-PostgreSQL database, local file storage, non-HTTPS origins or missing SMTP.
- Request IDs on every response, Sentry error tracking, nightly `pg_dump` backups with an off-site copy to Backblaze B2, and a restore drill script.
- Pinned dependency versions and an uptime check every five minutes.

## Tech stack

| Area | Choice |
|------|--------|
| Language | Python 3.12 |
| Web | FastAPI, Uvicorn, Pydantic settings |
| Data | SQLAlchemy 2, Alembic, PostgreSQL (SQLite for local development) |
| Files | S3-compatible private storage (SeaweedFS in production), Pillow and pillow-heif |
| Auth | PyJWT, bcrypt |
| Hosting | Docker Compose on one server with Caddy for HTTPS, PostgreSQL 16 and SeaweedFS |
| Quality | 200+ pytest tests, Ruff lint and Ruff formatting; GitHub Actions runs all three, builds the Docker image and smoke-tests the container |

```text
Browser ──HTTPS──> Caddy ──> FastAPI ──> PostgreSQL
                               │   └───> SeaweedFS (private photo bucket)
                               └── also serves the static frontend
```

## API at a glance

All routes are under `/api`. The full interactive schema is at `/docs` when the app runs locally.

| Area | Examples |
|------|----------|
| Guests | `GET /events/{token}`, `POST /events/{token}/rsvp`, `POST /events/{token}/photos`, `POST /events/{token}/messages` |
| Accounts | `POST /admin/register`, `POST /admin/login`, `POST /admin/refresh`, `GET /admin/me/export`, `DELETE /admin/me` |
| Events | `GET/POST/PATCH/DELETE /admin/events`, guests, members, invitation content, cover, music and visual assets |
| Moderation | `PATCH/DELETE /admin/photos/{id}`, messages, `GET /admin/events/{token}/album.zip`, `guests.csv` |

## Run it locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000
```

The API docs are then at http://127.0.0.1:8000/docs and the health check at http://127.0.0.1:8000/health. To serve the frontend from the same port, clone [liora-frontend-repo](https://github.com/melisau/liora-frontend-repo) into a folder named `luma-frontend` next to this one and run on port 5500 instead, as its README explains.

With Docker:

```bash
cp .env.example .env
docker compose up --build                      # SQLite
docker compose --profile postgres up --build   # PostgreSQL
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q
```

The test suite sets its own test settings, so no `.env` file or environment variables are needed.

## Project structure

```text
app/
  api/          Route modules: guest access, event data, photos, accounts and events
  core/         Settings and security helpers
  db/           SQLAlchemy models and session
  schemas/      Pydantic request and response models
  services/     Business logic: storage, photos, email, reminders, rate limits, retention
alembic/        Database migrations
tests/          Pytest suite
deploy/         Production setup on one server (Caddy, Compose, backups)
scripts/        Backup and restore helpers
docs/           Developer guide
```

## More documentation

- [Developer guide](docs/DEVELOPMENT.md): environment variables, full endpoint list, storage, production checklist and detailed feature notes
- [Server setup](deploy/README.md) and [operations](OPERATIONS.md), in Turkish
- [Koyeb, Neon and Cloudflare setup](KOYEB_DEPLOYMENT.md), an earlier hosting option

## Name

Liora was called Luma during development. The repositories now carry the new name, but the local folder names and some code identifiers still use the old one.

## Author

Built by [Melisa Uyar](https://melisauyar.com) ([GitHub](https://github.com/melisau)).

## License

Not specified by the project owner.
