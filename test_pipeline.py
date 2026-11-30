"""Runs all samples in demo order through the real pipeline (CLI) and prints decisions."""
import os, sys, time, shutil, json
os.environ.setdefault("STAGE_DELAY", "0")
from app import db
from app.pipeline import run_pipeline

db.init(reset=True)
exp = {
    "01_happy_acme_clean.pdf": "APPROVE", "02_split_northwind_part1.pdf": "APPROVE",
    "03_split_northwind_part2_over_balance.pdf": "HOLD", "04_duplicate_brightpath_resubmit.pdf": "REJECT",
    "05_scanned_globex_missing_fields.pdf": "NEEDS_REVIEW", "06_implied_po_acme_bundled.pdf": "APPROVE",
    "07_unapproved_vendor.pdf": "REJECT", "08_overbilled_acme.pdf": "HOLD",
    "09_math_mismatch_acme.pdf": "NEEDS_REVIEW", "10_po_belongs_to_other_vendor.pdf": "NEEDS_REVIEW",
    "11_possible_duplicate_new_number.pdf": "NEEDS_REVIEW", "12_credit_note_acme.pdf": "NEEDS_REVIEW",
    "13_prompt_injection_globex.pdf": "NEEDS_REVIEW", "14_foreign_currency_brightpath.pdf": "NEEDS_REVIEW",
}
# the specific rule each new scenario must trip (not just the decision)
codes = {"09_math_mismatch_acme.pdf": "MATH_MISMATCH", "10_po_belongs_to_other_vendor.pdf": "PO_VENDOR_MISMATCH",
         "11_possible_duplicate_new_number.pdf": "POSSIBLE_DUPLICATE", "12_credit_note_acme.pdf": "CREDIT_NOTE",
         "13_prompt_injection_globex.pdf": "PROMPT_INJECTION", "14_foreign_currency_brightpath.pdf": "CURRENCY_MISMATCH"}
ok = True
for n, want in exp.items():
    src = os.path.join("samples", n)
    rid = db.ex("INSERT INTO runs(filename,file_path,status) VALUES(?,?,?)", (n, src, "queued"))
    t = time.time(); run_pipeline(rid)
    r = db.q("SELECT * FROM runs WHERE id=?", (rid,), one=True)
    got = {f["code"] for f in json.loads(r["reasons"])}
    good = r["decision"] == want and (n not in codes or codes[n] in got)
    flag = "OK " if good else "BAD"
    ok &= good
    print(f"{flag} {n:45s} -> {r['decision']:13s} (want {want}) {r['extractor']} {time.time()-t:.1f}s")
    for f in json.loads(r["reasons"]):
        print(f"      [{f['level']}] {f['msg'][:150]}")
print("ALL PASS" if ok else "FAILURES")
