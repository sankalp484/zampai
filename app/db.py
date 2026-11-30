import csv, json, os, sqlite3, threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "invoices.db")
DATA = os.path.join(ROOT, "data")
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS purchase_orders(po_number TEXT PRIMARY KEY, vendor TEXT, amount REAL, description TEXT);
CREATE TABLE IF NOT EXISTS vendors(name TEXT PRIMARY KEY, aliases TEXT, country TEXT);
CREATE TABLE IF NOT EXISTS invoices(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, vendor TEXT, invoice_number TEXT, invoice_date TEXT,
  total REAL, po_number TEXT, decision TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT, file_path TEXT, status TEXT, decision TEXT,
  summary TEXT, reasons TEXT, vendor TEXT, invoice_number TEXT, total REAL, po_number TEXT,
  extractor TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, finished_at TEXT, extracted TEXT, vendor_email TEXT);
CREATE TABLE IF NOT EXISTS run_stages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, seq INTEGER, name TEXT, status TEXT, detail TEXT,
  output TEXT, started_at REAL, duration_ms INTEGER);
CREATE INDEX IF NOT EXISTS ix_inv_vendor ON invoices(vendor);
CREATE INDEX IF NOT EXISTS ix_inv_po ON invoices(po_number, decision);
CREATE INDEX IF NOT EXISTS ix_stage_run ON run_stages(run_id, seq);
CREATE INDEX IF NOT EXISTS ix_runs_created ON runs(id DESC);
"""


def conn():
    c = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


def q(sql, args=(), one=False):
    with _lock:
        c = conn()
        try:
            cur = c.execute(sql, args)
            rows = cur.fetchall()
            c.commit()
            return (rows[0] if rows else None) if one else rows
        finally:
            c.close()


def ex(sql, args=()):
    with _lock:
        c = conn()
        try:
            cur = c.execute(sql, args)
            c.commit()
            return cur.lastrowid
        finally:
            c.close()


def init(reset=False):
    with _lock:
        c = conn()
        if reset:
            for t in ("purchase_orders", "vendors", "invoices", "runs", "run_stages"):
                c.execute(f"DROP TABLE IF EXISTS {t}")
        c.execute("PRAGMA journal_mode=WAL")   # readers (dashboard polling) never block the writer
        c.executescript(SCHEMA)
        # a run still 'queued'/'running' at boot was killed mid-flight by a restart - never leave it spinning forever
        c.execute("""UPDATE runs SET status='done', decision='NEEDS_REVIEW', finished_at=CURRENT_TIMESTAMP,
                     summary='Processing was interrupted by a server restart. Re-run this invoice.' WHERE status IN ('queued','running')""")
        if c.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] == 0:
            with open(os.path.join(DATA, "purchase_orders.csv"), newline="") as f:
                for r in csv.DictReader(f):
                    c.execute("INSERT INTO purchase_orders VALUES(?,?,?,?)", (r["po_number"], r["vendor"], float(r["amount"]), r["description"]))
            for v in json.load(open(os.path.join(DATA, "vendors.json"))):
                c.execute("INSERT INTO vendors VALUES(?,?,?)", (v["name"], json.dumps(v["aliases"]), v["country"]))
            for h in json.load(open(os.path.join(DATA, "history.json"))):
                c.execute("INSERT INTO invoices(vendor,invoice_number,invoice_date,total,po_number,decision,source) VALUES(?,?,?,?,?,?,?)",
                          (h["vendor"], h["invoice_number"], h["invoice_date"], h["total"], h["po_number"], h["decision"], "history"))
        c.commit()
        c.close()
