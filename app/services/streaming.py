"""streaming.py — Shared chat persistence, citation collection, and SSE streaming service."""

from __future__ import annotations

import inspect
import json
import logging
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError

from app.agent.calculator import normalize_rider_id
from app.agent.core import process_dispute_message
from app.cache import invalidate_rider_cache
from app.db.models import ConversationMessage, TraceStep
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))


class MessageRequest(BaseModel):
    message_id: Optional[str] = None
    rider_id: str
    text: str
    received_at: str
    thread_id: Optional[str] = None


def get_session_local():
    """Resolve SessionLocal dynamically so test monkeypatches on app.main.SessionLocal remain effective."""
    main_mod = sys.modules.get("app.main")
    return getattr(main_mod, "SessionLocal", SessionLocal) if main_mod else SessionLocal


def _get_process_dispute_fn():
    """Resolve process_dispute_message dynamically so test/eval patches on app.main apply cleanly."""
    main_mod = sys.modules.get("app.main")
    return getattr(main_mod, "process_dispute_message", process_dispute_message) if main_mod else process_dispute_message


def safe_canonical_rider_id(raw_id: str) -> str:
    try:
        return normalize_rider_id(raw_id)
    except Exception:
        return str(raw_id).strip()


def normalize_thread_id(raw_thread_id: Optional[str]) -> str:
    val = (raw_thread_id or "").strip()
    return val if val else "default"


def sse_format(event_name: str, payload: Dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def claim_incoming_message(msg: MessageRequest, canonical_rid: str, norm_thread: str) -> Optional[str]:
    """Claim message_id before processing. Returns cached reply if duplicate, else None."""
    if not msg.message_id:
        return None
    session_cls = get_session_local()
    db = session_cls()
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
            poll_db = session_cls()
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


def persist_turn_reply(msg: MessageRequest, canonical_rid: str, norm_thread: str, ai_reply: str) -> Dict[str, Optional[int]]:
    """Persist reply_text and agent message row; returns persisted DB message IDs."""
    session_cls = get_session_local()
    db = session_cls()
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


def release_message_claim(message_id: Optional[str]) -> None:
    if not message_id:
        return
    session_cls = get_session_local()
    db = session_cls()
    try:
        db.query(ConversationMessage).filter(
            ConversationMessage.message_id == message_id
        ).delete()
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def invoke_agent(msg: MessageRequest, norm_thread: str) -> str:
    fn = _get_process_dispute_fn()
    kwargs: Dict[str, Any] = {
        "rider_id": msg.rider_id,
        "message": msg.text,
        "message_id": msg.message_id or "",
        "received_at": msg.received_at or "",
    }
    if msg.thread_id and "thread_id" in inspect.signature(fn).parameters:
        kwargs["thread_id"] = norm_thread
    return fn(**kwargs)


def collect_turn_citations(rider_id: str, since_trace_id: int) -> List[Dict[str, Any]]:
    """Collect structured settle_owed citations emitted after `since_trace_id` for a rider."""
    session_cls = get_session_local()
    db = session_cls()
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


def latest_trace_id_for_rider(rider_id: str) -> int:
    session_cls = get_session_local()
    db = session_cls()
    try:
        latest = db.query(TraceStep.id).filter(
            TraceStep.rider_id == rider_id
        ).order_by(TraceStep.id.desc()).first()
        return int(latest[0]) if latest else 0
    except Exception:
        return 0
    finally:
        db.close()


def handle_chat_message(msg: MessageRequest) -> Dict[str, Any]:
    """Process a single synchronous dispute message with message_id deduplication."""
    canonical_rid = safe_canonical_rider_id(msg.rider_id)
    norm_thread = normalize_thread_id(msg.thread_id)
    cached = claim_incoming_message(msg, canonical_rid, norm_thread)
    if cached is not None:
        return {"reply": cached, "citations": []}

    since_id = latest_trace_id_for_rider(canonical_rid)
    try:
        ai_reply = invoke_agent(msg, norm_thread)
        persist_turn_reply(msg, canonical_rid, norm_thread, ai_reply)
        citations = collect_turn_citations(canonical_rid, since_id)
        return {"reply": ai_reply, "citations": citations}
    except Exception as e:
        logger.error(f"Error handling message {msg.message_id}: {e}", exc_info=True)
        release_message_claim(msg.message_id)
        # Never return raw str(exception) to the client
        return {"reply": "Aapka message process karne mein takleef hui. Kripya thodi der baad dobara koshish karein."}


def stream_chat_response(msg: MessageRequest) -> StreamingResponse:
    """Build SSE StreamingResponse emitting processing stages, reply tokens, and citations."""
    canonical_rid = safe_canonical_rider_id(msg.rider_id)
    norm_thread = normalize_thread_id(msg.thread_id)
    session_cls = get_session_local()

    def event_generator():
        yield sse_format("status", {"stage": "validating", "label": "Checking trip & payout records..."})

        cached = claim_incoming_message(msg, canonical_rid, norm_thread)
        if cached is not None:
            for chunk in re.findall(r"\S+\s*", cached) or [cached]:
                yield sse_format("token", {"delta": chunk})
            yield sse_format("done", {"reply": cached, "thread_id": norm_thread, "dedup": True})
            return

        start_trace_id = latest_trace_id_for_rider(canonical_rid)
        last_trace_id = start_trace_id

        result_box: Dict[str, Any] = {}
        done_event = threading.Event()

        def worker():
            try:
                reply_text = invoke_agent(msg, norm_thread)
                ids = persist_turn_reply(msg, canonical_rid, norm_thread, reply_text)
                result_box["reply"] = reply_text
                result_box.update(ids)
            except Exception as exc:
                logger.error(f"Stream chat error for {msg.message_id}: {exc}", exc_info=True)
                release_message_claim(msg.message_id)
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
            poll_db = session_cls()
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
                        yield sse_format("status", {"stage": st.name, "label": label})
            except Exception:
                pass
            finally:
                poll_db.close()

            if not emitted_stages and (time.time() - start_wait) > 1.2:
                emitted_stages.add("policy_eval")
                yield sse_format("status", {"stage": "policy_eval", "label": "Evaluating 7-day & ₹200 policy rules..."})

        if "error" in result_box:
            yield sse_format("error", {"message": result_box["error"], "thread_id": norm_thread})
            return

        ai_reply = result_box.get("reply", "")
        citations = collect_turn_citations(canonical_rid, start_trace_id)
        tokens = re.findall(r"\S+\s*", ai_reply) or [ai_reply]
        for chunk in tokens:
            yield sse_format("token", {"delta": chunk})
            time.sleep(0.015)

        yield sse_format("done", {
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
