"""Race-condition test: two invoices hit the same PO at the same instant (12,600 + 8,400 against a 20,000 PO).
Without serialisation both read a 20,000 balance and both get approved = 21,000 paid on a 20,000 PO.
Correct behaviour: exactly one is approved and the other is held, in either order."""
import os, threading
os.environ.setdefault("STAGE_DELAY", "0.05")
os.environ.setdefault("FORCE_MOCK", "1")
from app import db
from app.pipeline import run_pipeline

db.init(reset=True)
ids = []
for n in ("02_split_northwind_part1.pdf", "03_split_northwind_part2_over_balance.pdf"):
    src = os.path.join("samples", n)
    ids.append(db.ex("INSERT INTO runs(filename,file_path,status) VALUES(?,?,?)", (n, src, "queued")))
ts = [threading.Thread(target=run_pipeline, args=(i,)) for i in ids]
[t.start() for t in ts]; [t.join() for t in ts]
rows = [db.q("SELECT filename,decision,total FROM runs WHERE id=?", (i,), one=True) for i in ids]
for r in rows:
    print(f"{r['decision']:13s} {r['total']:>10,.2f}  {r['filename']}")
approved = sum(r["total"] for r in rows if r["decision"] == "APPROVE")
ok = approved <= 20000 and sum(r["decision"] == "APPROVE" for r in rows) == 1
print(f"approved total {approved:,.2f} of 20,000.00 ->", "PASS (no overspend)" if ok else "FAIL (PO overspent)")
raise SystemExit(0 if ok else 1)
