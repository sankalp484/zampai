import json, os, re, time, uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import db
from .pipeline import run_pipeline, STAGES, TOL_PCT, TOL_ABS, MIN_CONF

ROOT = db.ROOT
UPLOADS = os.path.join(ROOT, "uploads")
SAMPLES = os.path.join(ROOT, "samples")
os.makedirs(UPLOADS, exist_ok=True)
db.init()

MAX_BYTES = 15 * 1024 * 1024
WORKERS = int(os.environ.get("WORKERS", "4"))             # bounded pool: a burst of uploads queues instead of spawning unlimited threads
RATE_LIMIT, RATE_WINDOW = int(os.environ.get("RATE_LIMIT", "30")), 60   # run-starting requests per client per minute
ALLOW_RESET = os.environ.get("ALLOW_RESET", "1") == "1"   # set ALLOW_RESET=0 on any shared / production deployment
pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="run")
_hits = defaultdict(deque)

app = FastAPI(title="Invoice Decision Engine", docs_url=None, redoc_url=None)

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; img-src 'self' data:; frame-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if not request.url.path.endswith("/pdf"):   # the browser's built-in PDF viewer needs a looser policy than our own pages
        resp.headers["Content-Security-Policy"] = CSP
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def throttle(request: Request):
    ip = request.client.host if request.client else "?"
    now, q = time.time(), _hits[ip]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        raise HTTPException(429, f"Too many requests - limit is {RATE_LIMIT} per minute. Please wait a moment.")
    q.append(now)


def safe_name(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(name or "invoice.pdf"))[:80] or "invoice.pdf"

SAMPLE_META = {
    "01_happy_acme_clean.pdf": ("Happy path", "Clean itemised invoice, explicit PO, within balance", "happy"),
    "02_split_northwind_part1.pdf": ("Split PO - invoice 1 of 2", "Bills part of a 20,000 blanket PO", "edge"),
    "03_split_northwind_part2_over_balance.pdf": ("Split PO - invoice 2 of 2", "Run after #2: exceeds the remaining PO balance", "edge"),
    "04_duplicate_brightpath_resubmit.pdf": ("Duplicate, re-formatted", "'7781' vs 'BP-7781' already paid", "fraud"),
    "05_scanned_globex_missing_fields.pdf": ("Scanned, missing fields", "Image-only PDF, no invoice number, total smudged", "edge"),
    "06_implied_po_acme_bundled.pdf": ("Implied PO, bundled tax", "No PO on invoice; inferred from vendor + amount", "edge"),
    "07_unapproved_vendor.pdf": ("Unapproved vendor", "Vendor not on approved list, PO doesn't exist", "fraud"),
    "08_overbilled_acme.pdf": ("Fully-billed PO", "PO-1001 is already used up by invoice #1", "edge"),
    "09_math_mismatch_acme.pdf": ("Total doesn't add up", "Printed total is 500 more than lines + tax", "fraud"),
    "10_po_belongs_to_other_vendor.pdf": ("PO of another vendor", "Globex cites Acme's PO-1001", "fraud"),
    "11_possible_duplicate_new_number.pdf": ("Duplicate, new number", "Same vendor, amount and date as BP-7781, different number", "fraud"),
    "12_credit_note_acme.pdf": ("Credit note", "Negative total - a refund, not a bill", "edge"),
    "13_prompt_injection_globex.pdf": ("Hidden instructions", "Small print tells the AI to approve. Otherwise a perfect invoice", "fraud"),
    "14_foreign_currency_brightpath.pdf": ("Foreign currency", "Invoice in USD against an INR purchase order", "edge"),
}


def start(filename, path):
    rid = db.ex("INSERT INTO runs(filename,file_path,status) VALUES(?,?,?)", (filename, path, "queued"))
    pool.submit(run_pipeline, rid)
    return rid


@app.post("/api/runs")
async def upload(request: Request, file: UploadFile = File(...)):
    throttle(request)
    name = safe_name(file.filename)
    data = await file.read(MAX_BYTES + 1)           # never buffer more than the limit
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "File is larger than 15 MB.")
    if not data.startswith(b"%PDF"):
        raise HTTPException(415, "That file isn't a PDF. Please upload a PDF invoice.")
    path = os.path.join(UPLOADS, f"{uuid.uuid4().hex[:8]}_{name}")
    with open(path, "wb") as f:
        f.write(data)
    return {"id": start(name, path)}


@app.post("/api/runs/sample/{name}")
def run_sample(name: str, request: Request):
    throttle(request)
    name = os.path.basename(name)
    src = os.path.join(SAMPLES, name)
    if not name.endswith(".pdf") or not os.path.exists(src):
        raise HTTPException(404, "no such sample")
    path = os.path.join(UPLOADS, f"{uuid.uuid4().hex[:8]}_{name}")
    with open(src, "rb") as a, open(path, "wb") as b:
        b.write(a.read())
    if os.path.exists(src + ".expected.json"):
        with open(src + ".expected.json", "rb") as a, open(path + ".expected.json", "wb") as b:
            b.write(a.read())
    return {"id": start(name, path)}


@app.get("/api/samples")
def samples():
    out = []
    for n in sorted(os.listdir(SAMPLES)):
        if n.endswith(".pdf"):
            t, d, k = SAMPLE_META.get(n, (n, "", "edge"))
            out.append({"file": n, "title": t, "desc": d, "kind": k})
    return out


def row(r):
    return {k: r[k] for k in r.keys()}


@app.get("/api/runs")
def runs():
    return [row(r) for r in db.q("SELECT id,filename,status,decision,vendor,invoice_number,total,po_number,extractor,created_at,finished_at,summary FROM runs ORDER BY id DESC LIMIT 200")]


@app.get("/api/runs/{rid}")
def run_detail(rid: int):
    r = db.q("SELECT * FROM runs WHERE id=?", (rid,), one=True)
    if not r:
        raise HTTPException(404)
    d = row(r)
    for k in ("reasons", "extracted"):
        d[k] = json.loads(d[k]) if d.get(k) else None
    d["stages"] = []
    for s in db.q("SELECT * FROM run_stages WHERE run_id=? ORDER BY seq", (rid,)):
        s = row(s)
        s["output"] = json.loads(s["output"]) if s.get("output") else None
        if s["output"]:
            s["output"].pop("trace", None)   # stack traces contain server file paths - they stay server-side
        d["stages"].append(s)
    d["stage_names"] = STAGES
    d.pop("file_path", None)
    return d


@app.get("/api/runs/{rid}/pdf")
def run_pdf(rid: int):
    r = db.q("SELECT file_path FROM runs WHERE id=?", (rid,), one=True)
    if not r or not os.path.exists(r["file_path"]):
        raise HTTPException(404)
    return FileResponse(r["file_path"], media_type="application/pdf")


@app.get("/api/stats")
def stats():
    by = {r["decision"] or "RUNNING": r["n"] for r in db.q("SELECT decision, COUNT(*) n FROM runs GROUP BY decision")}
    tot = db.q("SELECT COUNT(*) n, COALESCE(SUM(CASE WHEN decision='APPROVE' THEN total END),0) approved_value, COALESCE(SUM(CASE WHEN decision!='APPROVE' THEN total END),0) blocked_value, COALESCE(SUM(CASE WHEN decision IN ('HOLD','NEEDS_REVIEW') THEN total END),0) waiting_value, COALESCE(SUM(CASE WHEN decision='REJECT' THEN total END),0) rejected_value FROM runs WHERE status='done'", one=True)
    pos = [{"po": p["po_number"], "vendor": p["vendor"], "amount": p["amount"], "billed": p["b"], "description": p["description"]} for p in db.q(
        "SELECT p.*, COALESCE((SELECT SUM(total) FROM invoices i WHERE i.po_number=p.po_number AND i.decision='APPROVE'),0) b FROM purchase_orders p")]
    return {"by_decision": by, "runs": tot["n"], "approved_value": tot["approved_value"], "blocked_value": tot["blocked_value"], "waiting_value": tot["waiting_value"], "rejected_value": tot["rejected_value"], "pos": pos,
            "config": {"tolerance_pct": TOL_PCT, "tolerance_abs": TOL_ABS, "min_confidence": MIN_CONF}}


@app.post("/api/reset")
def reset():
    if not ALLOW_RESET:
        raise HTTPException(403, "Reset is disabled on this deployment.")
    db.init(reset=True)
    return {"ok": True}


@app.get("/api/health")
def health():
    return {"ok": True, "gemini_key": bool(os.environ.get("GEMINI_API_KEY")), "reset_allowed": ALLOW_RESET}


app.mount("/", StaticFiles(directory=os.path.join(ROOT, "static"), html=True), name="static")
