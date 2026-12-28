# Startup Mailer

[![CI](https://github.com/mohsen-bernaoui/startup-mailer/actions/workflows/ci.yml/badge.svg)](https://github.com/mohsen-bernaoui/startup-mailer/actions/workflows/ci.yml)

Sends a job application to a list of companies from your own Gmail: slowly, one message you have
approved at a time, with a permanent record of who was contacted, follow-ups, bounce and reply
detection, and alerts so it can be left running.

![Dashboard: what is left to do before anything can be sent](docs/screenshots/dashboard.png)

**Stack:** Python 3.12, FastAPI, SQLAlchemy 2 and Alembic, SQLite (PostgreSQL optional),
aiosmtplib and IMAP, a plain JavaScript UI with no build step, Docker, GitHub Actions.

## What it does

- **Reads contact lists** from PDF, Excel, Word, CSV and text files, repairs broken addresses and
  holds doubtful ones for you to check.
- **Asks before it sends.** Each message is mailed to you first, and a campaign cannot start until
  you have approved its exact list of recipients.
- **Never mails twice.** A unique index in the database blocks a second send of the same step to
  the same person, including after a crash or restart.
- **Paces itself** with a daily quota, a sending window, delays and a warm-up ladder, and pauses on
  a bounce spike or a login failure.
- **Listens**: bounces and replies are read from the inbox and stop further follow-ups.

| | |
|---|---|
| ![Recipients](docs/screenshots/recipients.png) | ![Building a campaign](docs/screenshots/campaign.png) |
| Every address and what happened to it | A campaign is a slice of the list plus a schedule |
| ![Message editor](docs/screenshots/templates.png) | |
| Write it, send it to yourself, approve it | |

Screenshots use the sample list in [inputs/sample.csv](inputs/sample.csv), whose addresses are
all on reserved example domains.

## A second opinion on replies

Keyword rules sort the replies first: automatic answers, opt-outs, refusals, "we will keep your
CV" and invitations. A reply that no rule recognises used to be listed with nothing beside it.
A small Naive Bayes model, written in plain Python, now reads those and may mark one
**maybe: wants to talk**, **maybe: declined** or **maybe: kept on file**.

![Who replied, with the model's guesses in dashed outlines](docs/screenshots/replies.png)

The guess is only shown. The reply stays unsorted in the database, and no follow-up is cancelled
or address blocked because of it. The model speaks only when it is at least 90% sure, the lowest
level tried at which it never read an invitation as a refusal.

**It learnt from 192 replies made up for this project, in French and English. It has not been
measured on real mail.**

| Test | Guesses shown | Right |
|---|---|---|
| Each training reply left out in turn | 64 of 192 | 56 |
| 60 other made-up replies that no rule matches | 39 | 39 |

Expect real mail to do worse than both, the second most of all: one person wrote both sets. In the
first test two of the eight wrong guesses read an invitation as something milder, so the reply
still needs reading. [The model](app/analysis/reply_model.py) ·
[the measurements](tests/test_reply_model.py)

## Run it

```bash
cp .env.example .env              # add your Gmail address and App Password
cp /path/to/your-cv.pdf cv/resume.pdf
docker compose up -d --build      # http://localhost:8000
```

Then: **Settings → Re-scan source files**, **Verify Gmail login**, and create a campaign with
**dry run** ticked. A dry run writes `.eml` files to `data/preview/` and sends nothing. Replace the
sample list by putting your own files in `inputs/`.

The UI has no login and listens on `127.0.0.1` only. Do not expose it on a network.

On Linux, run it as `UID=$(id -u) GID=$(id -g) docker compose up -d` so that `data/` is writable.

## Using it responsibly

Contact lists are personal data. Only mail addresses you may write to, keep the opt-out line in the
templates, and delete what you no longer need (`mailer purge`). `inputs/`, `cv/`, `data/` and
`.env` are all ignored by git.

## Tests

```bash
pip install -r requirements.lock
pip install -e ".[dev]"
pytest -q && ruff check app/ tests/ && mypy app/
```

## More

[Operating manual](docs/OPERATING.md): configuration, Gmail setup, alerts, how a campaign works,
the guard rails, the command line and the code layout.
