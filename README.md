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
   `processed/`.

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
python -m src.main ingest        # parse new inbox/ images -> queue.csv
python -m src.main fetch-email   # pull unread receipt emails -> queue.csv
python -m src.main review        # print the queue
python -m src.main submit        # fill + submit pending rows (pauses before submit)
```

- Rows that match a retailer below `MATCH_THRESHOLD` are marked `needs_review`;
  fix the `merchant_matched` column and set `status` to `pending`, then `submit`.
- `submit --auto` skips the confirmation pause (only once parsing/selectors are proven).

## Notes / TODO
- The portal is login-only, so a few Playwright selectors in
  `src/submit_rebate.py` (marked `# VERIFY:`) should be confirmed on the first
  headed run and adjusted if a step fails.
- Phase 2: email ingestion (IMAP poller dropping attachments into `inbox/`).
