import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg.types.json import Jsonb
from starlette.concurrency import run_in_threadpool

from agent import build_agent

load_dotenv()
AMOUNT = 149900
KEY = os.getenv("RAZORPAY_KEY_ID", "")
SIM_ONLY = os.getenv("SIMULATION_ONLY", "").lower() == "true"
wake = threading.Event()
CAUSES = ("card_declined", "insufficient_funds", "payment_timed_out",
          "bank_technical_error", "payment_cancelled")


def validate():
    if KEY and not re.fullmatch("rzp_test_[a-zA-Z0-9]+", KEY):
        raise RuntimeError("Only Razorpay Test Mode keys are allowed")
    if not SIM_ONLY and not all((KEY, os.getenv("RAZORPAY_KEY_SECRET"), os.getenv("RAZORPAY_WEBHOOK_SECRET"))):
        raise RuntimeError("Provide test credentials or set SIMULATION_ONLY=true")


def db():
    return psycopg.connect(os.environ["DATABASE_URL"], prepare_threshold=None, connect_timeout=8)


def initialize():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS cases (
            id text PRIMARY KEY, owner text NOT NULL, data jsonb NOT NULL,
            created timestamptz DEFAULT now())""")
        c.execute("CREATE INDEX IF NOT EXISTS visitors ON cases(owner,created DESC)")
        c.execute("""CREATE TABLE IF NOT EXISTS events (
            eid text PRIMARY KEY, oid text REFERENCES cases(id), payment text UNIQUE,
            task text, cause text, due timestamptz DEFAULT now(), created timestamptz DEFAULT now())""")


def gateway(path, payload=None):
    r = httpx.request("GET" if payload is None else "POST",
        "https://api.razorpay.com/v1/" + path, json=payload, timeout=7,
        auth=(KEY, os.environ["RAZORPAY_KEY_SECRET"]))
    r.raise_for_status()
    return r.json()


def note(case, text):
    case["timeline"].append([datetime.now(timezone.utc).isoformat(), text])


def save(c, case):
    c.execute("UPDATE cases SET data=%s WHERE id=%s", (Jsonb(case), case["id"]))


def locked(c, oid):
    row = c.execute("SELECT data FROM cases WHERE id=%s FOR UPDATE", (oid,)).fetchone()
    return row[0] if row else None


def create(owner, simulation):
    ref = secrets.token_hex(12)
    oid = "sim_" + ref if simulation else gateway("orders", {
        "amount": AMOUNT, "currency": "INR", "receipt": ref})["id"]
    case = dict(id=oid, simulated=simulation, paid=False, attempts=0, messages=[],
                timeline=[], link=None, url=None, last=None)
    note(case, "Simulation started" if simulation else "Razorpay test order created")
    with db() as c:
        c.execute("INSERT INTO cases(id,owner,data) VALUES(%s,%s,%s)", (oid, owner, Jsonb(case)))
    return oid


def ingest(eid, kind, obj, simulation=False, midway=False):
    failure = kind == "payment.failed"
    via_link = kind == "payment_link.paid"
    oid = obj.get("order_id" if failure else "reference_id" if via_link else "id")
    if not isinstance(oid, str):
        return "unrelated"
    with db() as c:
        case = locked(c, oid)
        if not case or simulation != case["simulated"]:
            return "unrelated"
        if not failure and (obj.get("status") != "paid" or obj.get("currency") != "INR"
                or obj.get("amount_paid") != AMOUNT or (via_link and obj.get("id") != case["link"])):
            return "mismatch"
        payment = obj["id"] if failure else None
        if failure and (not isinstance(payment, str) or not payment):
            raise ValueError
        if not c.execute("INSERT INTO events(eid,oid,payment) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                         (eid, oid, payment)).rowcount:
            if simulation:
                note(case, "Duplicate webhook ignored · " + eid)
                save(c, case)
            return "duplicate"
        task = cause = None
        if simulation:
            case["last"] = [eid, kind, obj]
        if case["paid"]:
            note(case, kind + " ignored · already recovered")
        elif not failure:
            case["paid"] = True
            case["url"] = None
            note(case, kind + " · recovered, outreach stopped")
            if case["link"] and not via_link:
                task = "cancel"
                note(case, "Cancellation queued for outstanding link")
        elif case["attempts"] >= 2:
            note(case, "Failure ignored · two attempts reached")
        else:
            cause = obj.get("error_reason")
            if cause not in CAUSES:
                cause = "checkout_failed"
            task = "midway" if midway else "decide"
            case["attempts"] += 1
            note(case, f"payment.failed · {cause} · attempt {case['attempts']}/2")
        c.execute("UPDATE events SET task=%s,cause=%s WHERE eid=%s", (task, cause, eid))
        save(c, case)
    wake.set()
    return "accepted"


def verify(raw, signature, eid):
    expected = hmac.digest(os.environ["RAZORPAY_WEBHOOK_SECRET"].encode(), raw, "sha256").hex()
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise HTTPException(401, "Invalid signature")
    if not eid or len(eid) > 160:
        raise HTTPException(400, "Missing or invalid event ID")
    try:
        data = json.loads(raw)
        kind = data["event"]
        if kind not in ("payment.failed", "order.paid", "payment_link.paid"):
            return "ignored"
        obj = data["payload"][kind.split(".")[0]]["entity"]
        return ingest(eid, kind, obj)
    except (ValueError, KeyError, AttributeError, TypeError):
        raise HTTPException(400, "Invalid event")


def deliver(c, oid, state):
    case = locked(c, oid)
    decision = state["decision"]
    note(case, f"{state['source']} · {decision.action} · {decision.reason}")
    if case["paid"]:
        note(case, "Delivery blocked · paid during recovery")
    elif len(case["messages"]) < 2:
        attach = decision.action != "wait"
        if attach and not case["link"]:
            if case["simulated"]:
                case.update(link="demo_" + oid, url="#simulated")
            else:
                link = gateway("payment_links", {
                    "amount": AMOUNT, "currency": "INR", "reference_id": oid,
                    "notify": {"sms": False, "email": False}, "reminder_enable": False,
                    "expire_by": int(time.time()) + 3600})
                case.update(link=link["id"], url=link["short_url"])
            note(case, "One payment link created")
        case["messages"].append({"text": decision.message, "attach": attach})
        note(case, "Simulated WhatsApp message delivered")
    save(c, case)
    return {}


def simulated_paid(oid, link=None):
    # With a link, mimic the customer paying it; otherwise the original order settles elsewhere.
    paid = dict(status="paid", currency="INR", amount_paid=AMOUNT)
    if link:
        return ingest(secrets.token_hex(8), "payment_link.paid",
                      dict(paid, id=link, reference_id=oid), True)
    return ingest(secrets.token_hex(8), "order.paid", dict(paid, id=oid), True)


def process_one():
    # Lock the job during inference, but leave the case available to incoming paid events.
    with db() as c:
        job = c.execute("""SELECT eid,oid,task,cause FROM events WHERE task IS NOT NULL AND due <= now()
            ORDER BY created FOR UPDATE SKIP LOCKED LIMIT 1""").fetchone()
        if not job:
            return False
        eid, oid, task, cause = job
        try:
            with c.transaction():
                execute_task(c, oid, task, cause)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logging.warning("Gateway job deferred: %s", type(exc).__name__)
            case = locked(c, oid)
            line = "Gateway unavailable · " + task + " queued for retry"
            if case["timeline"][-1][1] != line:
                note(case, line)
                save(c, case)
            c.execute("UPDATE events SET due=now()+interval '30 seconds' WHERE eid=%s", (eid,))
            return True
        c.execute("UPDATE events SET task=NULL WHERE eid=%s", (eid,))
        return True


def execute_task(c, oid, task, cause):
    if task == "cancel":
        case = locked(c, oid)
        if not case["simulated"]:
            path = "payment_links/" + case["link"]
            status = gateway(path)["status"]
            if status not in ("paid", "cancelled", "expired"):
                status = gateway(path + "/cancel", {})["status"]
            if status not in ("paid", "expired", "cancelled"):
                raise ValueError("Unconfirmed cancellation")
        else:
            status = "cancelled"
        note(case, "Payment link · " + status)
        save(c, case)
    else:
        def enforce(state):
            if task == "midway":
                simulated_paid(oid)
            return deliver(c, oid, state)
        build_agent(enforce).invoke({"cause": cause})


def worker(stop):
    delay = None
    while not stop.is_set():
        wake.wait(delay)
        wake.clear()
        try:
            while not stop.is_set() and process_one():
                pass
            with db() as c:
                wait = c.execute("SELECT extract(epoch FROM min(due)-now()) FROM events WHERE task IS NOT NULL").fetchone()[0]
                delay = None if wait is None else max(.2, float(wait))
        except Exception as exc:
            logging.warning("Pending recovery job: %s", type(exc).__name__)
            stop.wait(10)
            wake.set()


@asynccontextmanager
async def lifespan(app):
    validate()
    initialize()
    stop = threading.Event()
    thread = threading.Thread(target=worker, args=(stop,), daemon=True)
    thread.start()
    wake.set()
    yield
    stop.set()
    wake.set()
    thread.join(timeout=2)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
buckets = {}


@app.middleware("http")
async def limit(req: Request, call_next):
    minute = int(time.time() // 60)
    if buckets.get("minute") != minute:
        buckets.clear()
        buckets["minute"] = minute
    kind = "hook" if req.url.path == "/webhooks/razorpay" else req.method
    ip = req.client.host if req.client else "local"
    if os.getenv("RENDER") and req.headers.get("x-forwarded-for"):
        ip = req.headers["x-forwarded-for"].split(",")[-1].strip()
    key = (ip, kind)
    buckets[key] = buckets.get(key, 0) + 1
    if buckets[key] > {"POST": 12, "hook": 180}.get(kind, 150):
        return JSONResponse({"detail": "Rate limit reached. Try next minute."}, 429)
    response = await call_next(req)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def visitor(req):
    token = req.cookies.get("visitor", "")
    if not re.fullmatch("[a-f0-9]{64}", token):
        raise HTTPException(403, "Refresh to start a session")
    return hashlib.sha256(token.encode()).hexdigest()


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/cases")
def cases(req: Request, response: Response):
    if not re.fullmatch("[a-f0-9]{64}", req.cookies.get("visitor", "")):
        response.set_cookie("visitor", secrets.token_hex(32), httponly=True,
                            secure=bool(os.getenv("RENDER")), samesite="strict")
        rows = []
    else:
        with db() as c:
            rows = c.execute("""SELECT data FROM cases WHERE owner=%s
                ORDER BY created DESC LIMIT 20""", (visitor(req),)).fetchall()
    return {"checkout": not SIM_ONLY, "cases": [row[0] for row in rows]}


@app.post("/api/start")
def start(req: Request):
    if SIM_ONLY:
        raise HTTPException(503, "Test credentials not configured")
    try:
        return {"id": create(visitor(req), False), "key": KEY, "amount": AMOUNT}
    except httpx.HTTPError:
        raise HTTPException(502, "Razorpay order creation failed. Check test credentials.")


@app.post("/api/sim/{action}")
def simulate(req: Request, action: str, oid: str = "", reason: str = "card_declined"):
    owner = visitor(req)
    if action not in ("fail", "duplicate", "late", "pay"):
        raise HTTPException(404)
    if reason not in CAUSES:
        raise HTTPException(400, "Unknown failure reason")
    if oid:
        with db() as c:
            row = c.execute("SELECT data FROM cases WHERE owner=%s AND id=%s", (owner, oid)).fetchone()
        if not row or not row[0]["simulated"]:
            raise HTTPException(404)
    elif action in ("fail", "late"):
        oid = create(owner, True)
    else:
        raise HTTPException(400)
    if action == "duplicate":
        if not row[0]["last"]:
            raise HTTPException(409)
        ingest(*row[0]["last"], simulation=True)
    elif action == "pay":
        simulated_paid(oid, row[0]["link"])
    else:
        ingest(secrets.token_hex(8), "payment.failed", {
            "order_id": oid, "id": "pay_" + secrets.token_hex(8),
            "error_reason": reason}, True, action == "late")
    return {"id": oid}


@app.post("/webhooks/razorpay")
async def webhook(req: Request):
    if SIM_ONLY:
        raise HTTPException(404)
    body = bytearray()
    async for chunk in req.stream():
        body.extend(chunk)
        if len(body) > 65536:
            raise HTTPException(413)
    return await run_in_threadpool(verify, bytes(body), req.headers.get("x-razorpay-signature", ""),
                                   req.headers.get("x-razorpay-event-id", ""))


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True))
