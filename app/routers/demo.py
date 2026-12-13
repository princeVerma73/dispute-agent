"""demo.py — Health, system status, rider auth/history, and demo reset routes."""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.request
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import func, text

from app.agent.calculator import normalize_rider_id
from app.agent.services import get_payswift_url
from app.agent.settlement import set_idempotency_salt
from app.auth import (
    authorize_rider_access,
    is_demo_auth_bypass_enabled,
    issue_rider_token,
    verify_ops_key,
)
from app.cache import app_cache
from app.db.models import (
    ConversationMessage,
    OpsDispute,
    PayoutLine,
    Rider,
    Settlement,
    TraceStep,
    Trip,
)
from app.services.streaming import (
    get_session_local,
    normalize_thread_id,
    safe_canonical_rider_id,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class RiderLoginRequest(BaseModel):
    identifier: Optional[str] = None
    rider_id: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None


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


def _find_rider(
    db,
    identifier: Optional[str] = None,
    rider_id: Optional[str] = None,
    email: Optional[str] = None,
    phone: Optional[str] = None,
    allow_derived_email: bool = True,
) -> Optional[Rider]:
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
        if not allow_derived_email and email_val.endswith("@rider.local"):
            return None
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


@router.get("/health")
def health_check():
    """Readiness/liveness probe: verifies live DB connectivity via SELECT 1."""
    db = get_session_local()()
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "db": "ok"}
    except Exception as e:
        logger.error(f"Health check DB failure: {e}", exc_info=True)
        return JSONResponse(status_code=503, content={"status": "error", "db": "unavailable"})
    finally:
        db.close()


@router.get("/api/status")
def system_status():
    """Returns live connectivity badges and table record counts for PostgreSQL, PaySwift, and LLM chain."""
    db_ok = False
    db_error = None
    counts = {"riders": 0, "trips": 0, "payout_lines": 0, "settlements": 0, "ops_disputes": 0}
    db = get_session_local()()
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
        "demo_auth_bypass": is_demo_auth_bypass_enabled(),
    }


@router.get("/api/riders")
def list_demo_riders():
    """Returns seeded riders for 1-click demo switching in the Rider Portal (60s TTL cache)."""
    cache_key = "dispute_cache:riders:list"
    cached = app_cache.get_json(cache_key)
    if cached is not None:
        return JSONResponse(content=cached, headers={"X-Cache": "HIT"})

    db = get_session_local()()
    try:
        riders = db.query(Rider).order_by(Rider.rider_id.asc()).all()
        payload = [_serialize_rider(r) for r in riders]
        app_cache.set_json(cache_key, payload, ttl_seconds=60)
        return JSONResponse(content=payload, headers={"X-Cache": "MISS"})
    finally:
        db.close()


@router.post("/api/auth/login")
def issue_auth_token(req: RiderLoginRequest):
    """Authenticate a rider and return a signed HS256 bearer token."""
    db = get_session_local()()
    try:
        rider = _find_rider(
            db,
            identifier=req.identifier,
            rider_id=req.rider_id,
            email=req.email,
            phone=req.phone,
            allow_derived_email=is_demo_auth_bypass_enabled(),
        )
        if not rider:
            raise HTTPException(status_code=404, detail="Rider account not found. Check Rider ID or phone.")
        token = issue_rider_token(rider.rider_id)
        return {
            "access_token": token,
            "token_type": "bearer",
            "rider": _serialize_rider(rider),
        }
    finally:
        db.close()


@router.post("/api/riders/login")
def login_rider(req: RiderLoginRequest):
    """Validates a rider and returns profile + signed bearer token."""
    db = get_session_local()()
    try:
        rider = _find_rider(
            db,
            identifier=req.identifier,
            rider_id=req.rider_id,
            email=req.email,
            phone=req.phone,
            allow_derived_email=is_demo_auth_bypass_enabled(),
        )
        if not rider:
            raise HTTPException(status_code=404, detail="Rider account not found. Check Rider ID, email, or phone.")
        token = issue_rider_token(rider.rider_id)
        payload = _serialize_rider(rider)
        payload["access_token"] = token
        payload["token_type"] = "bearer"
        return payload
    finally:
        db.close()


@router.get("/api/riders/{rider_id}/history")
def get_rider_history(
    rider_id: str,
    thread_id: Optional[str] = None,
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    """Returns rider profile, conversation threads, messages (15s TTL cache), tickets, and payouts."""
    canon_id = safe_canonical_rider_id(rider_id)
    authorize_rider_access(canon_id, authorization)

    req_thread = normalize_thread_id(thread_id) if thread_id else None
    cache_key = f"dispute_cache:rider_history:{canon_id}:{req_thread or 'all'}"
    cached = app_cache.get_json(cache_key)
    if cached is not None:
        return JSONResponse(content=cached, headers={"X-Cache": "HIT"})

    db = get_session_local()()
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
            t_id = normalize_thread_id(m.thread_id)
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


def _clear_runtime_state() -> Dict[str, Any]:
    """Clear settlements, ops disputes, chat messages, and trace steps while preserving base dataset."""
    new_salt = set_idempotency_salt()
    db = get_session_local()()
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


@router.post("/api/demo/reset", dependencies=[Depends(verify_ops_key)])
def reset_demo_state():
    """One-click demo reset: clears runtime state while preserving seeded riders, trips, and payout_lines."""
    return _clear_runtime_state()


@router.post("/reset")
def reset_runtime_state():
    """Resets runtime tables and settlements only when ALLOW_RESET=1 (otherwise 403)."""
    if os.environ.get("ALLOW_RESET") != "1":
        raise HTTPException(status_code=403, detail="Reset is disabled in this environment.")
    return _clear_runtime_state()
