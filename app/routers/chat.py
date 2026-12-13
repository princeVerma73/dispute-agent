"""chat.py — Rider dispute messaging and SSE streaming routes."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Header

from app.auth import authorize_rider_access
from app.services.streaming import (
    MessageRequest,
    handle_chat_message,
    stream_chat_response,
)

router = APIRouter()


@router.post("/messages")
def receive_message(msg: MessageRequest):
    """Primary webhook messaging endpoint with atomic message_id deduplication."""
    return handle_chat_message(msg)


@router.post("/api/chat")
def api_chat_message(
    msg: MessageRequest,
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    """Portal chat endpoint enforcing bearer auth when DEMO_AUTH_BYPASS=0."""
    authorize_rider_access(msg.rider_id, authorization)
    return handle_chat_message(msg)


@router.post("/api/chat/stream")
def stream_chat_message(
    msg: MessageRequest,
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    """SSE endpoint streaming live processing stages and progressive reply tokens."""
    authorize_rider_access(msg.rider_id, authorization)
    return stream_chat_response(msg)
