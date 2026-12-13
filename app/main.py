"""main.py — FastAPI service for DisputeAgent.

Provides HTTP messaging interface, ops dashboard endpoints, and trace inspections.
All endpoints use plain def (run in threadpool) so slow LLM calls never block the event loop.
"""

from dotenv import load_dotenv
load_dotenv(override=False)

import os
import re
import json
import time
import inspect
import threading
import secrets
import logging
import urllib.request
from typing import Optional, List, Dict, Any
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Depends, Header, Body
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import text, func, or_
from sqlalchemy.exc import IntegrityError

from app.agent.core import process_dispute_message
from app.agent.ops_actions import approve as ops_approve, reject as ops_reject
from app.agent.calculator import normalize_rider_id, normalize_distance, audit_trip
from app.agent.services import get_payswift_url
from app.db.session import SessionLocal
from app.db.models import (
    Rider,
    Trip,
    PayoutLine,
    ConversationMessage,
    OpsDispute,
    TraceStep,
    Settlement,
)
from app.db.seed import seed_database
from app.agent.settlement import set_idempotency_salt
from app.cache import app_cache, invalidate_rider_cache

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))


def _ensure_local_payswift_running() -> None:
    """If PAYSWIFT_BASE_URL points to local port 8081 and isn't running, start it in a daemon thread."""
    url = get_payswift_url()
    probe_url = url.replace("://localhost:", "://127.0.0.1:")
    if not (probe_url.startswith("http://127.0.0.1:8081") or probe_url.startswith("http://0.0.0.0:8081")):
        return
    try:
        with urllib.request.urlopen("http://127.0.0.1:8081/health", timeout=0.5) as resp:
            if resp.status == 200:
                return
    except Exception:
        pass
    try:
        from payswift.main import start_payswift_background
        start_payswift_background(host="127.0.0.1", port=8081)
    except Exception as e:
        logger.warning(f"Could not start embedded PaySwift background server: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Ensures database tables are created/seeded and local PaySwift fallback is active on startup."""
    try:
        seed_database()
    except Exception as e:
        logger.warning(f"Database auto-seeding notice: {e}")
    _ensure_local_payswift_running()
    yield


app = FastAPI(title="DisputeAgent API", lifespan=lifespan)

ui_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "ops-ui")
if os.path.exists(ui_dir):
    app.mount("/ui", StaticFiles(directory=ui_dir, html=True), name="ui")


class MessageRequest(BaseModel):
    message_id: Optional[str] = None
    rider_id: str
    text: str
    received_at: str
    thread_id: Optional[str] = None


class RiderLoginRequest(BaseModel):
    identifier: Optional[str] = None
    rider_id: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None


class RejectRequest(BaseModel):
    reason: Optional[str] = ""


def _safe_canonical_rider_id(raw_id: str) -> str:
    try:
        return normalize_rider_id(raw_id)
    except Exception:
        return str(raw_id).strip()


def _digits_only(val: str) -> str:
    return re.sub(r"\D", "", val or "")


def _serialize_rider(rider: Rider) -> Dict[str, Any]:
    return {
        "rider_id": rider.rider_id,
        "name": rider.name,
        "email": rider.email,
        "phone": rider.phone,
        "city": rider.city,
    }


def _find_rider(db, identifier: Optional[str] = None, rider_id: Optional[str] = None,
                email: Optional[str] = None, phone: Optional[str] = None) -> Optional[Rider]:
    raw_id = (rider_id or "").strip()
    raw_email = (email or "").strip()
    raw_phone = (phone or "").strip()
    raw_ident = (identifier or "").strip()

    if raw_id or (raw_ident and re.fullmatch(r"r\d+", raw_ident, re.IGNORECASE)):
        candidate = raw_id or raw_ident
        try:
            canon = normalize_rider_id(candidate)
            found = db.query(Rider).filter(Rider.rider_id == canon).first()
            if found:
                return found
        except ValueError:
            pass

    if raw_email or (raw_ident and "@" in raw_ident):
        email_val = (raw_email or raw_ident).lower()
        found = db.query(Rider).filter(func.lower(Rider.email) == email_val).first()
        if found:
            return found

    if raw_phone or raw_ident:
        phone_val = raw_phone or raw_ident
        target_digits = _digits_only(phone_val)
        if target_digits:
            riders = db.query(Rider).all()
            for r in riders:
                r_digits = _digits_only(r.phone or "")
                if not r_digits:
                    continue
                if r_digits == target_digits or (len(target_digits) >= 10 and r_digits.endswith(target_digits[-10:])):
                    return r

    return None


def _build_math_breakdown(db, dispute: OpsDispute) -> List[str]:
    settlements = db.query(Settlement).filter(Settlement.ref == dispute.dispute_id).all()
    lines: List[str] = []
    for s in settlements:
        if s.kind == "incentive":
            day = s.key.split(":", 1)[1] if ":" in s.key else ""
            lines.append(f"Daily incentive ({day}): >= 12 completed trips -> ₹{s.amount} owed")
            continue
        tid = s.key.split(":", 1)[1] if ":" in s.key else dispute.trip_id
        if tid:
            trip = db.query(Trip).filter(Trip.trip_id == tid, Trip.rider_id == dispute.rider_id).first()
            if trip:
                km, converted = normalize_distance(trip.distance_km_raw or 0.0)
                t_lines = db.query(PayoutLine).filter(PayoutLine.trip_id == tid, PayoutLine.rider_id == dispute.rider_id).all()
                summary = audit_trip(trip, t_lines)
                dist_note = f"{km:.1f} km (from {int(trip.distance_km_raw)}m)" if converted else f"{km:.1f} km"
                if trip.status == "cancelled_by_rider":
                    lines.append(f"{tid}: duplicate cancellation penalty refund -> ₹{s.amount} owed")
                else:
                    lines.append(
                        f"{tid} ({trip.date}): {dist_note} × {float(trip.surge_multiplier or 1.0)}x surge -> "
                        f"Expected ₹{summary.expected}, Paid ₹{summary.paid} (Owed ₹{s.amount})"
                    )
                continue
        lines.append(f"{s.key}: ₹{s.amount} ({s.kind})")
    return lines


@app.get("/", include_in_schema=False)
def root_redirect():
    return RedirectResponse(url="/ui/")


def verify_ops_key(x_ops_key: Optional[str] = Header(default=None, alias="X-Ops-Key")):
    """Enforce X-Ops-Key header on protected routes when OPS_API_KEY is configured."""
    expected_key = os.environ.get("OPS_API_KEY", "").strip()
    if not expected_key:
        return
    if not x_ops_key or not secrets.compare_digest(x_ops_key, expected_key):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Ops-Key header.")


@app.get("/health")
def health_check():
    """Readiness/liveness probe: verifies live DB connectivity via SELECT 1."""
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "db": "ok"}
    except Exception as e:
        logger.error(f"Health check DB failure: {e}", exc_info=True)
        return JSONResponse(status_code=503, content={"status": "error", "db": "unavailable"})
    finally:
        db.close()


@app.get("/api/status")
def system_status():
    """Returns live connectivity badges and table record counts for PostgreSQL, PaySwift, and LLM chain."""
    db_ok = False
    db_error = None
    counts = {"riders": 0, "trips": 0, "payout_lines": 0, "settlements": 0, "ops_disputes": 0}
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
        counts = {
            "riders": db.query(Rider).count(),
            "trips": db.query(Trip).count(),
            "payout_lines": db.query(PayoutLine).count(),
            "settlements": db.query(Settlement).count(),
            "ops_disputes": db.query(OpsDispute).count(),
        }
    except Exception as e:
        db_ok = False
        db_error = type(e).__name__
    finally:
        db.close()

    payswift_url = get_payswift_url()
    probe_url = payswift_url.replace("://localhost:", "://127.0.0.1:")
    payswift_ok = False
    payswift_error = None
    try:
        with urllib.request.urlopen(f"{probe_url}/health", timeout=0.8) as resp:
            payswift_ok = resp.status == 200
    except Exception as e:
        payswift_ok = False
        payswift_error = type(e).__name__

    default_order = "groq:openai/gpt-oss-120b,groq:openai/gpt-oss-20b,gemini:gemini-2.5-flash"
    llm_order = os.environ.get("LLM_ORDER", default_order)
    configured_models = []
    for item in llm_order.split(","):
        item = item.strip()
        if ":" not in item:
            continue
        provider, model_name = item.split(":", 1)
        p = provider.strip().lower()
        if p == "groq" and os.environ.get("GROQ_API_KEY"):
            configured_models.append(f"groq:{model_name.strip()}")
        elif p == "gemini" and os.environ.get("GOOGLE_API_KEY"):
            configured_models.append(f"gemini:{model_name.strip()}")

    return {
        "db": "ok" if db_ok else "unavailable",
        "db_error": db_error,
        "payswift": "ok" if payswift_ok else "unavailable",
        "payswift_url": payswift_url,
        "payswift_error": payswift_error,
        "llm_configured": len(configured_models) > 0,
        "llm_chain": configured_models,
        "counts": counts,
        "cache": app_cache.stats(),
    }


@app.get("/api/riders")
def list_demo_riders():
    """Returns seeded riders for 1-click demo switching in the Rider Portal (60s TTL cache)."""
    cache_key = "dispute_cache:riders:list"
    cached = app_cache.get_json(cache_key)
    if cached is not None:
        return JSONResponse(content=cached, headers={"X-Cache": "HIT"})

    db = SessionLocal()
    try:
        riders = db.query(Rider).order_by(Rider.rider_id.asc()).all()
        payload = [_serialize_rider(r) for r in riders]
        app_cache.set_json(cache_key, payload, ttl_seconds=60)
        return JSONResponse(content=payload, headers={"X-Cache": "MISS"})
    finally:
        db.close()


@app.post("/api/riders/login")
def login_rider(req: RiderLoginRequest):
    """Validates a rider by rider_id, email, or phone against PostgreSQL."""
    db = SessionLocal()
    try:
        rider = _find_rider(
            db,
            identifier=req.identifier,
            rider_id=req.rider_id,
            email=req.email,
            phone=req.phone,
        )
        if not rider:
            raise HTTPException(status_code=404, detail="Rider account not found. Check Rider ID, email, or phone.")
        return _serialize_rider(rider)
    finally:
        db.close()


def _normalize_thread_id(raw_thread_id: Optional[str]) -> str:
    val = (raw_thread_id or "").strip()
    return val if val else "default"


def _sse_format(event_name: str, payload: Dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _claim_incoming_message(msg: MessageRequest, canonical_rid: str, norm_thread: str) -> Optional[str]:
    """Claim message_id before processing. Returns cached reply if duplicate, else None."""
    if not msg.message_id:
        return None
    db = SessionLocal()
    try:
        claim = ConversationMessage(
            message_id=msg.message_id,
            thread_id=norm_thread,
            rider_id=canonical_rid,
            sender="rider",
            text=msg.text,
            created_at=msg.received_at,
            reply_text=None,
        )
        db.add(claim)
        db.commit()
        return None
    except IntegrityError:
        db.rollback()
        db.close()
        start_poll = time.time()
        while time.time() - start_poll < 40.0:
            time.sleep(0.05)
            poll_db = SessionLocal()
            try:
                existing = poll_db.query(ConversationMessage).filter(
                    ConversationMessage.message_id == msg.message_id
                ).first()
                if existing and existing.reply_text:
                    return existing.reply_text
            finally:
                poll_db.close()
        return "Aapka message process ho raha hai. Kripya thoda wait karein."
    finally:
        db.close()


def _persist_turn_reply(msg: MessageRequest, canonical_rid: str, norm_thread: str, ai_reply: str) -> Dict[str, Optional[int]]:
    """Persist reply_text and agent message row; returns persisted DB message IDs."""
    db = SessionLocal()
    try:
        rider_msg_id = None
        if msg.message_id:
            row = db.query(ConversationMessage).filter(
                ConversationMessage.message_id == msg.message_id
            ).first()
            if row:
                row.reply_text = ai_reply
                if not row.thread_id:
                    row.thread_id = norm_thread
                rider_msg_id = row.id
        else:
            rider_msg = ConversationMessage(
                message_id=None,
                thread_id=norm_thread,
                rider_id=canonical_rid,
                sender="rider",
                text=msg.text,
                created_at=msg.received_at,
                reply_text=ai_reply,
            )
            db.add(rider_msg)
            db.flush()
            rider_msg_id = rider_msg.id

        agent_msg = ConversationMessage(
            message_id=None,
            thread_id=norm_thread,
            rider_id=canonical_rid,
            sender="agent",
            text=ai_reply,
            created_at=datetime.now(IST).isoformat(),
            reply_text=None,
        )
        db.add(agent_msg)
        db.commit()
        invalidate_rider_cache(canonical_rid)
        return {"rider_msg_id": rider_msg_id, "agent_msg_id": agent_msg.id}
    finally:
        db.close()


def _release_message_claim(message_id: Optional[str]) -> None:
    if not message_id:
        return
    db = SessionLocal()
    try:
        db.query(ConversationMessage).filter(
            ConversationMessage.message_id == message_id
        ).delete()
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


@app.get("/api/riders/{rider_id}/history")
def get_rider_history(rider_id: str, thread_id: Optional[str] = None):
    """Returns rider profile, conversation threads, messages (15s TTL cache), tickets, and payouts."""
    canon_id = _safe_canonical_rider_id(rider_id)
    req_thread = _normalize_thread_id(thread_id) if thread_id else None
    cache_key = f"dispute_cache:rider_history:{canon_id}:{req_thread or 'all'}"
    cached = app_cache.get_json(cache_key)
    if cached is not None:
        return JSONResponse(content=cached, headers={"X-Cache": "HIT"})

    db = SessionLocal()
    try:
        rider = db.query(Rider).filter(Rider.rider_id == canon_id).first()
        if not rider:
            raise HTTPException(status_code=404, detail=f"Rider {rider_id} not found.")

        raw_msgs = db.query(ConversationMessage).filter(
            ConversationMessage.rider_id.in_([canon_id, rider_id])
        ).order_by(ConversationMessage.id.asc()).all()

        disputes = db.query(OpsDispute).filter(
            OpsDispute.rider_id == canon_id
        ).order_by(OpsDispute.id.desc()).all()

        settlements = db.query(Settlement).filter(
            Settlement.rider_id == canon_id
        ).order_by(Settlement.id.desc()).all()

        trace_decisions = db.query(TraceStep).filter(
            TraceStep.rider_id == canon_id,
            TraceStep.type.in_(["decision", "tool_call"]),
            TraceStep.name.in_(["ops_approved", "ops_rejected", "settle_owed"]),
        ).order_by(TraceStep.id.desc()).all()

        approved_refs: Dict[str, str] = {}
        rejected_notes: Dict[str, str] = {}
        citations_by_key: Dict[str, Dict[str, Any]] = {}
        for ts in trace_decisions:
            try:
                inp = json.loads(ts.input) if ts.input else {}
            except Exception:
                inp = {}
            if ts.name == "settle_owed" and isinstance(inp, dict):
                for cit in inp.get("citations") or []:
                    if isinstance(cit, dict) and cit.get("key") and cit["key"] not in citations_by_key:
                        citations_by_key[cit["key"]] = cit
                continue
            did = inp.get("dispute_id") if isinstance(inp, dict) else None
            if not did:
                continue
            if ts.name == "ops_approved" and did not in approved_refs:
                try:
                    out = json.loads(ts.output) if ts.output else {}
                except Exception:
                    out = {}
                if isinstance(out, dict) and out.get("payout_id"):
                    approved_refs[did] = str(out["payout_id"])
            elif ts.name == "ops_rejected" and did not in rejected_notes:
                if ts.output and ts.output != "Rejected by Operations":
                    rejected_notes[did] = str(ts.output)

        status_labels = {
            "PENDING": "Pending Admin Approval",
            "APPROVED": "Approved",
            "REJECTED": "Rejected",
        }
        tickets = []
        resolved_disputes = []
        for d in disputes:
            amt_int = int(round(d.amount)) if d.amount is not None else None
            payout_ref = d.payout_ref or approved_refs.get(d.dispute_id)
            if d.status == "APPROVED" and not payout_ref:
                payout_ref = "PaySwift"
            admin_note = d.admin_note or rejected_notes.get(d.dispute_id)

            tickets.append({
                "id": d.dispute_id,
                "type": d.type,
                "amount": amt_int,
                "reason": d.reason,
                "status": d.status,
                "status_label": status_labels.get(d.status, d.status),
                "trip_id": d.trip_id,
                "payout_ref": payout_ref,
                "admin_note": admin_note,
                "created_at": d.created_at,
                "channel": "ops",
            })
            if d.status in ("APPROVED", "REJECTED"):
                resolved_disputes.append({
                    "dispute_id": d.dispute_id,
                    "type": d.type,
                    "amount": amt_int,
                    "status": d.status,
                    "payout_ref": payout_ref,
                    "admin_note": admin_note,
                    "created_at": d.created_at,
                })

        autopay_groups: Dict[str, Dict[str, Any]] = {}
        for s in settlements:
            if s.channel == "autopay" and s.status == "paid":
                ref_key = s.ref or f"auto-{s.id}"
                if ref_key not in autopay_groups:
                    autopay_groups[ref_key] = {
                        "id": ref_key,
                        "type": "autopay",
                        "amount": 0,
                        "keys": [],
                        "status": "AUTO_PAID",
                        "status_label": "Auto-Paid",
                        "trip_id": None,
                        "created_at": s.created_at,
                        "paid_on": s.paid_on,
                        "channel": "autopay",
                    }
                autopay_groups[ref_key]["amount"] += int(s.amount or 0)
                autopay_groups[ref_key]["keys"].append(s.key)

        for grp in autopay_groups.values():
            grp["reason"] = f"Instant PaySwift payout ({', '.join(grp['keys'])})"
            tickets.append(grp)

        threads_map: Dict[str, Dict[str, Any]] = {}
        all_messages = []
        for idx, m in enumerate(raw_msgs):
            t_id = _normalize_thread_id(m.thread_id)
            msg_obj = {
                "id": m.id,
                "thread_id": t_id,
                "sender": m.sender,
                "text": m.text,
                "created_at": m.created_at,
                "message_id": m.message_id,
            }
            all_messages.append(msg_obj)

            if m.sender == "rider" and m.reply_text:
                next_msg = raw_msgs[idx + 1] if idx + 1 < len(raw_msgs) else None
                if not (next_msg and next_msg.sender == "agent" and next_msg.text == m.reply_text):
                    all_messages.append({
                        "id": f"{m.id}-reply",
                        "thread_id": t_id,
                        "sender": "agent",
                        "text": m.reply_text,
                        "created_at": m.created_at,
                        "message_id": None,
                    })

        for msg_obj in all_messages:
            t_id = msg_obj["thread_id"]
            if t_id not in threads_map:
                threads_map[t_id] = {
                    "thread_id": t_id,
                    "title": "",
                    "last_at": msg_obj["created_at"],
                    "message_count": 0,
                    "combined_text": "",
                    "status": "ACTIVE",
                    "status_label": "Active",
                }
            entry = threads_map[t_id]
            entry["message_count"] += 1
            entry["last_at"] = msg_obj["created_at"] or entry["last_at"]
            entry["combined_text"] += " " + str(msg_obj["text"] or "")
            if msg_obj["sender"] == "rider" and not entry["title"]:
                raw_title = str(msg_obj["text"] or "").strip()
                entry["title"] = (raw_title[:42] + "...") if len(raw_title) > 42 else raw_title

        for entry in threads_map.values():
            if not entry["title"]:
                entry["title"] = "Dispute Thread"
            upper_txt = entry["combined_text"].upper()
            matched_ticket = None
            for tk in tickets:
                if tk.get("trip_id") and tk["trip_id"].upper() in upper_txt:
                    matched_ticket = tk
                    break
                if tk.get("id") and str(tk["id"]).upper() in upper_txt:
                    matched_ticket = tk
                    break
            if not matched_ticket:
                if "PAYSWIFT" in upper_txt or "PAID" in upper_txt:
                    matched_ticket = next((tk for tk in tickets if tk.get("status") == "AUTO_PAID"), None)
                elif "OPERATIONS" in upper_txt or "OPS" in upper_txt or "QUEUED" in upper_txt:
                    matched_ticket = next((tk for tk in tickets if tk.get("status") in ("PENDING", "APPROVED", "REJECTED")), None)
            if matched_ticket:
                entry["status"] = matched_ticket["status"]
                entry["status_label"] = matched_ticket["status_label"]
            entry.pop("combined_text", None)

        threads = list(threads_map.values())
        threads.reverse()

        filtered_messages = (
            [m for m in all_messages if m["thread_id"] == req_thread]
            if req_thread
            else all_messages
        )

        payouts = []
        for s in settlements:
            cit = citations_by_key.get(s.key)
            if not cit:
                if s.kind == "incentive":
                    day_part = s.key.split(":", 1)[1] if ":" in s.key else (s.paid_on or "")
                    cit = {
                        "key": s.key,
                        "source_table": f"trips:{day_part} (>=12/12 orders)",
                        "calculation": f">= 12 orders threshold -> ₹{float(s.amount or 0):.2f}",
                        "policy_ref": "Policy §3.1 Daily Incentive",
                        "ledger_status": f"UNSETTLED -> {str(s.status or 'paid').upper()} via PaySwift",
                    }
                elif s.kind == "duplicate_penalty":
                    tid_part = s.key.split(":", 1)[1] if ":" in s.key else s.key
                    cit = {
                        "key": s.key,
                        "source_table": f"trips:{tid_part}",
                        "calculation": f"Duplicate penalty refund -> ₹{float(s.amount or 0):.2f}",
                        "policy_ref": "Policy §4.1 Duplicate Cancellation Penalty",
                        "ledger_status": f"UNSETTLED -> {str(s.status or 'paid').upper()} via PaySwift",
                    }
                else:
                    tid_part = s.key.split(":", 1)[1] if ":" in s.key else s.key
                    cit = {
                        "key": s.key,
                        "source_table": f"trips:{tid_part}",
                        "calculation": f"Verified ledger difference -> ₹{float(s.amount or 0):.2f}",
                        "policy_ref": "Policy §2.1 Surge Underpayment",
                        "ledger_status": f"UNSETTLED -> {str(s.status or 'paid').upper()} via PaySwift",
                    }
            payouts.append({
                "key": s.key,
                "kind": s.kind,
                "amount": s.amount,
                "channel": s.channel,
                "status": s.status,
                "ref": s.ref,
                "paid_on": s.paid_on,
                "created_at": s.created_at,
                "citation": cit,
            })

        payload = {
            "rider": _serialize_rider(rider),
            "threads": threads,
            "messages": filtered_messages,
            "tickets": tickets,
            "resolved_disputes": resolved_disputes,
            "payouts": payouts,
        }
        app_cache.set_json(cache_key, payload, ttl_seconds=15)
        return JSONResponse(content=payload, headers={"X-Cache": "MISS"})
    finally:
        db.close()


def _invoke_agent(msg: MessageRequest, norm_thread: str) -> str:
    kwargs: Dict[str, Any] = {
        "rider_id": msg.rider_id,
        "message": msg.text,
        "message_id": msg.message_id or "",
        "received_at": msg.received_at or "",
    }
    if msg.thread_id and "thread_id" in inspect.signature(process_dispute_message).parameters:
        kwargs["thread_id"] = norm_thread
    return process_dispute_message(**kwargs)


def _collect_turn_citations(rider_id: str, since_trace_id: int) -> List[Dict[str, Any]]:
    """Collect structured settle_owed citations emitted after `since_trace_id` for a rider."""
    db = SessionLocal()
    citations: List[Dict[str, Any]] = []
    try:
        steps = db.query(TraceStep).filter(
            TraceStep.rider_id == rider_id,
            TraceStep.id > since_trace_id,
            TraceStep.name == "settle_owed",
        ).order_by(TraceStep.id.asc()).all()
        for st in steps:
            if not st.input:
                continue
            try:
                inp = json.loads(st.input)
            except Exception:
                continue
            if isinstance(inp, dict):
                for cit in inp.get("citations") or []:
                    if isinstance(cit, dict):
                        citations.append(cit)
    except Exception:
        pass
    finally:
        db.close()
    return citations


def _latest_trace_id_for_rider(rider_id: str) -> int:
    db = SessionLocal()
    try:
        latest = db.query(TraceStep.id).filter(
            TraceStep.rider_id == rider_id
        ).order_by(TraceStep.id.desc()).first()
        return int(latest[0]) if latest else 0
    except Exception:
        return 0
    finally:
        db.close()


@app.post("/messages")
@app.post("/api/chat")
def receive_message(msg: MessageRequest):
    """Primary messaging endpoint.

    Claims the message_id first (unique insert with reply_text NULL) BEFORE processing.
    On IntegrityError: polls up to 40s for the first request's reply_text.
    If processing raises: deletes the claim so vendor retry can succeed.
    Never returns str(exception) to the client.
    """
    canonical_rid = _safe_canonical_rider_id(msg.rider_id)
    norm_thread = _normalize_thread_id(msg.thread_id)
    cached = _claim_incoming_message(msg, canonical_rid, norm_thread)
    if cached is not None:
        return {"reply": cached, "citations": []}

    since_id = _latest_trace_id_for_rider(canonical_rid)
    try:
        ai_reply = _invoke_agent(msg, norm_thread)
        _persist_turn_reply(msg, canonical_rid, norm_thread, ai_reply)
        citations = _collect_turn_citations(canonical_rid, since_id)
        return {"reply": ai_reply, "citations": citations}
    except Exception as e:
        logger.error(f"Error handling message {msg.message_id}: {e}", exc_info=True)
        _release_message_claim(msg.message_id)
        # Never return raw str(exception) to the client
        return {"reply": "Aapka message process karne mein takleef hui. Kripya thodi der baad dobara koshish karein."}


@app.post("/api/chat/stream")
def stream_chat_message(msg: MessageRequest):
    """SSE endpoint streaming live processing stages and progressive reply tokens."""
    canonical_rid = _safe_canonical_rider_id(msg.rider_id)
    norm_thread = _normalize_thread_id(msg.thread_id)

    def event_generator():
        yield _sse_format("status", {"stage": "validating", "label": "Checking trip & payout records..."})

        cached = _claim_incoming_message(msg, canonical_rid, norm_thread)
        if cached is not None:
            for chunk in re.findall(r"\S+\s*", cached) or [cached]:
                yield _sse_format("token", {"delta": chunk})
            yield _sse_format("done", {"reply": cached, "thread_id": norm_thread, "dedup": True})
            return

        start_trace_id = _latest_trace_id_for_rider(canonical_rid)
        last_trace_id = start_trace_id

        result_box: Dict[str, Any] = {}
        done_event = threading.Event()

        def worker():
            try:
                reply_text = _invoke_agent(msg, norm_thread)
                ids = _persist_turn_reply(msg, canonical_rid, norm_thread, reply_text)
                result_box["reply"] = reply_text
                result_box.update(ids)
            except Exception as exc:
                logger.error(f"Stream chat error for {msg.message_id}: {exc}", exc_info=True)
                _release_message_claim(msg.message_id)
                result_box["error"] = "Aapka message process karne mein takleef hui. Kripya thodi der baad dobara koshish karein."
            finally:
                done_event.set()

        t = threading.Thread(target=worker, daemon=True)
        t.start()

        stage_map = {
            "inspect_trip": "Checking trip & payout records...",
            "audit_day": "Evaluating 7-day & ₹200 policy rules...",
            "check_payout_history": "Verifying ledger payout history...",
            "settle_owed": "Settling via PaySwift...",
            "escalate_to_ops": "Routing case to Operations review...",
        }
        emitted_stages = set()
        start_wait = time.time()

        while not done_event.is_set():
            done_event.wait(timeout=0.35)
            poll_db = SessionLocal()
            try:
                new_steps = poll_db.query(TraceStep).filter(
                    TraceStep.rider_id == canonical_rid,
                    TraceStep.id > last_trace_id,
                ).order_by(TraceStep.id.asc()).all()
                for st in new_steps:
                    last_trace_id = max(last_trace_id, st.id)
                    label = stage_map.get(st.name)
                    if label and st.name not in emitted_stages:
                        emitted_stages.add(st.name)
                        yield _sse_format("status", {"stage": st.name, "label": label})
            except Exception:
                pass
            finally:
                poll_db.close()

            if not emitted_stages and (time.time() - start_wait) > 1.2:
                emitted_stages.add("policy_eval")
                yield _sse_format("status", {"stage": "policy_eval", "label": "Evaluating 7-day & ₹200 policy rules..."})

        if "error" in result_box:
            yield _sse_format("error", {"message": result_box["error"], "thread_id": norm_thread})
            return

        ai_reply = result_box.get("reply", "")
        citations = _collect_turn_citations(canonical_rid, start_trace_id)
        tokens = re.findall(r"\S+\s*", ai_reply) or [ai_reply]
        for chunk in tokens:
            yield _sse_format("token", {"delta": chunk})
            time.sleep(0.015)

        yield _sse_format("done", {
            "reply": ai_reply,
            "thread_id": norm_thread,
            "rider_msg_id": result_box.get("rider_msg_id"),
            "agent_msg_id": result_box.get("agent_msg_id"),
            "citations": citations,
        })

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/trace/{rider_id}", dependencies=[Depends(verify_ops_key)])
def get_trace(rider_id: str):
    """Returns the ordered list of trace steps for a specific rider."""
    db = SessionLocal()
    try:
        steps = db.query(TraceStep).filter(
            TraceStep.rider_id == rider_id
        ).order_by(TraceStep.id.asc()).all()

        formatted_steps = []
        for s in steps:
            parsed_input = None
            if s.input:
                try:
                    parsed_input = json.loads(s.input)
                except Exception:
                    parsed_input = s.input

            parsed_output = None
            if s.output:
                try:
                    parsed_output = json.loads(s.output)
                except Exception:
                    parsed_output = s.output

            formatted_steps.append({
                "at": s.at,
                "type": s.type,
                "name": s.name,
                "input": parsed_input,
                "output": parsed_output,
            })
        return formatted_steps
    finally:
        db.close()


@app.get("/ops/pending", dependencies=[Depends(verify_ops_key)])
def get_ops_pending():
    """Returns the list of items waiting for ops review, enriched with rider details and math breakdown."""
    db = SessionLocal()
    try:
        pending = db.query(OpsDispute).filter(
            OpsDispute.status == "PENDING"
        ).order_by(OpsDispute.id.asc()).all()

        rider_ids = {p.rider_id for p in pending}
        riders_map = {
            r.rider_id: r
            for r in db.query(Rider).filter(Rider.rider_id.in_(rider_ids)).all()
        } if rider_ids else {}

        res = []
        for p in pending:
            r = riders_map.get(p.rider_id)
            res.append({
                "id": p.dispute_id,
                "rider_id": p.rider_id,
                "rider_name": r.name if r else None,
                "rider_phone": r.phone if r else None,
                "rider_email": r.email if r else None,
                "rider_city": r.city if r else None,
                "trip_id": p.trip_id,
                "type": p.type,
                "status": p.status,
                "amount": int(round(p.amount)) if p.amount is not None else None,
                "reason": p.reason,
                "math_breakdown": _build_math_breakdown(db, p),
                "created_at": p.created_at,
            })
        return res
    finally:
        db.close()


@app.get("/api/ops/tickets", dependencies=[Depends(verify_ops_key)])
def get_ops_tickets():
    """Returns pending, resolved Ops tickets, and auto-paid settlement cases with rider details and math breakdown."""
    db = SessionLocal()
    try:
        disputes = db.query(OpsDispute).order_by(OpsDispute.id.desc()).limit(50).all()
        autopay_rows = db.query(Settlement).filter(
            Settlement.channel == "autopay",
            Settlement.status == "paid",
        ).order_by(Settlement.id.desc()).limit(50).all()

        rider_ids = {d.rider_id for d in disputes} | {s.rider_id for s in autopay_rows}
        riders_map = {
            r.rider_id: r
            for r in db.query(Rider).filter(Rider.rider_id.in_(rider_ids)).all()
        } if rider_ids else {}

        res = []
        for d in disputes:
            r = riders_map.get(d.rider_id)
            res.append({
                "id": d.dispute_id,
                "rider_id": d.rider_id,
                "rider_name": r.name if r else None,
                "rider_phone": r.phone if r else None,
                "rider_email": r.email if r else None,
                "rider_city": r.city if r else None,
                "trip_id": d.trip_id,
                "type": d.type,
                "category": "Ops Approval (>₹200 / Daily Cap)" if d.type == "approval" else "Manual Escalation",
                "status": d.status,
                "amount": int(round(d.amount)) if d.amount is not None else None,
                "reason": d.reason,
                "math_breakdown": _build_math_breakdown(db, d),
                "created_at": d.created_at,
            })

        # Group auto-paid settlements by PaySwift ref so All Cases shows auto-paid history
        grouped_auto: Dict[str, Dict[str, Any]] = {}
        for s in autopay_rows:
            ref_key = s.ref or f"AUTO-{s.id}"
            r = riders_map.get(s.rider_id)
            if ref_key not in grouped_auto:
                grouped_auto[ref_key] = {
                    "id": ref_key,
                    "rider_id": s.rider_id,
                    "rider_name": r.name if r else None,
                    "rider_phone": r.phone if r else None,
                    "rider_email": r.email if r else None,
                    "rider_city": r.city if r else None,
                    "trip_id": None,
                    "type": "autopay",
                    "category": f"Auto-Paid ({s.kind})",
                    "status": "AUTO_PAID",
                    "amount": 0,
                    "keys": [],
                    "math_breakdown": [],
                    "created_at": s.created_at,
                }
            grouped_auto[ref_key]["amount"] += int(s.amount or 0)
            grouped_auto[ref_key]["keys"].append(s.key)
            grouped_auto[ref_key]["math_breakdown"].append(
                f"{s.key} ({s.kind}): ₹{s.amount} auto-paid via PaySwift ({s.paid_on or 'IST'})"
            )

        for grp in grouped_auto.values():
            grp["reason"] = f"Automated PaySwift payout completed ({', '.join(grp['keys'])})"
            res.append(grp)

        return res
    finally:
        db.close()


@app.get("/api/ops/metrics", dependencies=[Depends(verify_ops_key)])
def get_ops_metrics():
    """Returns live observability KPIs from settlements, ops_disputes, and trace_steps."""
    db = SessionLocal()
    try:
        auto_settled_count = db.query(Settlement).filter(
            Settlement.channel == "autopay",
            Settlement.status == "paid",
        ).count()
        escalated_count = db.query(OpsDispute).count()
        total_cases = auto_settled_count + escalated_count
        auto_settled_pct = round((auto_settled_count / total_cases) * 100.0, 1) if total_cases > 0 else 0.0
        escalated_pct = round((escalated_count / total_cases) * 100.0, 1) if total_cases > 0 else 0.0

        trace_rows = db.query(TraceStep).filter(
            TraceStep.type.in_(["message_in", "reply"])
        ).order_by(TraceStep.rider_id.asc(), TraceStep.id.asc()).all()

        latencies_ms: List[float] = []
        pending_in_by_rider: Dict[str, datetime] = {}
        for step in trace_rows:
            try:
                ts_dt = datetime.fromisoformat(str(step.at).replace("Z", "+00:00"))
                if ts_dt.tzinfo is None:
                    ts_dt = ts_dt.replace(tzinfo=IST)
            except Exception:
                continue

            if step.type == "message_in":
                pending_in_by_rider[step.rider_id] = ts_dt
            elif step.type == "reply" and step.rider_id in pending_in_by_rider:
                start_dt = pending_in_by_rider.pop(step.rider_id)
                delta_ms = (ts_dt - start_dt).total_seconds() * 1000.0
                if 0.0 <= delta_ms <= 300000.0:
                    latencies_ms.append(delta_ms)

        avg_latency_ms = round(sum(latencies_ms) / len(latencies_ms), 1) if latencies_ms else 0.0
        avg_latency_sec = round(avg_latency_ms / 1000.0, 2)

        failover_count = db.query(TraceStep).filter(
            TraceStep.name == "llm_failover"
        ).count()

        return {
            "auto_settled_count": auto_settled_count,
            "escalated_count": escalated_count,
            "total_cases": total_cases,
            "auto_settled_pct": auto_settled_pct,
            "escalated_pct": escalated_pct,
            "avg_response_latency_ms": avg_latency_ms,
            "avg_response_latency_sec": avg_latency_sec,
            "latency_samples": len(latencies_ms),
            "llm_failover_count": failover_count,
        }
    finally:
        db.close()


def _fetch_preview_page(db, model, pattern: Optional[str], filter_cols: List[Any], order_cols: List[Any], limit: int = 20):
    """Fetch top `limit` sorted rows alongside unfiltered total_count and filtered matched_count."""
    total_count = db.query(model).count()
    query = db.query(model)
    if pattern:
        query = query.filter(or_(*[col.ilike(pattern) for col in filter_cols]))
        matched_count = query.count()
    else:
        matched_count = total_count
    rows = query.order_by(*order_cols).limit(limit).all()
    return total_count, matched_count, rows


@app.get("/api/ops/data-preview/{table_name}", dependencies=[Depends(verify_ops_key)])
def get_ops_data_preview(table_name: str, q: Optional[str] = None):
    """Returns top 20 deterministically sorted records plus total_count/matched_count with optional ?q= search."""
    db = SessionLocal()
    search = (q or "").strip()
    pattern = f"%{search}%" if search else None
    try:
        if table_name == "riders":
            total_count, matched_count, rows = _fetch_preview_page(
                db,
                Rider,
                pattern,
                [Rider.rider_id, Rider.name, Rider.email, Rider.city],
                [Rider.rider_id.asc()],
            )
            return {
                "table": "riders",
                "total_count": total_count,
                "matched_count": matched_count,
                "rows": [_serialize_rider(r) for r in rows],
            }
        if table_name == "trips":
            total_count, matched_count, rows = _fetch_preview_page(
                db,
                Trip,
                pattern,
                [Trip.rider_id, Trip.trip_id, Trip.date],
                [Trip.rider_id.asc(), Trip.date.desc(), Trip.trip_id.asc()],
            )
            return {
                "table": "trips",
                "total_count": total_count,
                "matched_count": matched_count,
                "rows": [
                    {
                        "trip_id": t.trip_id,
                        "rider_id": t.rider_id,
                        "date": t.date,
                        "distance_km_raw": t.distance_km_raw,
                        "status": t.status,
                        "surge_multiplier": t.surge_multiplier,
                    }
                    for t in rows
                ],
            }
        if table_name == "payout_lines":
            total_count, matched_count, rows = _fetch_preview_page(
                db,
                PayoutLine,
                pattern,
                [PayoutLine.rider_id, PayoutLine.trip_id, PayoutLine.date, PayoutLine.line_id],
                [PayoutLine.rider_id.asc(), PayoutLine.date.desc(), PayoutLine.trip_id.asc(), PayoutLine.line_id.asc()],
            )
            return {
                "table": "payout_lines",
                "total_count": total_count,
                "matched_count": matched_count,
                "rows": [
                    {
                        "line_id": p.line_id,
                        "rider_id": p.rider_id,
                        "trip_id": p.trip_id,
                        "amount": p.amount,
                        "category": p.category,
                        "date": p.date,
                    }
                    for p in rows
                ],
            }
        if table_name == "settlements":
            total_count, matched_count, rows = _fetch_preview_page(
                db,
                Settlement,
                pattern,
                [Settlement.rider_id, Settlement.key, Settlement.ref, Settlement.paid_on],
                [Settlement.id.desc()],
            )
            return {
                "table": "settlements",
                "total_count": total_count,
                "matched_count": matched_count,
                "rows": [
                    {
                        "key": s.key,
                        "rider_id": s.rider_id,
                        "kind": s.kind,
                        "amount": s.amount,
                        "channel": s.channel,
                        "status": s.status,
                        "ref": s.ref,
                        "paid_on": s.paid_on,
                    }
                    for s in rows
                ],
            }
        if table_name == "ops_disputes":
            total_count, matched_count, rows = _fetch_preview_page(
                db,
                OpsDispute,
                pattern,
                [OpsDispute.rider_id, OpsDispute.dispute_id, OpsDispute.trip_id, OpsDispute.created_at],
                [OpsDispute.id.desc()],
            )
            return {
                "table": "ops_disputes",
                "total_count": total_count,
                "matched_count": matched_count,
                "rows": [
                    {
                        "dispute_id": d.dispute_id,
                        "rider_id": d.rider_id,
                        "trip_id": d.trip_id,
                        "type": d.type,
                        "amount": d.amount,
                        "status": d.status,
                        "payout_ref": d.payout_ref,
                        "created_at": d.created_at,
                    }
                    for d in rows
                ],
            }
        if table_name in ("traces", "trace_steps"):
            total_count, matched_count, rows = _fetch_preview_page(
                db,
                TraceStep,
                pattern,
                [TraceStep.rider_id, TraceStep.name, TraceStep.type, TraceStep.at],
                [TraceStep.id.desc()],
            )
            return {
                "table": table_name,
                "total_count": total_count,
                "matched_count": matched_count,
                "rows": [
                    {
                        "id": t.id,
                        "rider_id": t.rider_id,
                        "at": t.at,
                        "type": t.type,
                        "name": t.name,
                    }
                    for t in rows
                ],
            }
        raise HTTPException(status_code=404, detail=f"Unknown table '{table_name}'.")
    finally:
        db.close()


@app.post("/ops/pending/{dispute_id}/approve", dependencies=[Depends(verify_ops_key)])
@app.post("/api/ops/disputes/{dispute_id}/approve", dependencies=[Depends(verify_ops_key)])
def approve_ops_dispute(dispute_id: str):
    """Approves a pending item via ops_actions.approve (idempotent, PaySwift key 'ops-approve-...')."""
    res = ops_approve(dispute_id)
    if res.get("status") == "error" and "not found" in res.get("message", "").lower():
        raise HTTPException(status_code=404, detail=res["message"])
    return res


@app.post("/ops/pending/{dispute_id}/reject", dependencies=[Depends(verify_ops_key)])
@app.post("/api/ops/disputes/{dispute_id}/reject", dependencies=[Depends(verify_ops_key)])
def reject_ops_dispute(dispute_id: str, body: Optional[RejectRequest] = Body(default=None)):
    """Rejects a pending item via ops_actions.reject and marks settlements rejected."""
    reason = (body.reason or "").strip() if body else ""
    res = ops_reject(dispute_id, reason=reason)
    if res.get("status") == "error" and "not found" in res.get("message", "").lower():
        raise HTTPException(status_code=404, detail=res["message"])
    return res


def _clear_runtime_state() -> Dict[str, Any]:
    """Clear settlements, ops disputes, chat messages, and trace steps while preserving base dataset."""
    new_salt = set_idempotency_salt()
    db = SessionLocal()
    try:
        db.query(ConversationMessage).delete()
        db.query(TraceStep).delete()
        db.query(OpsDispute).delete()
        db.query(Settlement).delete()
        db.commit()
        app_cache.clear()
        return {
            "status": "reset",
            "salt": new_salt,
            "message": "Runtime state and settlements cleared successfully.",
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@app.post("/api/demo/reset", dependencies=[Depends(verify_ops_key)])
def reset_demo_state():
    """One-click demo reset: clears runtime state while preserving seeded riders, trips, and payout_lines."""
    return _clear_runtime_state()


@app.post("/reset")
def reset_runtime_state():
    """Resets runtime tables and settlements only when ALLOW_RESET=1 (otherwise 403)."""
    if os.environ.get("ALLOW_RESET") != "1":
        raise HTTPException(status_code=403, detail="Reset is disabled in this environment.")
    return _clear_runtime_state()