# damia-timesheet-bot

Assisted weekly timesheet workflow for contractors using the Damia timesheet portal.

**Hard invariants (never violated):** the tool **never sends an email** and **never clicks Submit**. It fills drafts, screenshots, drafts the approval email, watches for the reply, renders the approval proof, and attaches it — every outward step that commits anything is left to you.

## Architecture

Hexagonal. `core/` owns domain models + port (interface) definitions and is adapter-agnostic; adapters under `adapters/` depend on `core/`. Swapping a subsystem (different portal, Gmail instead of Outlook, another country's holidays) means writing one new adapter.

```
damia_timesheet_bot/
  core/      models, ports, config, paths, weekplan, decide (circuit-breaker),
             classify (reply heuristic), tracking, hydrate
  adapters/
    timesheet/   Damia driver (Playwright over CDP)
    email/       Outlook COM (draft + watch + proof render)
    holidays/    gov.uk bank holidays
    leave/       config.yml leave ledger
    state/       CSV portal cache + JSON submission overlay
    render.py    HTML -> PNG (headless Chromium) for the proof
  tui/         Textual front end (reads view.json)
spikes/        recon + a tracked selector health-check (run if the portal looks reskinned)
```

The **portal is the source of truth**; `cache/` is disposable and rebuilt by `hydrate`. `config.yml` is the one precious file you edit. `submissions.json` (email-side state, the tracking-ids we issued) lives at the data root, outside `cache/`. `proofs/` holds the request screenshots and approval-proof PNGs (precious — the agency pays against them).

---

## One-time setup (per machine, e.g. your work PC)

### 1. Install

```powershell
# from the repo root
uv venv
uv sync
uv run playwright install chromium   # OPTIONAL fallback — proof rendering normally uses your
                                     # running Chrome over CDP (skip if the download is blocked)
```

> **Behind a corporate proxy?** If `uv sync` fails with TLS/certificate errors, allow the
> package hosts explicitly (see [Corporate network](#corporate-network-ssl-interception)):
> ```powershell
> uv sync --allow-insecure-host github.com --allow-insecure-host pypi.org --allow-insecure-host files.pythonhosted.org
> ```

### 2. Launch Chrome with the remote-debugging port

> ⚠️ **Chrome 136+ silently ignores `--remote-debugging-port` with the default user-data-dir.** Use the dedicated profile the script creates; you log in to Damia once and the cookie persists.

```powershell
.\scripts\launch-chrome.ps1            # normal launch
.\scripts\launch-chrome.ps1 -KillExisting   # if a stale Chrome is holding the port
```

**First time:** log in to Damia in the launched window and open your timesheet tab.

### 3. Classic Outlook (for the email side)

The email subsystem talks to **classic Outlook via COM** (new Outlook has no COM). Open classic Outlook signed in to the mailbox you send from — on the work PC that's your work Exchange account.

### 4. Create + edit your config

```powershell
uv run damia-bot init        # creates %LOCALAPPDATA%\damia-timesheet-bot\ + a config.yml template
```

(Any command scaffolds the config on first run, but `init` does just that and prints the path.) Then edit it:

```yaml
name: Stephen James
day_rate: 500
currency: GBP
week_start: sunday

# Approval emails go here — set your REAL manager(s) on the work PC.
approver_emails:
  - first.manager@yourcompany.com
  - second.manager@yourcompany.com

# Personal days off (bank holidays are detected automatically from gov.uk — list only leave).
# Single day:   - {date: 2026-08-25, type: annual}
# Range (incl): - {start: 2026-12-24, end: 2026-12-31, type: annual}
leave: []

# How a reply counts as approval. Conservative: a reply is APPROVED only if (after stripping
# quoted history) it is <= max_words AND contains a keyword. Thanks and
# greetings ("Merry Christmas") don't count as words. Anything longer -> manual.
approval:
  keywords: [approved, approve, approval, ok, okay, yes, agreed, confirmed, fine]
  max_words: 2
  # Extra courtesies to ignore (they never approve by themselves). If a reply is flagged because
  # of one, add it here and restart `poll`: the week is re-read and moves on.
  ignore_phrases: ["see you monday", "happy diwali"]
```

---

## The weekly loop

Run from the repo root with Chrome (CDP) + classic Outlook open. `--week` accepts any date in the target week and **defaults to the week you've just finished**: normally the previous one, so a bare command does the right thing on Monday (see [finishing a week early](#finishing-a-week-early) for the exception). Pass `--week <date>` for any other week. (Damia's "current period" is the week *about to start*; you submit the one that just ended.)

| # | Command | What it does |
|---|---------|--------------|
| 1 | `uv run damia-bot hydrate` | Walk the portal back to the contract start and build `cache/` (CSV + PDFs + approval JPEGs) + `view.json`. **Run this first on a new machine.** Later runs stop at the last settled week (Approved with its PDF archived); `--full` forces the whole walk, e.g. if an old week was changed on the portal. |
| 2 | `uv run damia-bot plan --week <date>` | Read-only preview: the planned week (leave + bank holidays) and the circuit-breaker decision. No portal/Outlook writes. |
| 3 | `uv run damia-bot draft --week <date>` | Fill the week (Save draft), screenshot the **whole portal page**, and create the **Outlook draft** with the screenshot embedded + a `[TS:…]` subject. Records the submission. **Never sends.** |
| — | *You* review the draft in Outlook and **send it**. | |
| 4 | `uv run damia-bot watch` | For each in-flight week, find the reply by `[TS:…]`, classify it. Clean "Approved" → render the **proof PNG** + mark APPROVED. A query → `needs_attention`. |
| 5 | `uv run damia-bot attach-proof --week <date>` | Upload the approval proof to the Damia **Attachments** panel and click **Save draft**. **Never Submits.** |
| — | *You* do the final **Submit** to the agency. | |

Helpers: `damia-bot status` (state board — see below), `damia-bot view` (print `view.json`), `damia-bot tui` (state board, below), `damia-bot fill-draft` (fill + Save draft only, no email), `damia-bot render-test` (verify proof rendering).

Most write commands take `--dry-run` (decide/preview, change nothing) — use it first when in doubt.

### State board (`status` / `tui`)

The bot is **passive**: it reconciles the portal cache + your email submissions into one derived state per week — `DRAFTED_IN_OUTLOOK → SENT_FOR_APPROVAL → MGR_APPROVED → ATTACHED → SUBMITTED → DAMIA_APPROVED` (plus `NO_RESPONSE`, `MGR_QUERY`, `DAMIA_REJECTED`). It never sends and never submits — it just tells you where each week stands.

- `uv run damia-bot status` — prints the board + the focus week's timeline (and refreshes `view.json`).
- `uv run damia-bot tui` — the same as a live dashboard with three tabs: **Now** (focus week: state + event timeline), **History** (every week + state), **Money** (revenue — **hidden by default**; press `m` to reveal). `r` refreshes, `q` quits.

State is derived from the cache + submissions, so after `hydrate`/`draft`/`watch`/`attach-proof` it updates automatically. Agency-side state (`SUBMITTED`/`DAMIA_APPROVED`) comes from the portal, so re-run `hydrate` to pick up the agency's decision.

### Your work-PC run, step by step

1. **Init + set the approver:** `uv run damia-bot init`, then edit `config.yml` → `name` + `approver_emails` (your actual manager).
2. **Hydrate:** `uv run damia-bot hydrate` — builds the cache from the portal.
3. **Draft:** `uv run damia-bot draft --week <date>` → open Outlook Drafts, check it, **send**.
4. **After your manager replies:** `uv run damia-bot watch` → generates the proof and flips the week to APPROVED. (Check the proof under `…\damia-timesheet-bot\proofs\`.)
5. **Attach:** `uv run damia-bot attach-proof --week <date>` → proof attached + draft saved.
6. **Submit** the timesheet to the agency yourself.

### Finishing a week early

If the rest of the week is off (leave in `config.yml`, bank holidays, or both), the week is ready the day after your last worked day; there is no need to wait for Monday. Add the leave, **restart `poll`** (it reads the config once, at startup), and it fills the remaining days with 0 and drafts the approval email with a sentence saying why it is early:

```yaml
leave:
  - {start: 2026-12-24, end: 2026-12-31, type: annual}
```

By hand it is just `damia-bot draft`. Check first with `damia-bot plan`. The email names the type of leave but never your `note:`.

### Re-doing or removing a draft

- Regenerate a week already in flight: `damia-bot draft --week <date> --force` (deletes the stale Outlook draft and re-creates it).
- To fully remove a test draft, delete it in Outlook Drafts. To reset a week's bot state, delete its entry from `submissions.json`.

---

## Corporate network (SSL interception)

The **only** outbound internet call the tool makes is fetching UK bank holidays from `gov.uk` (everything else goes through your already-authenticated browser or local Outlook COM). Behind a corporate proxy that intercepts TLS with a private root CA, that call fails — so the tool **falls back to a bundled bank-holidays snapshot** (it prints a warning) and drafting still works. For live gov.uk data, point requests at your corporate root CA before running:

```powershell
$env:REQUESTS_CA_BUNDLE = "C:\path\to\corporate-root-ca.pem"
```

**Installing dependencies** (`uv sync`) can also hit the same TLS interception. Allow the
package hosts explicitly:

```powershell
uv sync --allow-insecure-host github.com --allow-insecure-host pypi.org --allow-insecure-host files.pythonhosted.org
```

(Equivalently, set `UV_INSECURE_HOST="github.com pypi.org files.pythonhosted.org"` so you don't repeat the flags.)

**Proof rendering needs no Chromium download.** `watch` renders the approval-proof PNG through your *already-running* Chrome over CDP, so the (often-blocked) `playwright install chromium` step is optional. Verify rendering works on this machine — with Chrome launched via `launch-chrome.ps1` — using:

```powershell
uv run damia-bot render-test
```

## If the portal looks reskinned

Damia changes its markup periodically (it did on 2026-06-13). If a command fails on a selector, run the **health-check** first — it reports which of the driver's selectors still resolve, so the repair target is obvious:

```powershell
uv run python -m spikes.selector_health
```

All selectors are centralised as `SEL_*` / `FMT_*` constants at the top of `adapters/timesheet/damia_playwright.py` — that's the repair surface.

---

## Roadmap

*(Held until the basic loop is proven end-to-end against a real manager reply.)*

- **Outlook-calendar leave** adapter (swap-in behind the existing `LeaveProvider` port): read holiday blocks straight from the Outlook calendar — e.g. a 2-week block makes those weeks 0-day, so the bot knows it must **not** draft or submit hours over that period. Removes the need to hand-maintain the `leave:` ledger.
- **TUI privacy + status dashboard — DONE (passive).** Three tabs (Now / History / Money), money hidden by default (`m` to reveal), live state board. See [State board](#state-board-status--tui).
- **Passive state engine — DONE.** `WeekState` + `status`/`tui` derive where each week stands from the cache + submissions.
- **Active `--bot` mode (next) — prepare/watch/alert only, never the outward sends.** The two outward actions stay **permanently human-gated**: the bot must **never email the manager** and **never Submit to the agency** — an accidental extra day (e.g. a Saturday) must be caught by a human before it reaches the boss. The active bot would *poll* on a timer (detect the send → `SENT_FOR_APPROVAL`, watch for the reply, flag `NO_RESPONSE` after N hours, render+attach on approval) and surface alerts in the TUI — but stop dead at the send and the Submit.
- **Delta hydration:** re-sweep status every run but reuse cached artifacts for settled weeks (`--full` to force a full rebuild).
