# CBR Rebate Automation

Parse receipt photos into structured fields with Claude vision, queue them in a CSV,
then drive a real browser to submit 5% cash-back rebates on
`christianbookrewards.com/rebates/`.

## Pipeline

1. **Add a receipt**, either by:
   - **Folder:** drop a photo/screenshot into `inbox/`, or
   - **Email:** forward it to the dedicated receipts Gmail (see below).
2. **`ingest` / `fetch-email`** — Claude extracts Merchant / Order # / Date /
   Amount / Shipping, fuzzy-matches the merchant against `Retailers.csv`, and appends
   a row to `data/queue.csv`. Email bodies with no attachment are rendered to a PDF
   that becomes the upload proof.
3. **`submit`** — Playwright logs in, selects the rebate type
   (`5% Cash Back + Shipping` if shipping > 0, else `5% Cash Back`), fills the form,
   attaches the proof (image or PDF), and **pauses for your approval before Submit**.
4. Result + status are written back to `data/queue.csv`; the proof moves to
   `processed/`. On a successful submission, the source email is **archived** (moved
   out of the inbox into Gmail's All Mail) — read/unread marks that parsing *started*,
   archiving marks the rebate *done*.

### How `Amount` is computed
`Amount` = **out-of-pocket merchandise cost** = grand total actually charged − shipping
− tax. So discounts, gift cards, and rewards points are already reflected.
Example (Amazon): subtotal $16.35, rewards −$16.11, grand total $3.23, shipping $2.99
→ Amount = `3.23 − 2.99 = 0.24`.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium

Copy-Item config\.env.example config\.env   # then edit config\.env
```

### Getting an Anthropic API key
This is **separate** from your Claude Pro / Claude Code subscription:
1. Go to <https://console.anthropic.com> and sign in (same email is fine).
2. **Plans & Billing** → add a payment method / buy credits (usage is ~1-2¢ per receipt).
3. **Settings → API Keys → Create Key**, copy the `sk-ant-...` value.
4. Paste it into `config\.env` as `ANTHROPIC_API_KEY`.

### Email ingestion (dedicated Gmail)
One-time setup for the receipts mailbox:
1. Create a Gmail account used **only** for receipts (every message is treated as one).
2. Gmail → Settings → **Forwarding and POP/IMAP → enable IMAP**.
3. Turn on **2-Step Verification** for that account (required for the next step).
4. Google Account → Security → **App passwords** → create one; copy the 16-char code.
5. In `config\.env` set `IMAP_USER` to that address and `IMAP_PASSWORD` to the app
   password.
6. Forward receipts there: a phone photo, an order screenshot, or the order-confirmation
   email itself (body-only emails are rendered to PDF automatically).

## Usage

```powershell
python -m src.main ingest          # parse new inbox/ images -> queue.csv
python -m src.main fetch-email     # pull unread receipt emails -> queue.csv
python -m src.main review          # print the queue
python -m src.main submit --dry-run  # fill the live form + screenshot, but DON'T submit
python -m src.main submit          # fill + submit pending rows (pauses for y/N each)
python -m src.main submit --auto   # submit with no confirmation pause
python -m src.main daily           # nightly: fetch + auto-submit + email on troubles
```

## Tracking spreadsheet
On each successful submission, the app marks **"Y"** in your Google tracking sheet at
the intersection of the **merchant column** (header row 2) and the **purchase-date row**
(column A). Leave `GOOGLE_SHEET_ID` blank to disable.

One-time setup:
1. Google Cloud Console → create/select a project → enable the **Google Sheets API**.
2. Create a **Service Account**, add a **JSON key**, download it to `config/google-sa.json`.
3. **Share the spreadsheet** with the service account's `client_email` as **Editor**.
4. Set `GOOGLE_SHEET_ID` and `GOOGLE_SHEET_GID` (the `gid=` in the sheet URL) in `.env`.

Sheet updates are non-fatal: a failure is recorded in the queue `message` and flagged
in the nightly notification, but never blocks a submission.

## Nightly automation (Windows Task Scheduler)
`daily` runs the whole pipeline unattended: fetch new emails, auto-submit the
high-confidence rows (low-confidence merchants stay `needs_review` and are skipped),
and — if anything errors or needs review — email `NOTIFY_EMAIL` a summary.

- `run_nightly.ps1` is the wrapper the scheduler runs: it forces headless mode and
  appends output to `logs\nightly-<date>.log`.
- A scheduled task named **"CBR Rebate Nightly"** runs it daily at 2:00 AM. Re-create
  or change it with PowerShell, e.g.:
  ```powershell
  $action  = New-ScheduledTaskAction -Execute "powershell.exe" -Argument '-NoProfile -ExecutionPolicy Bypass -File "<repo>\run_nightly.ps1"'
  $trigger = New-ScheduledTaskTrigger -Daily -At 2:00AM
  $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -ExecutionTimeLimit (New-TimeSpan -Hours 1)
  Register-ScheduledTask -TaskName "CBR Rebate Nightly" -Action $action -Trigger $trigger -Settings $settings -Force
  ```
- The PC must be on/awake at 2 AM and the user logged on (session may be locked).
  `-StartWhenAvailable` runs it as soon as possible if a scheduled time was missed.

- Rows that match a retailer below `MATCH_THRESHOLD` are marked `needs_review`;
  fix the `merchant_matched` column and set `status` to `pending`, then `submit`.
- On success the `message` column records the portal's claim number, and the proof
  file moves to `processed/`. Screenshots of each submission land in `screenshots/`.
- `--dry-run` is the safe way to re-verify the live flow after any site change: it
  logs in and fills all three steps, then stops before the final SUBMIT.

## Notes
- The Step-2 retailer field is a typeahead that only accepts names from the portal's
  own list, so the parsed merchant must match one (hence `Retailers.csv`). The portal
  may render a slightly different label (e.g. "amazon.com" for "Amazon").
- Selectors in `src/submit_rebate.py` were verified against the live logged-in site.
  If a step ever breaks, re-run `submit --dry-run` and read the `*-error.png`
  screenshot to see where it stopped.
- A dedicated receipts inbox also collects non-receipts (e.g. Google "Security
  alert" mails); these land as `needs_review` and are never submitted.
