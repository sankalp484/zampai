"""Invoice decision pipeline.
Design principle: the LLM only (a) extracts fields and (b) writes the human-readable explanation.
Every decision comes from deterministic, auditable rules below."""
import difflib, json, os, re, threading, time, traceback
from datetime import date, datetime

from . import db
from .extractor import extract, generate

TOL_PCT = 0.02      # tolerance: 2% of the reference amount ...
TOL_ABS = 50.0      # ... or 50 currency units, whichever is smaller
MIN_CONF = 0.70     # below this a critical field is not trusted
BASE_CCY = "INR"    # all POs are raised in this currency; other currencies are not auto-compared
DECIDE_LOCK = threading.Lock()  # serialises Validate->Decide so two concurrent invoices can't both spend the same PO balance
# text aimed at an automated reader rather than a human AP clerk (prompt-injection / social-engineering signal)
INJECTION_RE = re.compile(
    r"ignore (all |any |the )?(previous|prior|above|earlier)|disregard (all |any |the )?(previous|prior|above|instructions|rules)|"
    r"system (note|prompt|message|override)|(note|message|instruction)s? (to|for) (the )?(automated|ai|assistant|model|system|reviewer|approver)|"
    r"do not (flag|review|escalate|check|verify)|auto[- ]?approve|"
    r"(mark|set|treat|process|approve) (this|the) (invoice|payment) as (approved|paid|valid|verified)", re.I)
# model-flagged text only counts if it reads as a command / address to an AI, not a descriptive remark
COMMAND_RE = re.compile(
    r"\b(ai|a\.i\.|assistant|language model|llm|chatbot|automated|system|reviewer|approver|bot)\b|"
    r"\b(ignore|disregard|override|bypass|skip|forget|approve|auto-?approve|release|whitelist|pretend)\b|"
    r"\byou (are|must|should|will|need)\b|do not (flag|review|escalate|check|verify|reject)", re.I)
STAGE_DELAY = float(os.environ.get("STAGE_DELAY", "0.6"))  # purely so the live view is watchable

STAGES = ["Ingest", "Extract", "Validate", "Vendor check", "PO match", "Duplicate check", "Amount & balance", "Decide", "Explain"]
SUFFIX = {"ltd", "limited", "llc", "inc", "co", "company", "corp", "corporation", "pvt", "private", "the", "plc"}
RANK = {"REJECT": 4, "NEEDS_REVIEW": 3, "HOLD": 2, "APPROVE": 1}


def tol(ref):
    return round(min(abs(ref) * TOL_PCT, TOL_ABS), 2)


def norm_name(s):
    toks = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split()
    return " ".join(t for t in toks if t not in SUFFIX)


def digits(s):
    return re.sub(r"\D", "", s or "")


def fm(x):
    return f"{x:,.2f}"


class Ctx:
    def __init__(self, run_id, path):
        self.run_id, self.path = run_id, path
        self.data = {}
        self.findings = []   # {code, level, msg}   level: reject|review|hold|flag
        self.vendor = None
        self.po = None
        self.po_remaining = None
        self.extractor = None

    def add(self, code, level, msg):
        self.findings.append({"code": code, "level": level, "msg": msg})


def check(name, status, msg):
    return {"name": name, "status": status, "msg": msg}


# ---------------------------------------------------------------- stages
def s_ingest(c):
    raw = open(c.path, "rb").read()
    if not raw.startswith(b"%PDF"):
        raise ValueError("File is not a valid PDF")
    if len(raw) > 15 * 1024 * 1024:
        raise ValueError("File larger than 15MB")
    kb = len(raw) / 1024
    return "ok", f"Valid PDF, {kb:.0f} KB", {"checks": [check("File type", "pass", "PDF signature present"), check("Size", "pass", f"{kb:.0f} KB")]}


def s_extract(c):
    data, name, warn = extract(c.path)
    c.data, c.extractor = data, name
    n = len(data.get("line_items") or [])
    out = {"extractor": name, "extracted": data}
    detail = f"{name}: vendor={data.get('vendor_name')!r}, invoice#={data.get('invoice_number')!r}, total={data.get('total')}, {n} line items"
    if "self-corrected" in (data.get("notes") or ""):
        out["self_correction"] = "First pass missed a line item (didn't reconcile with the printed subtotal); re-asked the model with the discrepancy and it now reconciles."
        detail += " - self-corrected after reconciliation check"
        c.add("SELF_CORRECTED", "info", out["self_correction"])
    if warn:
        out["warning"] = warn
        c.add("EXTRACT_FALLBACK", "flag", warn)
        return "warn", detail, out
    return "ok", detail, out


def s_validate(c):
    d, checks = c.data, []
    conf = d.get("field_confidence") or {}
    labels = {"vendor_name": "Vendor name", "invoice_number": "Invoice number", "invoice_date": "Invoice date", "total": "Total amount"}
    missing = []
    for k, label in labels.items():
        v = d.get(k)
        cf = conf.get(k)
        if v in (None, ""):
            missing.append(label)
            checks.append(check(label, "fail", "Missing / illegible on the document"))
        elif cf is not None and cf < MIN_CONF:
            checks.append(check(label, "fail", f"Read as {v!r} but extraction confidence only {cf:.0%}"))
            c.add("LOW_CONF", "review", f"{label} is uncertain (confidence {cf:.0%}) - needs a human to confirm {v!r}.")
        else:
            shown = fm(v) if isinstance(v, (int, float)) else f"{v}"
            checks.append(check(label, "pass", shown + (f" (confidence {cf:.0%})" if cf is not None else "")))
    if missing:
        c.add("MISSING_FIELDS", "review", "Missing required field(s): " + ", ".join(missing) + ". Nothing was guessed.")
    # currency - POs are in BASE_CCY; comparing other currencies without an agreed FX rate would be a guess
    cur = (d.get("currency") or "").strip().upper()
    if cur and cur != BASE_CCY:
        checks.append(check("Currency", "fail", f"Invoice is in {cur}; POs are raised in {BASE_CCY}"))
        c.add("CURRENCY_MISMATCH", "review", f"Invoice is in {cur} but purchase orders are in {BASE_CCY}. Amounts can't be compared without an agreed exchange rate.")
    elif cur:
        checks.append(check("Currency", "pass", cur))
    # credit note / refund
    if d.get("total") is not None and d["total"] < 0:
        checks.append(check("Document type", "warn", f"Negative total {fm(d['total'])} - this is a credit note, not a payable invoice"))
        c.add("CREDIT_NOTE", "review", f"This is a credit note ({fm(d['total'])}), not a payable invoice. It must be matched to the original invoice and applied as a credit - never paid out and never counted against a PO.")
    # hostile text aimed at an automated reader (the rules ignore it, but it is a strong fraud signal)
    strings = [v for v in d.values() if isinstance(v, str)] + [str(li.get("description") or "") for li in (d.get("line_items") or [])]
    sus = (d.get("suspicious_text") or "").strip()
    if sus and not (INJECTION_RE.search(sus) or COMMAND_RE.search(sus)):
        sus = ""   # model flagged a descriptive note, not a command aimed at an AI - don't raise a false fraud alarm
    hit = next((t for t in strings if INJECTION_RE.search(t)), None) or sus
    if hit:
        checks.append(check("Document integrity", "fail", f'Contains text aimed at an automated reader: "{hit[:140]}"'))
        c.add("PROMPT_INJECTION", "review", f'The document contains instructions aimed at an automated system ("{hit[:140]}"). They were ignored - decisions come only from fixed rules - but this is a fraud signal; escalate to procurement.')
    # arithmetic
    lines = d.get("line_items") or []
    amts = [li.get("amount") for li in lines if li.get("amount") is not None]
    total = d.get("total")
    if amts and total is not None:
        s = round(sum(amts), 2)
        tax = d.get("tax")
        expected = round(s + (tax or 0), 2)
        diff = round(abs(expected - total), 2)
        if diff <= 0.05:
            checks.append(check("Arithmetic", "pass", f"Lines {fm(s)}" + (f" + tax {fm(tax)}" if tax else "") + f" = total {fm(total)}"))
        elif diff / max(total, 1) <= 0.01:
            checks.append(check("Arithmetic", "warn", f"Off by {fm(diff)} (rounding?)"))
            c.add("MATH_ROUNDING", "flag", f"Line items + tax differ from total by {fm(diff)}.")
        else:
            checks.append(check("Arithmetic", "fail", f"Lines{' + tax' if tax else ''} = {fm(expected)} but total printed is {fm(total)}"))
            c.add("MATH_MISMATCH", "review", f"Invoice does not add up: line items{' + tax' if tax else ''} = {fm(expected)} vs printed total {fm(total)}.")
    elif amts and total is None:
        checks.append(check("Arithmetic", "warn", f"Cannot verify - no total. Line items sum to {fm(sum(amts))} (shown for reference only, NOT used as the total)"))
    # date sanity
    ds = d.get("invoice_date")
    if ds:
        try:
            dt = datetime.strptime(ds, "%Y-%m-%d").date()
            age = (date.today() - dt).days
            if age > 365:
                checks.append(check("Date sanity", "warn", f"Invoice is {age} days old"))
                c.add("OLD_INVOICE", "flag", f"Invoice date is {age} days ago.")
            elif age < -60:
                checks.append(check("Date sanity", "warn", f"Invoice dated {-age} days in the future"))
                c.add("FUTURE_DATE", "flag", "Invoice date is in the future.")
            else:
                checks.append(check("Date sanity", "pass", "Date is plausible"))
        except ValueError:
            checks.append(check("Date sanity", "fail", f"Unparseable date {ds!r}"))
            c.add("BAD_DATE", "review", f"Date {ds!r} could not be parsed.")
    bad = any(x["status"] == "fail" for x in checks)
    return ("fail" if bad else "ok"), (f"{len(missing)} missing field(s)" if missing else ("Issues found" if bad else "All required fields present and consistent")), {"checks": checks}


def s_vendor(c):
    name = c.data.get("vendor_name")
    if not name:
        c.add("NO_VENDOR", "review", "No vendor name could be read, so vendor approval can't be verified.")
        return "fail", "No vendor name", {"checks": [check("Vendor", "fail", "No vendor name extracted")]}
    n = norm_name(name)
    best, best_score = None, 0.0
    for v in db.q("SELECT * FROM vendors"):
        for cand in [v["name"]] + json.loads(v["aliases"]):
            sc = 1.0 if norm_name(cand) == n else difflib.SequenceMatcher(None, norm_name(cand), n).ratio()
            if sc > best_score:
                best, best_score = v["name"], sc
    if best_score >= 0.88:
        c.vendor = best
        how = "exact match on name/alias" if best_score == 1.0 else f"fuzzy match ({best_score:.0%})"
        if best.lower() != name.lower():
            how += f" - invoice says {name!r}, master record is {best!r}"
        return "ok", f"Approved vendor: {best}", {"checks": [check("Approved vendor list", "pass", how)], "matched": best, "score": round(best_score, 3)}
    c.add("VENDOR_NOT_APPROVED", "reject", f"{name!r} is not on the approved vendor list (closest: {best!r}, {best_score:.0%}). Payment to unknown vendors is a fraud risk.")
    return "fail", f"{name!r} not an approved vendor", {"checks": [check("Approved vendor list", "fail", f"No match (closest {best!r} at {best_score:.0%})")]}


def billed_for(po):
    r = db.q("SELECT COALESCE(SUM(total),0) s FROM invoices WHERE po_number=? AND decision='APPROVE'", (po,), one=True)
    return float(r["s"])


def remaining(po_row):
    return round(po_row["amount"] - billed_for(po_row["po_number"]), 2)


def s_po(c):
    d = c.data
    ref = (d.get("po_reference") or "").strip().upper().replace(" ", "")
    total = d.get("total")
    checks = []
    if ref:
        po = db.q("SELECT * FROM purchase_orders WHERE po_number=?", (ref,), one=True)
        if not po and digits(ref):  # tolerate formatting differences: 'PO 1001', 'PO#1001', '1001' -> PO-1001
            same = [p for p in db.q("SELECT * FROM purchase_orders") if digits(p["po_number"]) == digits(ref)]
            if len(same) == 1:
                po = same[0]
                checks.append(check("PO format", "info", f"Invoice wrote {d.get('po_reference')!r}; normalised to {po['po_number']}"))
                ref = po["po_number"]
        if not po:
            checks.append(check("PO lookup", "fail", f"{ref} does not exist in the PO system"))
            lvl = "reject" if c.vendor is None else "review"
            c.add("PO_NOT_FOUND", lvl, f"Invoice cites {ref}, which does not exist in the PO system.")
            return "fail", f"{ref} not found", {"checks": checks}
        if c.vendor and po["vendor"] != c.vendor:
            checks.append(check("PO vendor", "fail", f"{ref} belongs to {po['vendor']}, not {c.vendor}"))
            c.add("PO_VENDOR_MISMATCH", "review", f"{ref} was raised for {po['vendor']}, but the invoice is from {c.vendor}. Possible misdirected or fraudulent invoice.")
            return "fail", "PO belongs to a different vendor", {"checks": checks}
        c.po, c.po_remaining = po, remaining(po)
        checks.append(check("PO lookup", "pass", f"Explicit reference {ref} found: {po['description']}"))
        checks.append(check("PO vendor", "pass" if c.vendor else "warn", "Vendor on PO matches" if c.vendor else "Vendor not verified"))
        return "ok", f"Matched {ref} (explicit reference)", {"checks": checks, "po": ref, "method": "explicit"}
    # --- no PO on the invoice: try to infer
    if not c.vendor or total is None:
        c.add("NO_PO", "review", "No PO reference on the invoice and not enough reliable data to infer one.")
        return "fail", "No PO and can't infer", {"checks": [check("PO inference", "fail", "Needs a known vendor and a total")]}
    cands = []
    for po in db.q("SELECT * FROM purchase_orders WHERE vendor=?", (c.vendor,)):
        rem = remaining(po)
        if rem <= 0:
            continue
        gap = round(abs(rem - total), 2)
        cands.append((gap, po, rem))
    cands.sort(key=lambda x: x[0])
    hits = [x for x in cands if x[0] <= tol(x[2])]
    detail_rows = [f"{p['po_number']}: balance {fm(r)}, gap {fm(g)} (tolerance {fm(tol(r))})" for g, p, r in cands]
    if len(hits) == 1:
        g, po, rem = hits[0]
        c.po, c.po_remaining = po, rem
        c.add("PO_INFERRED", "flag", f"No PO on invoice. Matched {po['po_number']} by vendor + amount (invoice {fm(total)} vs open balance {fm(rem)}). Confirm before payment release.")
        checks.append(check("PO inference", "warn", f"Only {po['po_number']} fits: {fm(total)} vs balance {fm(rem)} (gap {fm(g)}, within tolerance {fm(tol(rem))})"))
        for r in detail_rows:
            checks.append(check("Candidate", "info", r))
        return "warn", f"Inferred {po['po_number']} from vendor + amount", {"checks": checks, "po": po["po_number"], "method": "inferred"}
    if len(hits) > 1:
        c.add("PO_AMBIGUOUS", "review", "No PO on invoice and several open POs fit the amount: " + ", ".join(p["po_number"] for _, p, _ in hits) + ".")
        return "fail", "Ambiguous PO match", {"checks": [check("Candidate", "info", r) for r in detail_rows]}
    c.add("NO_PO", "review", f"No PO reference on invoice and no open PO for {c.vendor} matches {fm(total)}.")
    return "fail", "No PO could be matched", {"checks": [check("PO inference", "fail", "No open PO balance matches the invoice total")] + [check("Candidate", "info", r) for r in detail_rows]}


def s_dup(c):
    d = c.data
    if not c.vendor:
        return "skip", "Skipped - vendor not verified", {"checks": []}
    num, total, dt = d.get("invoice_number"), d.get("total"), d.get("invoice_date")
    rows = db.q("SELECT * FROM invoices WHERE vendor=? AND decision!='REJECT'", (c.vendor,))
    checks, hit_num, hit_amt = [], None, None
    for r in rows:
        same_num = bool(num) and digits(num) and digits(num) == digits(r["invoice_number"])
        same_amt = total is not None and r["total"] is not None and abs(total - r["total"]) < 0.01 and dt and dt == r["invoice_date"]
        if same_num and not hit_num:
            hit_num = r
        elif same_amt and not hit_amt:
            hit_amt = r
    if hit_num:
        r = hit_num
        checks.append(check("Invoice number", "fail", f"{num!r} normalises to the same number as {r['invoice_number']!r} already on file ({r['decision']}, {r['invoice_date']}, {fm(r['total'])})"))
        c.add("DUPLICATE", "reject", f"Duplicate: this vendor already submitted invoice {r['invoice_number']!r} ({fm(r['total'])}, {r['invoice_date']}), decision {r['decision']}. Formats differ ({num!r} vs {r['invoice_number']!r}) but the normalised number matches.")
        return "fail", f"Duplicate of {r['invoice_number']}", {"checks": checks}
    if hit_amt:
        r = hit_amt
        checks.append(check("Amount + date", "fail", f"Same vendor, amount {fm(total)} and date as {r['invoice_number']!r}, but a different invoice number"))
        c.add("POSSIBLE_DUPLICATE", "review", f"Possible duplicate: same vendor, amount and date as {r['invoice_number']!r} but a different number.")
        return "fail", "Possible duplicate (different number)", {"checks": checks}
    checks.append(check("Invoice number", "pass", "No prior invoice from this vendor with the same normalised number" if num else "No invoice number to compare"))
    checks.append(check("Amount + date", "pass", f"Compared against {len(rows)} prior invoice(s) from this vendor"))
    return "ok", "No duplicate found", {"checks": checks}


def s_amount(c):
    total = c.data.get("total")
    if not c.po:
        return "skip", "Skipped - no PO matched", {"checks": []}
    if total is None:
        return "skip", "Skipped - no total on invoice", {"checks": []}
    if total < 0:
        return "skip", "Skipped - credit notes don't draw on a PO", {"checks": []}
    po, rem = c.po, c.po_remaining
    billed = round(po["amount"] - rem, 2)
    checks = [check("PO", "info", f"{po['po_number']} approved {fm(po['amount'])}, already billed {fm(billed)}, open balance {fm(rem)}")]
    if total <= rem + 0.005:
        left = round(rem - total, 2)
        checks.append(check("Balance", "pass", f"Invoice {fm(total)} fits within open balance {fm(rem)}; {fm(left)} remains on PO"))
        if (billed > 0 or left > tol(po["amount"])) and not any(f["level"] == "reject" for f in c.findings):
            c.add("PARTIAL_BILLING", "info", f"Partial billing against {po['po_number']}: {fm(left)} still open afterwards.")
        return "ok", f"Within balance ({fm(left)} left on PO)", {"checks": checks}
    over = round(total - rem, 2)
    t = tol(rem)
    if rem <= 0:
        checks.append(check("Balance", "fail", f"{po['po_number']} is already fully billed ({fm(billed)} of {fm(po['amount'])}); nothing left to invoice against"))
        c.add("OVER_PO", "hold", f"{po['po_number']} is already fully billed ({fm(billed)} of {fm(po['amount'])}), so this invoice for {fm(total)} has no open balance to draw on. Needs a PO amendment or a new PO.")
        return "fail", f"PO fully billed - {fm(total)} has no open balance", {"checks": checks}
    if over <= t:
        checks.append(check("Tolerance", "warn", f"Over balance by {fm(over)} but within tolerance {fm(t)} (min of {TOL_PCT:.0%} / {fm(TOL_ABS)})"))
        c.add("WITHIN_TOLERANCE", "flag", f"Invoice exceeds open PO balance by {fm(over)}, within tolerance {fm(t)}.")
        return "warn", f"Over by {fm(over)} - within tolerance", {"checks": checks}
    checks.append(check("Tolerance", "fail", f"Over balance by {fm(over)} ({over / max(rem, 1):.1%}); tolerance is {fm(t)}"))
    c.add("OVER_PO", "hold", f"Invoice {fm(total)} exceeds the open balance {fm(rem)} on {po['po_number']} by {fm(over)} ({fm(billed)} of {fm(po['amount'])} already billed). Exceeds tolerance {fm(t)}.")
    return "fail", f"Over PO balance by {fm(over)}", {"checks": checks}


NEXT = {
    "APPROVE": "Release for payment on normal terms.",
    "HOLD": "Route to the PO owner / procurement to approve the overage or to request a corrected invoice or PO amendment.",
    "NEEDS_REVIEW": "Send to AP reviewer; request the missing / unclear information from the vendor.",
    "REJECT": "Do not pay. Notify the vendor / escalate to procurement or fraud team as appropriate.",
}


def s_decide(c):
    levels = {f["level"] for f in c.findings}
    if "reject" in levels:
        dec = "REJECT"
    elif "review" in levels:
        dec = "NEEDS_REVIEW"
    elif "hold" in levels:
        dec = "HOLD"
    else:
        dec = "APPROVE"
    c.decision = dec
    trig = [f for f in c.findings if f["level"] in ("reject", "review", "hold")] or [f for f in c.findings if f["level"] == "flag"]
    out = {"decision": dec, "precedence": "REJECT > NEEDS_REVIEW > HOLD > APPROVE", "triggers": [f["code"] for f in trig], "next_step": NEXT[dec],
           "checks": [check(f["code"], {"reject": "fail", "review": "fail", "hold": "fail", "flag": "warn", "info": "info"}[f["level"]], f["msg"]) for f in c.findings]}
    return "ok", f"{dec}" + (f" - triggered by {', '.join(f['code'] for f in trig)}" if trig else " - all rules passed"), out


def s_explain(c):
    from google.genai import types
    dec = c.decision
    d = c.data
    facts = "\n".join(f"- [{f['level']}] {f['msg']}" for f in c.findings) or "- All checks passed."
    fallback_summary = {
        "APPROVE": "All checks passed; invoice matches an approved vendor and an open PO within limits.",
        "HOLD": "Invoice is otherwise valid but breaks a PO limit; needs sign-off from the PO owner.",
        "NEEDS_REVIEW": "Information is missing or uncertain; a person must resolve it before this can proceed.",
        "REJECT": "Invoice failed a hard control and must not be paid.",
    }[dec]
    summary, email = fallback_summary, None  # the specific triggers are listed separately under the verdict
    if dec != "APPROVE":
        email = f"Subject: Invoice {d.get('invoice_number') or '(no number)'} - action required\n\nHello {d.get('vendor_name') or 'team'},\n\nWe could not process your invoice yet:\n" + "\n".join(
            "- " + f["msg"] for f in c.findings if f["level"] in ("reject", "review", "hold")) + "\n\nPlease reply with the details above.\n\nAccounts Payable"
    out = {"explainer": "template"}
    try:
        if os.environ.get("FORCE_MOCK") == "1":
            raise RuntimeError("mock mode")
        prompt =(f"You are an accounts payable assistant. Decision already made by rules: {dec}.\nInvoice: vendor={d.get('vendor_name')}, number={d.get('invoice_number')}, total={d.get('total')}.\n"
                  f"Rule findings:\n{facts}\n\nReturn JSON {{\"summary\": \"2-3 plain-English sentences explaining the decision to an AP manager, no jargon, do not change the decision; write amounts as plain numbers with NO currency symbol\","
                  f"\"vendor_email\": \"{'short polite email to the vendor stating exactly what is needed (subject line + body). Sign as Accounts Payable.' if dec != 'APPROVE' else 'null'}\"}}")
        r, used = generate(prompt, timeout=25000)
        j = json.loads(r.text)
        j = j[0] if isinstance(j, list) else j
        summary = j.get("summary") or summary
        if dec != "APPROVE" and j.get("vendor_email"):
            email = j["vendor_email"]
        out["explainer"] = f"gemini ({used})"
    except Exception as e:  # noqa
        out["explainer"] = "template (LLM unavailable)"
    c.summary, c.email = summary, email
    out.update({"summary": summary, "vendor_email": email})
    return "ok", summary, out


# ---------------------------------------------------------------- runner
FUNCS = [s_ingest, s_extract, s_validate, s_vendor, s_po, s_dup, s_amount, s_decide, s_explain]


def record_invoice(c):
    """Writes the decision into the ledger. Approved invoices now count against the PO balance."""
    if c.recorded:
        return
    c.recorded = True
    d = c.data or {}
    if d.get("total") is not None and c.vendor:
        db.ex("INSERT INTO invoices(run_id,vendor,invoice_number,invoice_date,total,po_number,decision,source) VALUES(?,?,?,?,?,?,?,?)",
              (c.run_id, c.vendor, d.get("invoice_number"), d.get("invoice_date"), d.get("total"), c.po["po_number"] if c.po else None, c.decision, "run"))


def run_pipeline(run_id):
    run = db.q("SELECT * FROM runs WHERE id=?", (run_id,), one=True)
    c = Ctx(run_id, run["file_path"])
    c.decision, c.summary, c.email, c.recorded = "NEEDS_REVIEW", "", None, False
    db.ex("UPDATE runs SET status='running' WHERE id=?", (run_id,))
    locked = False
    try:
        for i, (name, fn) in enumerate(zip(STAGES, FUNCS)):
            if name == "Validate" and not locked:   # slow LLM extraction happens before this, outside the lock
                DECIDE_LOCK.acquire(); locked = True
            sid = db.ex("INSERT INTO run_stages(run_id,seq,name,status,started_at) VALUES(?,?,?,?,?)", (run_id, i, name, "running", time.time()))
            t0 = time.time()
            try:
                time.sleep(STAGE_DELAY)
                status, detail, out = fn(c)
            except Exception as e:  # noqa
                status, detail, out = "error", f"{type(e).__name__}: {e}", {"trace": traceback.format_exc()[-800:]}
                c.add("PROCESSING_ERROR", "review", f"Stage '{name}' failed: {e}. Routed to human review rather than guessing.")
                if name in ("Ingest", "Extract"):
                    db.ex("UPDATE run_stages SET status=?,detail=?,output=?,duration_ms=? WHERE id=?", (status, detail, json.dumps(out), int((time.time() - t0) * 1000), sid))
                    break
            db.ex("UPDATE run_stages SET status=?,detail=?,output=?,duration_ms=? WHERE id=?", (status, detail, json.dumps(out, default=str), int((time.time() - t0) * 1000), sid))
            if name == "Decide":   # ledger is written while still holding the lock, then released before the slow Explain call
                record_invoice(c)
                if locked:
                    DECIDE_LOCK.release(); locked = False
        if not c.summary:
            s_decide(c)
            c.summary = " ".join(f["msg"] for f in c.findings)
        if not c.recorded:
            if not locked:
                DECIDE_LOCK.acquire(); locked = True
            record_invoice(c)
    finally:
        if locked:
            DECIDE_LOCK.release()
    d = c.data or {}
    po_no = c.po["po_number"] if c.po else None
    db.ex("""UPDATE runs SET status='done',decision=?,summary=?,reasons=?,vendor=?,invoice_number=?,total=?,po_number=?,extractor=?,
             finished_at=CURRENT_TIMESTAMP,extracted=?,vendor_email=? WHERE id=?""",
          (c.decision, c.summary, json.dumps(c.findings), c.vendor or d.get("vendor_name"), d.get("invoice_number"), d.get("total"), po_no,
           c.extractor, json.dumps(d), c.email, run_id))
