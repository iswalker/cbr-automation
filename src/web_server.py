"""HTTP upload server: POST a receipt image → parse → queue → (optional) submit."""
from __future__ import annotations

import shutil
import threading
from datetime import datetime
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request

from . import config, pipeline, queue_store
from .parse_receipt import parse_image
from .submit_rebate import RebateInput, submit

app = Flask(__name__)
_LOCK = threading.Lock()

_HTML = """<!doctype html>
<html>
<head>
  <title>CBR Receipt Upload</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    body{font-family:sans-serif;max-width:560px;margin:2em auto;padding:0 1em}
    h1{font-size:1.4em}
    input[type=file]{margin:.8em 0;display:block}
    label.check{display:flex;align-items:center;gap:.5em;margin:.6em 0}
    button{padding:.5em 1.6em;font-size:1em;cursor:pointer;margin-top:.8em}
    .note{color:#666;font-size:.83em;margin:.3em 0 0 1.6em}
    #out{margin-top:1.4em;padding:1em;border:1px solid #ccc;border-radius:4px;
         white-space:pre-wrap;font-family:monospace;font-size:.88em;display:none}
  </style>
</head>
<body>
<h1>CBR Receipt Upload</h1>
<form id="f" enctype="multipart/form-data">
  <label><b>Receipt photo</b></label>
  <input type="file" name="file" accept="image/*" capture="environment" required>
  <label class="check">
    <input type="checkbox" name="auto_submit" value="1">
    Auto-submit to CBR portal after parsing
  </label>
  <p class="note">Unchecked → adds to queue for <code>python -m src.main submit</code> later.</p>
  <button type="submit">Upload &amp; Process</button>
</form>
<div id="out"></div>
<script>
document.getElementById('f').addEventListener('submit', async e => {
  e.preventDefault();
  const out = document.getElementById('out');
  out.style.display = 'block';
  out.textContent = 'Processing…';
  const r = await fetch('/upload', {method:'POST', body: new FormData(e.target)});
  const j = await r.json();
  out.textContent = JSON.stringify(j, null, 2);
});
</script>
</body>
</html>"""


@app.get("/")
def index():
    return render_template_string(_HTML)


@app.post("/upload")
def upload():
    config.ensure_dirs()
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="No file provided"), 400
    suffix = Path(f.filename).suffix.lower() or ".jpg"
    if suffix not in config.IMAGE_EXTS:
        return jsonify(error=f"Unsupported file type: {suffix!r}"), 400

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = config.INBOX_DIR / f"{ts}-chat{suffix}"

    with _LOCK:
        f.save(str(dest))
        if queue_store.already_queued(dest):
            dest.unlink(missing_ok=True)
            return jsonify(error="Already queued"), 409

    try:
        parsed = parse_image(dest)
    except Exception as exc:
        dest.unlink(missing_ok=True)
        return jsonify(error=f"Parse failed: {exc}"), 500

    row = pipeline.enqueue(dest, parsed, source="chat")
    result = {
        "queue_id": row["id"],
        "status": row["status"],
        "merchant": row["merchant_matched"] or row["merchant_raw"],
        "match_score": int(float(row["match_score"])),
        "purchase_date": row["purchase_date"],
        "amount": row["amount"],
        "shipping": row["shipping"],
        "rebate_type": row["rebate_type"],
    }
    if row["status"] != "pending":
        result["note"] = "Low merchant match — edit merchant_matched in queue.csv then set status→pending"

    auto = bool(request.form.get("auto_submit"))
    if auto and row["status"] == "pending":
        merchant = row["merchant_matched"] or row["merchant_raw"]
        data = RebateInput(
            merchant=merchant,
            order_number=row["order_number"],
            purchase_date=row["purchase_date"],
            amount=float(row["amount"] or 0),
            shipping=float(row["shipping"] or 0),
            rebate_type=row["rebate_type"],
            image_path=dest,
        )
        ok, msg = submit(data, review=False, dry_run=False)
        if ok:
            shutil.move(str(dest), str(config.PROCESSED_DIR / dest.name))
            queue_store.update_status(row["id"], "submitted", msg, submitted=True)
        else:
            queue_store.update_status(row["id"], "error", msg)
        result["submit_ok"] = ok
        result["submit_message"] = msg

    return jsonify(result)


def run(host: str = "0.0.0.0", port: int = 5000) -> None:
    app.run(host=host, port=port, threaded=False)
