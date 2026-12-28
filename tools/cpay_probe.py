#!/usr/bin/env python
"""
C-Pay UAT probe (Chaperone Payments API v1.1): runs real calls against the
C-Pay sandbox and records exactly what comes back, so we know C-Pay's actual
behaviour and gaps before meeting Chaperone.

It talks to C-Pay directly (not through the gateway adapter), so the results
show C-Pay's truth, not our assumptions.

API reference: https://cpay-uat-env.chaperone.co.ls:5100/api/index.html

Setup (credentials come from the environment or hidden prompts; never logged):
    export CPAY_CLIENT_CODE=FEDHA8970
    export CPAY_MERCHANT_CODE=8970
    export CPAY_MSISDN=5xxxxxxx          # sandbox wallet that receives OTPs / USSD prompts
    # optional:
    export CPAY_REDIRECT_URL=https://...  # public URL for async status callbacks
    export CPAY_BASE_URL=https://cpay-uat-env.chaperone.co.ls:5100/api

Run (gateway folder, venv active):
    python tools/cpay_probe.py                 # all tests, interactive
    python tools/cpay_probe.py --only 1,2      # no-money tests only
    python tools/cpay_probe.py --expiry 6      # also test OTP expiry after 6 minutes

Tests that send a real payment request use M1.00 (sandbox money).
Results go to tools/cpay_probe_log.jsonl (git-ignored: it holds phone numbers).
"""
import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import sys
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import requests

BASE = os.environ.get("CPAY_BASE_URL", "https://cpay-uat-env.chaperone.co.ls:5100/api").rstrip("/")
P = {
    "health": "/health",
    "checksum": "/cpaypayments/getchecksum",
    "pay": "/cpaypayments/payment",
    "confirm": "/cpaypayments/confirm",
    "async": "/cpaypayments/paymentrequest/async/transactions",
    "status": "/cpaypayments/transaction-status",
    "list": "/cpaypayments/payment/request/transactions",
    "insurers": "/paybills/insurance/list",
    "user": "/disbursements/user-verification",
}
LOG = Path(__file__).with_name("cpay_probe_log.jsonl")
TIMEOUT = 30

CLIENT_CODE = os.environ.get("CPAY_CLIENT_CODE", "")
MERCHANT_CODE = os.environ.get("CPAY_MERCHANT_CODE", "")
MSISDN = os.environ.get("CPAY_MSISDN", "")
REDIRECT_URL = os.environ.get("CPAY_REDIRECT_URL", "")
API_KEY = os.environ.get("CPAY_API_KEY", "")
SECRET = os.environ.get("CPAY_CLIENT_SECRET", "")

# Checksum recipe; test 2 confirms or corrects it against C-Pay's own /getchecksum.
state = {"key": "secret", "encoding": "base64", "otp_in_salt": False, "otp_txn": None}


# ---------------------------------------------------------------- helpers
def now():
    return datetime.now(timezone.utc).isoformat()


def new_id():
    return "FG" + datetime.now().strftime("%m%d%H%M%S") + uuid.uuid4().hex[:6].upper()


def sign(salt, key=None, encoding=None):
    k = API_KEY if (key or state["key"]) == "api_key" else SECRET
    d = hmac.new(k.encode(), salt.encode(), hashlib.sha256)
    return base64.b64encode(d.digest()).decode() if (encoding or state["encoding"]) == "base64" else d.hexdigest()


def salt_for(ext, amount, msisdn, otp=""):
    s = ext + CLIENT_CODE + amount + msisdn
    return s + otp if (otp and state["otp_in_salt"]) else s


def txn(ext, amount="1.00", msisdn=None, otp="", bad_checksum=False, redirect=True, desc="FG UAT probe"):
    msisdn = MSISDN if msisdn is None else msisdn
    r = {
        "extTransactionId": ext,
        "clientCode": CLIENT_CODE,
        "msisdn": msisdn,
        "amount": amount,
        "shortDescription": desc[:20],
        "currency": "LSL",
        "otpMedium": "sms",
        "checksum": "AAAA" if bad_checksum else sign(salt_for(ext, amount, msisdn, otp)),
    }
    if otp:
        r["otp"] = otp
    if redirect and REDIRECT_URL:
        r["redirectUrl"] = REDIRECT_URL
    return {"transactionRequest": r}


def mask(payload):
    if not isinstance(payload, dict):
        return payload
    p = json.loads(json.dumps(payload))
    tr = p.get("transactionRequest", {})
    if tr.get("otp"):
        tr["otp"] = "***" + tr["otp"][-1:]
    return p


def write(rec):
    with LOG.open("a") as f:
        f.write(json.dumps(rec) + "\n")


def call(test, label, method, path, payload=None, params=None, auth=True):
    h = {"Content-Type": "application/json", "Accept": "application/json"}
    if auth and API_KEY:
        h["Authorization"] = API_KEY
    rec = {"at": now(), "test": test, "label": label, "method": method, "path": path,
           "params": params, "request": mask(payload)}
    started = time.monotonic()
    try:
        r = requests.request(method, BASE + path, json=payload, params=params, headers=h, timeout=TIMEOUT)
        rec["http_status"] = r.status_code
        rec["response_headers"] = {k: v for k, v in r.headers.items()
                                   if k.lower() in ("content-type", "date") or k.lower().startswith("x-")}
        try:
            rec["response"] = r.json()
        except ValueError:
            rec["response_text"] = r.text[:3000]
    except requests.Timeout:
        rec["error"] = f"timeout after {TIMEOUT}s"
    except requests.RequestException as exc:
        rec["error"] = f"{type(exc).__name__}: {exc}"
    rec["seconds"] = round(time.monotonic() - started, 2)
    write(rec)
    shown = rec.get("response", rec.get("response_text", rec.get("error")))
    shown = shown if isinstance(shown, str) else json.dumps(shown)
    print(f"   -> HTTP {rec.get('http_status', '---')} in {rec['seconds']}s: {shown[:400]}")
    return rec


def field(rec, *names):
    """Case-insensitive read of a top-level response field (C-Pay mixes casing)."""
    data = rec.get("response")
    if not isinstance(data, dict):
        return ""
    if isinstance(data.get("return"), dict):  # C-Pay often wraps the answer in "return"
        data = data["return"]
    low = {k.lower(): v for k, v in data.items()}
    for n in names:
        if n.lower() in low and low[n.lower()] not in (None, ""):
            return str(low[n.lower()])
    return ""


def observe(test, question):
    ans = input(f"   ? {question} ").strip()
    write({"at": now(), "test": test, "label": "observation", "question": question, "answer": ans})
    return ans


def pause(msg):
    input(f"   >> {msg} (press Enter) ")


# ------------------------------------------------------------------ tests
def t1():
    """Health check (no key) and an authenticated read: is the API up and is our key accepted?"""
    call(1, "health", "GET", P["health"], auth=False)
    call(1, "list transactions (auth check)", "GET", P["list"], params={"merchantCode": MERCHANT_CODE})


def t2():
    """No money moves: compare our checksum with C-Pay's /getchecksum to settle the recipe."""
    ext = new_id()
    body = txn(ext)
    rec = call(2, "getchecksum (initiate body)", "POST", P["checksum"], body)
    theirs = json.dumps(rec.get("response", rec.get("response_text", "")))
    salt = ext + CLIENT_CODE + "1.00" + MSISDN
    found = None
    for key in (["secret", "api_key"] if API_KEY else ["secret"]):
        for enc in ("base64", "hex"):
            mine = sign(salt, key, enc)
            if mine in theirs or mine.lower() in theirs.lower():
                found = (key, enc)
                break
        if found:
            break
    if found:
        state["key"], state["encoding"] = found
        print(f"   MATCH: checksum = HMAC-SHA256(client {found[0]}, salt) as {found[1]}")
    else:
        print("   NO MATCH with any recipe we tried: the log shows C-Pay's value; payment tests may fail")
    # Does the confirm checksum include the OTP?
    rec2 = call(2, "getchecksum (confirm body, otp=123456)", "POST", P["checksum"], txn(ext, otp="123456"))
    theirs2 = json.dumps(rec2.get("response", rec2.get("response_text", "")))
    with_otp = sign(salt + "123456")
    if with_otp in theirs2:
        state["otp_in_salt"] = True
    print(f"   confirm salt includes OTP: {state['otp_in_salt']}"
          + ("" if with_otp in theirs2 or sign(salt) in theirs2 else " (neither matched; check the log)"))
    write({"at": now(), "test": 2, "label": "checksum recipe", "matched": bool(found),
           "key": state["key"], "encoding": state["encoding"], "otp_in_salt": state["otp_in_salt"]})


def t3():
    """Wrong checksum on a real payment request: must be refused, with no OTP sent."""
    call(3, "initiate with bad checksum", "POST", P["pay"], txn(new_id(), bad_checksum=True))
    observe(3, "Did an OTP SMS arrive? (y/n)")


def t4():
    """OTP payment, M1.00: initiate, wrong OTP, correct OTP, replay, status, re-used reference."""
    ext = new_id()
    rec = call(4, "initiate OTP payment", "POST", P["pay"], txn(ext))
    observe(4, "Did an OTP SMS arrive? After roughly how many seconds?")
    call(4, "confirm with WRONG otp 000000", "POST", P["confirm"], txn(ext, otp="000000"))
    otp = getpass.getpass("   Enter the real OTP from the phone (hidden): ").strip()
    rec = call(4, "confirm with correct otp", "POST", P["confirm"], txn(ext, otp=otp))
    state["otp_txn"] = ext
    observe(4, "Was the wallet debited M1.00? Any receipt SMS? (describe)")
    call(4, "REPLAY the same confirm", "POST", P["confirm"], txn(ext, otp=otp))
    observe(4, "After the replay, was the wallet debited AGAIN? (y/n)")
    call(4, "status of the paid transaction", "GET", P["status"],
         params={"requestReference": ext, "dateTime": date.today().isoformat()})
    call(4, "initiate RE-USING the paid reference", "POST", P["pay"], txn(ext))
    observe(4, "Did a new OTP arrive for the re-used reference? (y/n)")


def poll(test, ext, seconds=300):
    seen = None
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        rec = call(test, "poll status", "GET", P["status"],
                   params={"requestReference": ext, "dateTime": date.today().isoformat()})
        st = field(rec, "paymentRequestStatus").lower()
        if st != seen:
            print(f"   status now: {st or '(none)'}")
            seen = st
        if st in ("processed", "denied", "canceled", "cancelled", "expired", "reversed", "failed"):
            return st
        time.sleep(5)
    return seen


def t5():
    """USSD push (the Hollard flow): approve one request, decline another; status via polling."""
    print("   No redirectUrl set: results are read by polling." if not REDIRECT_URL
          else f"   Callbacks go to {REDIRECT_URL}")
    ext = new_id()
    call(5, "async push request (to APPROVE)", "POST", P["async"], txn(ext, desc="FG push approve"))
    observe(5, "Did a USSD prompt pop up on the phone? After how many seconds? What did it say?")
    pause("Approve the payment on the phone now")
    final = poll(5, ext)
    observe(5, f"Final status was '{final}'. Was the wallet debited M1.00? (y/n)")

    ext2 = new_id()
    call(5, "async push request (to DECLINE)", "POST", P["async"], txn(ext2, desc="FG push decline"))
    pause("Decline / cancel this one on the phone")
    final2 = poll(5, ext2)
    observe(5, f"Final status was '{final2}'. Any SMS to the customer? (describe)")


def t6():
    """Unknown references and formats: status of a made-up reference; phone number formats."""
    call(6, "status of unknown reference", "GET", P["status"], params={"requestReference": "FG_DOES_NOT_EXIST"})
    digits = "".join(c for c in MSISDN if c.isdigit())
    local = digits[-8:]
    for label, m in (("8-digit local", local), ("266 prefix", "266" + local), ("+266 prefix", "+266" + local)):
        if m != MSISDN:
            call(6, f"initiate with MSISDN {label}", "POST", P["pay"], txn(new_id(), msisdn=m))
    observe(6, "How many OTP SMSes arrived during this test?")


def t7():
    """Amount validation: zero, negative, no decimals."""
    call(7, "amount 0.00", "POST", P["pay"], txn(new_id(), amount="0.00"))
    call(7, "amount -1.00", "POST", P["pay"], txn(new_id(), amount="-1.00"))
    call(7, "amount '1' (no decimals)", "POST", P["pay"], txn(new_id(), amount="1"))
    observe(7, "How many OTP SMSes arrived during this test?")


def t8():
    """Read-only: insurer list (is LNIG-Hollard there?), wallet-holder check, recent transactions."""
    rec = call(8, "insurance providers", "GET", P["insurers"])
    text = json.dumps(rec.get("response", rec.get("response_text", ""))).lower()
    for name in ("hollard", "lnig", "lesotho national"):
        if name in text:
            print(f"   >>> '{name}' appears in C-Pay's insurer list")
    call(8, "wallet holder check", "GET", P["user"], params={"phoneNumber": MSISDN})
    call(8, "recent transactions", "GET", P["list"],
         params={"merchantCode": MERCHANT_CODE, "orderBy": "dateDesc", "pageSize": 10})


def t9(minutes):
    """OTP expiry: initiate, wait, then confirm (C-Pay documents HTTP 425 for an expired code)."""
    ext = new_id()
    call(9, "initiate for expiry test", "POST", P["pay"], txn(ext))
    otp = getpass.getpass("   Enter this OTP (hidden); the script will then wait: ").strip()
    print(f"   waiting {minutes} min ...")
    time.sleep(minutes * 60)
    call(9, f"confirm after {minutes} min", "POST", P["confirm"], txn(ext, otp=otp))


TESTS = {1: t1, 2: t2, 3: t3, 4: t4, 5: t5, 6: t6, 7: t7, 8: t8}


def main():
    global SECRET, API_KEY
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated test numbers, e.g. 1,2")
    ap.add_argument("--expiry", type=int, default=0, help="also run the OTP expiry test after N minutes")
    ap.add_argument("--status", help="only check the status of these references (comma-separated)")
    args = ap.parse_args()

    if args.status:
        if not API_KEY:
            API_KEY = getpass.getpass("C-Pay API key (hidden): ").strip()
        for ref in args.status.split(","):
            rec = call(0, "status check", "GET", P["status"], params={"requestReference": ref.strip()})
            print(f"   {ref}: status={field(rec, 'paymentRequestStatus') or '-'} "
                  f"reason={field(rec, 'reasonCode') or '-'} desc={field(rec, 'description') or '-'}")
        return

    missing = [n for n, v in (("CPAY_CLIENT_CODE", CLIENT_CODE), ("CPAY_MERCHANT_CODE", MERCHANT_CODE),
                              ("CPAY_MSISDN", MSISDN)) if not v]
    if missing:
        sys.exit("Set these first: " + ", ".join(missing))
    if not API_KEY:
        API_KEY = getpass.getpass("C-Pay API key (hidden): ").strip()
    if not SECRET:
        SECRET = getpass.getpass("C-Pay client secret (hidden): ").strip()

    chosen = [int(x) for x in args.only.split(",")] if args.only else list(TESTS)
    if any(n > 2 for n in chosen) and 2 not in chosen:
        chosen = [2] + chosen  # payment tests need the checksum recipe
    write({"at": now(), "label": "run start", "base": BASE, "tests": chosen,
           "redirect_url_set": bool(REDIRECT_URL)})
    print(f"C-Pay probe against {BASE}\nLogging to {LOG}\n")
    for n in chosen:
        fn = TESTS[n]
        print(f"[{n}] {fn.__doc__.strip()}")
        try:
            fn()
        except KeyboardInterrupt:
            print("   skipped")
        print()
    if args.expiry:
        print(f"[9] {t9.__doc__.strip()}")
        t9(args.expiry)
    write({"at": now(), "label": "run end", **{k: v for k, v in state.items() if k != "otp_txn"}})
    print(f"Done. Tell Claude the log is ready: {LOG.name}")


if __name__ == "__main__":
    main()
