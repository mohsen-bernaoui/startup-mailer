# Startup Mailer

Extracts contact addresses out of a folder of scraped company directories, then
drips a job application over a slice of them from your own Gmail — slowly, with a
permanent record of who was contacted, follow-ups, bounce and reply detection,
and WhatsApp alerts so the whole thing can be left running and watched from a
phone.

---

## Quick start

```bash
cp .env.example .env          # then edit it - see "Gmail setup" below
mkdir -p data                 # the container writes previews and backups here
docker compose up -d --build
open http://localhost:8000
```

The UI is published on `127.0.0.1` only. There is no login, so exposing it on
the network would let anyone reach it start a campaign as you; if you need
access from elsewhere, put it behind a tunnel rather than changing the port
binding.

On Linux, `data/` must be writable by the container. Compose runs the app as
`${UID}:${GID}`, so `UID=$(id -u) GID=$(id -g) docker compose up -d` is the
reliable form; the entrypoint fails with a clear message if it cannot write.

First run, in order:

1. **Settings → Re-scan source files.** Reads all 34 files in `Start Up mails/`
   and loads the addresses. Takes about a minute.
2. **Settings → Send test alert.** Proves alerts work before anything depends on
   them. It names the channels it reached, so you know where to look.
3. **Settings → Verify Gmail login.** Catches a wrong App Password now rather
   than at 2am.
4. **Campaign → Create**, tick **dry run**, and walk the four steps. Open the
   `.eml` files it writes to `data/preview/` and check the CV is attached.
5. Only then create a real campaign.

---

## Configuration

Three things in `.env` are worth understanding before you edit them, because
each has a form that looks right and is not.

**`DATABASE_URL`.** The part before `://` names the *driver*, not the host:

```ini
DATABASE_URL=postgresql+psycopg://mailer:password@db:5432/mailer
#            ^^^^^^^^^^^^^^^^^^^ driver          ^^ host
```

The host is `db` — the compose service name — because Postgres runs in its own
container. Writing `localhost` there means the app container itself, which runs
no database. Both mistakes are refused at boot with a message naming the fix.
`POSTGRES_USER`/`POSTGRES_PASSWORD`/`POSTGRES_DB` create that database, so they
must agree with the URL; a disagreement is reported as a warning.

**`RESUME_PATH`** is a path *inside the container*. Compose bind-mounts your CV
from the repo root to `/app/resume.pdf`, so there is no such file on the host and
there never will be. To use a different CV, change the left-hand side of that
mount in `docker-compose.yml`.

**`INPUT_DIR` and `DATA_DIR`** are filesystem paths and have nothing to do with
the database. Postgres stores the rows — recipients, campaigns, the send log, the
blacklist. These two hold what is not rows:

| | |
|---|---|
| `INPUT_DIR` | your `Start Up mails/` folder, mounted read-only and never written to |
| `DATA_DIR` | `.eml` previews, backups, `emails_db.json`, `suppression.txt` |

Compose sets both in its `environment:` block, which overrides `.env` — so
editing them there has no effect. They matter only when running outside Docker.

---

## Gmail setup

Gmail will reject your normal account password. You need an **App Password**,
which requires 2-Step Verification:

1. Google Account → Security → turn on **2-Step Verification**
2. Google Account → Security → **App passwords**
3. Create one for "Mail", copy the 16 characters into `GMAIL_APP_PASSWORD`

`IMAP_ENABLED=true` uses the same credentials to read your inbox for bounces and
replies. IMAP must be enabled in Gmail settings (it is, by default).

### Limits worth taking seriously

A free Gmail account is capped around **500 recipients a day**, and sustained
bulk patterns get accounts suspended well before that number. This application
will not exceed 400/day whatever the configuration says, warns above 150, and
ramps a new account up gradually (10 → 20 → 40 → 80 → your quota) over the first
days. **Leave the warm-up on.** Losing the account costs far more than a slow
first week.

---

## Alerts

**With `NOTIFY_BACKEND=none` nothing tells you anything** — not a campaign that
stopped itself, not a bounce spike, not a reply. Startup says so in the log, and
it is the default only because the application cannot guess where to reach you.
One line turns it on, with no third party involved:

```ini
NOTIFY_BACKEND=email
```

What you get told about a pause depends on which kind it is. A campaign that
stops **itself** — bounce spike, SMTP auth failure, a template that will not
render — is recorded as important and reaches you within a minute. A campaign
**you** paused is not announced, because a message telling you what you just did
is what trains you to ignore the channel.

A console left open is told either way, immediately, without a reload; and if the
tab is not the one you are looking at, a system notification carries a self-pause
through. The browser asks permission the first time you approve or resume a
campaign, never on page load.

### What you are told about a finished campaign

Two messages, because the interesting number does not exist yet when the first
one is sent.

**When it finishes**, immediately: what went out, what failed or bounced, how
many days it took, and how many follow-ups are now scheduled. Deliberately **no
reply rate** — replies arrive over the following days, which is why
`FOLLOWUP_DAYS` defaults to `7,21`, so a rate quoted at that moment is always
about zero and would make a good campaign look like a failure.

**Seven days later**, once replies have landed: the actual reply rate, the bounce
rate, and a line per message so you can see which pitch was answered. It is sent
once and only for a campaign that actually mailed somebody — a dry run has no
results worth reporting.

**Stopping** a campaign that had already sent tells you too, with the same
summary. One that never sent stays quiet: there is no outcome to report.

The same numbers appear on the campaign itself, in a report panel below the
status strip, read from the same endpoint the messages are written from — so the
screen and the message cannot disagree.

`NOTIFY_BACKEND` takes a comma-separated list, so you can run more than one:

```ini
NOTIFY_BACKEND=email,callmebot
```

A channel whose credentials are missing is skipped at startup with a line in the
log. It never blocks a send, and it never stops the other channels — which is the
reason for listing two.

**Email** (recommended, and the one to start with). Sends to `REPLY_TO` using the
Gmail account you already configured. No account, no pairing, no third party: if
the mailer can send at all, this works. Messages carry an `X-Mailer-Notification`
header so the inbox scanner ignores them.

**CallMeBot** — free WhatsApp, but a best-effort third party. One-time pairing you
must do by hand, and nothing here can do it for you:

1. Save **+34 621 331 709** to your phone contacts.
2. WhatsApp that number exactly: `I allow callmebot to send me messages`
3. It replies with an API key → `CALLMEBOT_APIKEY`, and your number →
   `WHATSAPP_TO`.

Their bot sometimes never answers. If that happens, leave `CALLMEBOT_APIKEY`
empty — email carries on regardless — and paste the key in whenever it arrives.
Rate-limited to roughly one message a minute, so alerts are batched and merged.

**Twilio** — reliable, paid. The sandbox session expires every 72 hours, so a
long-running deployment needs a paid number.

**Meta Cloud API** — official and free for service messages, but needs a Meta
Business account and app review.

What triggers a message: campaign started / batch done / finished, daily cap
reached, **a reply arrives** (high priority), a bounce spike, an SMTP auth
failure or failure streak (critical, ignores quiet hours), app restart, and a
09:00 daily digest. Quiet hours default to 22:00–08:00.

---

## The data this holds, and how to get rid of it

The database contains roughly nine thousand contact addresses scraped from
company directories. Many are named individuals (`firstname.lastname@company.tn`),
which makes them personal data. Two things follow from that.

**Where it lives.** Postgres in a named Docker volume, plus a nightly `pg_dump`
under `data/backups/`, unencrypted, kept for `BACKUP_RETENTION_DAYS` (14 by
default). `data/` is gitignored so none of it reaches the repository. If you ever
sync that folder to cloud storage, encrypt it first.

**Deleting someone.** Blacklisting deliberately *keeps* the row — forgetting an
address is how you end up mailing it again by accident. When you genuinely need
the data gone:

```bash
docker compose exec app mailer purge --never-contacted            # shows what would go
docker compose exec app mailer purge --never-contacted --confirm DELETE
```

It refuses to delete anyone with send history. That record is the only thing here
that cannot be reconstructed, and losing it means re-contacting people who were
already written to. Blacklist entries are untouched and keep working, because
they match on the address rather than on a row.

---

## Nothing goes out that you have not read

Every template — the initial message **and each follow-up** — has to be mailed to
you and approved before a live campaign may use it. On the **Message** tab:

1. **Send this to me.** The real message: same renderer, same assembly, the CV
   attached, addressed to mock data (`rh@groupe-acmetel.com.tn`). Only the
   recipient and a `[TEST]` subject marker differ. Below a rule it also shows the
   same template rendered for a mailbox provider, where no company name can be
   derived and the wording has to stand without one — about a fifth of this list.
2. Read it on the device you would read it on.
3. **I've read it — approve.**

Editing the wording withdraws approval automatically; renaming a template or
switching it off does not, because neither changes a character of what a
recipient reads.

### Writing your own message

The four bundled messages are a starting point, not the set. On the **Message**
tab, **+ New message** writes one from a starter that already uses the real
variables, and **Duplicate** copies the one you are looking at — which is the
realistic way to write a second pitch: start from one that works and change three
sentences.

A new message arrives **switched off**, and the order that follows is the one the
rest of the product already insists on: write it, send it to yourself, approve
it, then tick **Active**. Nothing that is switched off is ever sent, and nothing
that is switched off can block a campaign — which is why a half-written draft
cannot stall approval of everything else.

**Kind** is what decides when it goes out. *Initial* is the first message;
*Follow-up 1* and *Follow-up 2* are sent at the offsets in `FOLLOWUP_DAYS`. A
follow-up numbered past the last configured offset is accepted and says so:
nothing will send it until another offset exists.

**Delete** is refused in two cases, each with the reason. A message that has been
sent stays, because the send log is what answers "which pitch did this company
get, and did they reply?" and it cannot be reconstructed. A message a queued or
running campaign still uses stays, because deleting it would leave the worker
with nothing to send. Switching it off does what deletion is usually wanted for.

Deleted stays deleted, including across a restart — the bundled four are
installed on a fresh database, not re-created on every boot. The trade-off: a
message added to a future version will not appear in an existing install.

This exists because rendering a template only ever proved it *could* render. It
said nothing about whether the paragraphs survive a real mail client or whether
the CV opens. Follow-ups were worse off: the campaign preview renders step 0
only, so steps 1 and 2 — the messages most likely to irritate someone who did
not answer the first — went to strangers having been read by nobody.

From the command line:

```bash
docker compose exec app mailer template list
docker compose exec app mailer template test en_followup1
docker compose exec app mailer template approve en_followup1
```

---

## How a campaign works

Nothing is sent until you approve a **materialised list** of exactly who gets
mailed. Four steps:

**1 · Selection** — the file picker is on the campaign screen itself: every
extracted file, with what each would actually contribute. `Will send` is the
honest number — suspects still in triage, addresses you have blocked, and anyone
already contacted are subtracted before you see it, and each of those three is
shown beside it, so a file offering 12 of 103 explains itself. **Add file** takes
the whole thing. For anything more precise, the Recipients tab is still a
filterable table over every address, where you can add a filtered subset or tick
individual checkboxes.

Three kinds of address are never selected, and are counted rather than dropped
in silence:

| Never sent | Why |
|---|---|
| Your own address | It is in the scraped list — the corpus came from public directories and one of them lists you. Both `GMAIL_USER` and `REPLY_TO`. |
| `noreply@`, `postmaster@`, `abuse@`, … | They reach a robot or nobody, and mailing them costs sender reputation. |
| Anything on the blacklist | You decided, and the decision is honoured before the count you approve, not after. |

The first two used to be checked only at the instant of sending, so they were
selected, counted, queued and shown in the list you approved — and then skipped
silently. You approved 400 and mailed 398. That is the same failure the blacklist
table was built to end, surviving in a second mechanism.

**2 · Message** — pick a message and generate a preview. Real messages, real
recipients, written to `data/preview/` as `.eml` files you can open. **A campaign
cannot be approved without this.**

The preview shows **every** message the campaign will send, each with when it
lands and whether it is approved yet — the initial message, every variant if
rotation is on, and each follow-up. It used to render step 0 alone, which meant
the follow-ups, the messages most likely to irritate someone who did not answer,
went to strangers having been read by nobody.

The message, the rotation flag, the name and the dry-run flag can all be changed
after the campaign exists. Changing the message or the rotation reopens the
preview and send-list steps, because both change what would actually go out.

Tick **Rotate through my initial messages** and the campaign alternates between
*every active initial message* — not two — one after another down the send list,
with the reply rate for each shown on the Stats page. The panel under the
checkbox lists exactly which ones will take a turn and whether each is approved,
because every one of them must be approved before the campaign can start. After
a few hundred sends that is the difference between knowing which pitch works and
guessing.

A draft that has never sent can be deleted outright. Anything that has mailed
someone is stopped instead: the send log is what keeps a company from being
contacted twice.

The greeting names the company only when the domain actually identifies one.
For an address at Gmail, Planet or another provider — 22% of this corpus — the
message simply omits it, because "I came across Gmail" is a clearer sign of a
mass mailing than no name at all.

**3 · Schedule** — emails per day, the time window, weekdays, seconds between
messages, batch size and pause, and the per-company cap. The plan comes back in
plain language: *"412 recipients · 50/day · Mon–Fri 09:00–17:00 · finishes around
Thu 25 Sep"*.

`DEFAULT_WEEKDAYS` in `.env` seeds this field and also governs when follow-ups
go out; it ships as all seven days, weekends included. If a campaign's schedule
leaves Saturday or Sunday off, the plan offers them with the finish date you
would gain — measured by planning the campaign both ways, not estimated — and a
button that applies it. Adding the weekend does not change how many *sending
days* the campaign needs; it spreads them over less calendar. It does mean the
warm-up ladder (10 → 20 → 40 → 80 → `DAILY_CAP`) advances on seven days a week
rather than five, so full volume arrives in roughly five calendar days instead
of seven. Response rates on weekend sends to company addresses tend to be lower,
which is why it is an offer rather than the only option.

The send window is one pair of times for every selected day: there is no
separate weekend window.

**4 · Review and approve** — see the numbered send list, run the readiness
check, then approve. Over 100 recipients you must type the count to confirm.

### Changing a campaign that has already started

**Pause it.** A paused campaign is not sending — the worker only ever picks up a
`running` or `queued` one — so while it is paused you can change *anything*: its
name, its message, whether it rotates, its recipients and its whole schedule.
**Pause to edit** does it in one press and takes you to the top of the four
steps.

Two things are worth knowing:

- Changing the message or the rotation needs the **send list rebuilt** before it
  takes effect. Each queued row carries the message it was built with, on
  purpose — what you approved is what goes out — so a change only reaches rows
  built afterwards. Rebuilding keeps every address already sent to and continues
  the numbering.
- **Resume is a second approval.** It runs exactly the gates approving ran: every
  message still approved, a preview still generated, the send list still current.
  If it refuses it lists the reasons at the button. That is the point — between
  pausing and resuming, the message may have become one you have not read.

A campaign that is `queued` cannot be edited, because the worker can claim it on
any tick. Pause it first; the refusal says so.

**Why it paused** is on the screen. A campaign stops itself on a bounce spike, an
SMTP auth failure, a template that will not render, or a missing schedule, and
the status strip says which. A campaign you paused yourself says so instead.

### The guard rails

| | |
|---|---|
| **Feasibility** | A schedule that cannot fit is refused with the arithmetic. 200/day at 90s needs 5h of window. |
| **Warm-up** | New accounts are capped at 10 → 20 → 40 → 80 for the first days. |
| **Hard ceiling** | 400/day, regardless of configuration. Warning above 150. |
| **No duplicates** | A Postgres partial unique index makes a second send to the same address impossible — not "the UI prevents it". |
| **One at a time** | A second partial index allows only one campaign in `running`. |
| **Dry-run gate** | No preview, no approval. |
| **Typed confirmation** | Above 100 recipients, type the count. |
| **Fresh queue** | Changing the selection, the message or the per-company cap invalidates the send list; approval refuses a stale one. Changing only the timing does not. |
| **Auto-pause** | 5 consecutive failures, a bounce rate over 20%, or an auth error pauses the campaign and sends a critical alert. |
| **Resume re-checks** | A paused campaign is editable, so resuming runs the same gates approving does. An unapproved message swapped in while paused cannot go out. |
| **Blocklist** | `noreply@`, `postmaster@`, `abuse@` and friends, plus your own address and `data/suppression.txt` — applied to follow-ups too. |
| **Suspects excluded** | Addresses the extractor could not resolve are opt-in only. |
| **Kill switch** | One button, always visible, stops everything. |

---

### Controlling a campaign by email

Reply **`pause`** or **`stop`** to the "campaign started" message and the
campaign does that within two minutes. The console is bound to loopback, so away
from the machine that email was the only thing that reached you and it was a
dead end.

Only those two, and that asymmetry is the security design rather than an
oversight. Both are fail-safe: the worst a forged command can do is stop your
mail going out. `resume`, `start` and `approve` put mail on the wire and re-run
the approval gates, so they are refused with a reason and stay in the console
where those gates live.

A command is obeyed only if the reply answers the exact message that was sent —
matched on its `Message-ID`, a random token the worker chooses and records. A
forger would have to guess it, not merely spoof a `From` header. Refusals are
recorded as events, because a command that silently does nothing looks the same
as one that never arrived, and this is used from a phone where there is nothing
else to look at.

### When a message is delivered but not recorded

Run **`docker compose exec app mailer reconcile`**. It compares your Gmail Sent
folder against the send log and reports anything that left without being
recorded — someone who would otherwise be written to a second time.

It reports only. `--apply` writes the missing rows, dated from each message's own
`Date` header, and marks those people contacted so they drop out of every future
selection.

Worth running after any ungraceful restart. Nothing inside the database can find
these: the failure rolls its transaction back atomically, so the database stays
perfectly self-consistent and simply lacks a message that was delivered. The
mailbox is the only place the truth survives.

### Reading the Stats screen

Three filters, and the heading says which are applied so a filtered screenshot
cannot be mistaken for lifetime totals:

| Filter | Answers |
|---|---|
| **Campaign** | How did *that* one do, rather than everything ever sent. |
| **Period** | Last 7, 30 or 90 days, or all time. |
| **Messages** | Initial messages against follow-ups — whether the follow-ups are earning their keep. |

Six charts, each answering a question the numbers alone do not:

| Chart | Answers |
|---|---|
| **Sending over time** | What happened each day, and how much of it bounced. |
| **Where it leaks** | Sent → delivered → replied, with what each step lost. |
| **How far through the list** | Contacted against all 9,222 — am I on pace? |
| **By template variant** | Which pitch gets answered. |
| **Are the follow-ups worth it** | Initial messages against follow-ups. |
| **By source file** | Which file produces *replies*, not just volume. |

A reply rate on a handful of sends says so underneath itself, because a rate on
nine messages is noise and showing it bare invites acting on it.

Selecting a campaign also puts its own controls above the numbers, so a bad
bounce rate can be acted on where it is read.

Every number on the screen obeys all three filters, charts included. That was not
previously true even of the period: `days` reached two of the six figures, so
`bounce_rate` divided a windowed count by a lifetime one and the daily digest
printed lifetime totals under the word "Yesterday".

---

## The extraction problem, and what was done about it

The source PDFs are scraped directory tables with no separator between cells, so
addresses arrive welded to their neighbours:

```
admi.mpt@sampleisp.tnComposants        ->  admi.mpt@sampleisp.tn
emploi-sst@samplesys.comstages          ->  emploi-sst@samplesys.com
first-last@acmetel.com.tnsampletal    ->  first-last@acmetel.com.tn
sample-edu.eusam.taylor@sample-edu.eu   ->  sam.taylor@sample-edu.eu
```

Three rules, in decreasing order of confidence:

- **Domain trimming.** A domain whose last label is a real TLD is left alone.
  One that is not gets cut at the longest known TLD prefix. Longest-first is
  load-bearing: shortest-first turns `samplesys.comstages` into `samplesys.co`.
- **Local-part trimming.** Only fires when the welded-on prefix is a domain the
  corpus produced elsewhere. Without that evidence it does nothing — a naive
  version of this rule mangled 585 good addresses, turning `john.smith` into
  `kik` because `.re` is a TLD.
- **Leading numbers.** Row numbers and phone numbers are stripped only from
  addresses that are *already invalid*, so `2m.samplemetal@gmail.com` is left
  alone.

Anything unresolvable goes to the **Triage** tab with the raw string next to our
reading of it, and is never mailed by default.

### Results on this corpus

| | before | after |
|---|---|---|
| Unique sendable addresses | 3,281 | **6,170** |
| `american companies.xls` | 0 (silent failure) | **2,115** |
| `emails-emploi.docx` | 0 (unsupported) | **579** |
| Addresses with glued-on junk | 88 | **0** |
| Read errors | invisible | **0, and reported** |

The two files contributing zero were the largest single data loss in the
original script: `.xls` was routed to `openpyxl`, which cannot read the legacy
format, and the exception was swallowed by a blanket `except`.

Some addresses are genuinely unrecoverable — several PDFs truncate the email
column at ten characters *in the source document* (`taoufik.kh`, `astunisie@`).
No extraction mode recovers those; they are marked suspect rather than guessed at.

---

## Command line

Everything in the UI is scriptable, through the same code path:

```bash
docker compose exec app mailer extract                 # rescan the corpus
docker compose exec app mailer sources                 # per-file counts
docker compose exec app mailer recipients --source "STARTUPSTECH.pdf" --local rh
docker compose exec app mailer campaign new "TN startups" --source "STARTUPSTECH.pdf"
docker compose exec app mailer campaign pick 1 --email rh@acmetel.com.tn
docker compose exec app mailer campaign schedule 1 --per-day 50 --window 09:00-17:00
docker compose exec app mailer campaign preview 1
docker compose exec app mailer campaign approve 1 --confirm 412
docker compose exec app mailer campaign clone 1 "second pass"
docker compose exec app mailer status
docker compose exec app mailer scan-inbox
docker compose exec app mailer export --out data/applications.csv
docker compose exec app mailer kill                    # stop everything
```

---

## Running it forever

`restart: unless-stopped` on both services and all state in Postgres. A restart
mid-campaign resumes at the next unsent address — guaranteed by the
`one_send_per_recipient_step` index, not by hoping.

- **Healthcheck**: `/api/health/live`, which returns 503 only for what a restart
  actually repairs — a dead worker or an unreachable database. Its staleness
  threshold is derived from the campaign's own batch pause, so a fifteen-minute
  gap between batches is not mistaken for a hang. `/api/health` is the detailed,
  always-200 view the dashboard reads.
- **Graceful shutdown**: `SIGTERM` finishes the in-flight message and commits.
- **Crash-loop guard**: more than 5 restarts in 10 minutes triggers a warning and
  a 5-minute cooldown instead of spinning.
- **Backups**: nightly `pg_dump` to `data/backups/`, 14 days retained.

Missing credentials do **not** stop the container: dry runs are meant to work
before Gmail is set up. What they stop is approving a live campaign — the
readiness check is an approval gate, and the Settings page lists whatever is
still missing.

> **`docker compose down -v` deletes the database volume**, and with it the
> record of everyone you have already contacted. Use `docker compose down`.

---

## Development

```bash
pip install -e ".[dev]"
pytest -q
ruff check app/ && mypy app/
DATABASE_URL="sqlite:///data/dev.db" python -m app.cli extract
```

SQLite is supported for local work; Postgres is what runs in Docker. The engine
is a connection-string choice — everything above `app/db/engine.py` is agnostic.

### Layout

```
app/
  extract/     readers per format, matcher, repair rules, validation
  campaigns/   selection, schedule feasibility, materialisation, lifecycle
  sending/     SMTP, templates, pacing policy, the endless worker
  inbox/       bounce and reply scanning
  notify/      WhatsApp backends behind one protocol
  api/ web/    HTTP surface and the vanilla-JS UI
  db/          models, migrations, query helpers
```

#### The console

Still vanilla — no framework, no build step, nothing from a CDN — but split into
files small enough to hold in your head:

```
app/web/
  templates/   index.html plus a partial per screen, composed by Jinja
  static/
    app.js     the entry: imports, three registrations, boot
    js/core/   $, el, api, toast, routing, actions, the event stream, health
    js/lib/    charts, which draw and know nothing about views
    js/views/  one module per screen; campaign/ has its own folder
    app.css    an @import manifest
    css/       one file per section, in cascade order
```

The page loads `app.js` as `<script type="module">`; the browser links the rest.
Nothing is bundled or minified, so what the browser runs is what is in the file.

**`core/` never imports a view.** That direction is the whole design: every view
needs `guard`, `onClick` and `show`, so a router that also named the eight view
loaders would import the modules that import it. Three small registries invert
it instead — `registerLoaders`, `registerStreamHandlers` and
`setCampaignRefresh` — all called from `app.js`, the one module that is allowed
to know every screen.

Two test files guard this and they check different things.
`tests/test_ui_inventory.py` reads the whole frontend as one string and asserts
every control and endpoint is still there. `tests/test_ui_modules.py` checks the
graph: that imports resolve, that imported names are really exported, that
nothing uses a name it forgot to import, that `core/` stays clean, and that
there are no cycles. The first cannot see a broken import — every substring
assertion passes against a page that fails to load — which is why the second
exists.

The Jinja composition uses `<% %>` and `<< >>` rather than the usual delimiters,
because the Message screen documents the email templates' own `{{ }}` and
`{% %}` syntax and the defaults would evaluate it.

---

## Deliverability

Worth more than pacing for staying out of spam folders, and all of it is already
how the templates are built: plain text with no HTML part, no tracking pixels, no
shortened links, a real subject line, the company's name in the greeting, and a
genuine opt-out line. Replying "no" marks the recipient blocked automatically —
the templates promise that, so it is enforced in code.
