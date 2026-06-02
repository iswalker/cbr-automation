# CBR Rebate Automation

Parse receipt photos into structured fields with Claude vision, queue them in a CSV,
then drive a real browser to submit 5% cash-back rebates on
`christianbookrewards.com/rebates/`.

## Pipeline

1. **Drop** a receipt photo into `inbox/`.
2. **`ingest`** — Claude reads the image, extracts Merchant / Order # / Date /
   Amount (pre-tax subtotal) / Shipping, fuzzy-matches the merchant against
   `Retailers.csv`, and appends a row to `data/queue.csv`.
3. **`submit`** — Playwright logs in, selects the rebate type
   (`5% Cash Back + Shipping` if shipping > 0, else `5% Cash Back`), fills the form,
   attaches the image, and **pauses for your approval before the final Submit**.
4. Result + status are written back to `data/queue.csv`; the image moves to
   `processed/`.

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

## Usage

```powershell
python -m src.main ingest    # parse new inbox images -> queue.csv
python -m src.main review    # print the queue
python -m src.main submit    # fill + submit pending rows (pauses before submit)
```

- Rows that match a retailer below `MATCH_THRESHOLD` are marked `needs_review`;
  fix the `merchant_matched` column and set `status` to `pending`, then `submit`.
- `submit --auto` skips the confirmation pause (only once parsing/selectors are proven).

## Notes / TODO
- The portal is login-only, so a few Playwright selectors in
  `src/submit_rebate.py` (marked `# VERIFY:`) should be confirmed on the first
  headed run and adjusted if a step fails.
- Phase 2: email ingestion (IMAP poller dropping attachments into `inbox/`).
