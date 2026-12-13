"""ops.py — Operations Case Manager, observability metrics, trace inspection, and policy routes."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import or_

from app.agent.calculator import audit_trip, normalize_distance
from app.agent.ops_actions import approve as ops_approve, reject as ops_reject
from app.auth import verify_ops_key
from app.db.models import OpsDispute, PayoutLine, Rider, Settlement, TraceStep, Trip
from app.services.policy import get_active_policy, update_active_policy
from app.services.streaming import IST, get_session_local

router = APIRouter()


class RejectRequest(BaseModel):
    reason: Optional[str] = ""


class PolicyUpdateRequest(BaseModel):
    auto_payout_cap_inr: Optional[float] = None
    max_auto_payouts_per_ist_day: Optional[int] = None
    dispute_window_days: Optional[int] = None
    daily_incentive_order_threshold: Optional[int] = None


def _serialize_rider(rider: Rider) -> Dict[str, Any]:
    return {
        "rider_id": rider.rider_id,
        "name": rider.name,
        "email": rider.email,
        "phone": rider.phone,
        "city": rider.city,
    }


def _build_math_breakdown(db, dispute: OpsDispute) -> List[str]:
    settlements = db.query(Settlement).filter(Settlement.ref == dispute.dispute_id).all()
    lines: List[str] = []
    for s in settlements:
        if s.kind == "incentive":
            day = s.key.split(":", 1)[1] if ":" in s.key else ""
            lines.append(f"Daily incentive ({day}): completed trips threshold -> ₹{s.amount} owed")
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


@router.get("/trace/{rider_id}", dependencies=[Depends(verify_ops_key)])
def get_trace(rider_id: str):
    """Returns the ordered list of trace steps for a specific rider."""
    db = get_session_local()()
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


@router.get("/ops/pending", dependencies=[Depends(verify_ops_key)])
def get_ops_pending():
    """Returns pending ops items enriched with rider details and math breakdown."""
    db = get_session_local()()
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


@router.get("/api/ops/tickets", dependencies=[Depends(verify_ops_key)])
def get_ops_tickets():
    """Returns Ops disputes and auto-paid settlements with rider details and math breakdown."""
    db = get_session_local()()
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


@router.get("/api/ops/metrics", dependencies=[Depends(verify_ops_key)])
def get_ops_metrics():
    """Returns live observability KPIs from settlements, ops_disputes, and trace_steps."""
    db = get_session_local()()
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


@router.get("/api/ops/policy", dependencies=[Depends(verify_ops_key)])
def read_ops_policy():
    """Return active database-backed policy thresholds."""
    return get_active_policy()


@router.patch("/api/ops/policy", dependencies=[Depends(verify_ops_key)])
def patch_ops_policy(body: PolicyUpdateRequest):
    """Update active payout policy thresholds and invalidate cached policy config."""
    try:
        return update_active_policy(body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/api/ops/data-preview/{table_name}", dependencies=[Depends(verify_ops_key)])
def get_ops_data_preview(table_name: str, q: Optional[str] = None):
    """Returns top 20 deterministically sorted records plus total_count/matched_count with optional ?q= search."""
    db = get_session_local()()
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


@router.post("/ops/pending/{dispute_id}/approve", dependencies=[Depends(verify_ops_key)])
@router.post("/api/ops/disputes/{dispute_id}/approve", dependencies=[Depends(verify_ops_key)])
def approve_ops_dispute(dispute_id: str):
    """Approves a pending item via ops_actions.approve (idempotent, PaySwift key 'ops-approve-...')."""
    res = ops_approve(dispute_id)
    if res.get("status") == "error" and "not found" in res.get("message", "").lower():
        raise HTTPException(status_code=404, detail=res["message"])
    return res


@router.post("/ops/pending/{dispute_id}/reject", dependencies=[Depends(verify_ops_key)])
@router.post("/api/ops/disputes/{dispute_id}/reject", dependencies=[Depends(verify_ops_key)])
def reject_ops_dispute(dispute_id: str, body: Optional[RejectRequest] = Body(default=None)):
    """Rejects a pending item via ops_actions.reject and marks settlements rejected."""
    reason = (body.reason or "").strip() if body else ""
    res = ops_reject(dispute_id, reason=reason)
    if res.get("status") == "error" and "not found" in res.get("message", "").lower():
        raise HTTPException(status_code=404, detail=res["message"])
    return res
