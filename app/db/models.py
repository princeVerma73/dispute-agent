from sqlalchemy import Column, String, Float, Integer, Text, inspect, text
from app.db.session import Base, engine

class Rider(Base):
    __tablename__ = "riders"
    rider_id = Column(String, primary_key=True)
    name = Column(String)
    email = Column(String, nullable=True)
    phone = Column(String)
    city = Column(String)

class Trip(Base):
    __tablename__ = "trips"
    trip_id = Column(String, primary_key=True)
    rider_id = Column(String)
    date = Column(String)
    distance_km_raw = Column(Float)
    status = Column(String)
    surge_multiplier = Column(Float, default=1.0)

class PayoutLine(Base):
    __tablename__ = "payout_lines"
    line_id = Column(String, primary_key=True)
    rider_id = Column(String)
    trip_id = Column(String, nullable=True)
    amount = Column(Float)
    category = Column(String)
    date = Column(String)

class ConversationMessage(Base):
    __tablename__ = "conversation_messages"
    id = Column(Integer, primary_key=True, autoincrement=True)
    message_id = Column(String, unique=True, index=True)
    thread_id = Column(String, index=True, nullable=True)
    rider_id = Column(String, index=True)
    sender = Column(String)  # 'rider' or 'agent'
    text = Column(Text)
    created_at = Column(String)
    reply_text = Column(Text, nullable=True)  # cached reply for idempotency / dedup

class OpsDispute(Base):
    __tablename__ = "ops_disputes"
    id = Column(Integer, primary_key=True, autoincrement=True)
    dispute_id = Column(String, unique=True, index=True)  # e.g., 'op-001'
    rider_id = Column(String, index=True)
    trip_id = Column(String, nullable=True)
    type = Column(String, default="approval")  # 'approval' or 'escalation'
    amount = Column(Float, nullable=True)  # in rupees, null for escalations
    reason = Column(Text)
    status = Column(String, default="PENDING")  # 'PENDING', 'APPROVED', 'REJECTED'
    payout_ref = Column(String, nullable=True)
    admin_note = Column(Text, nullable=True)
    created_at = Column(String)

class TraceStep(Base):
    __tablename__ = "trace_steps"
    id = Column(Integer, primary_key=True, autoincrement=True)
    rider_id = Column(String, index=True)
    at = Column(String)  # ISO timestamp
    type = Column(String)  # 'message_in', 'tool_call', 'decision', 'reply', 'error'
    name = Column(String)
    input = Column(Text, nullable=True)  # JSON-encoded input or null
    output = Column(Text, nullable=True)  # JSON-encoded output or string

class Settlement(Base):
    __tablename__ = "settlements"
    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String, unique=True, index=True, nullable=False)
    rider_id = Column(String, index=True, nullable=False)
    kind = Column(String, nullable=False)
    amount = Column(Integer, nullable=False)
    channel = Column(String, nullable=True)  # 'autopay' | 'ops'
    status = Column(String, nullable=False)  # 'reserved' | 'paid' | 'queued' | 'rejected' | 'failed'
    ref = Column(String, nullable=True)
    paid_on = Column(String, nullable=True)  # IST day string (YYYY-MM-DD)
    created_at = Column(String, nullable=False)


class PolicyConfig(Base):
    __tablename__ = "policy_configs"
    id = Column(Integer, primary_key=True, default=1)
    auto_payout_cap_inr = Column(Float, nullable=False, default=200.0)
    max_auto_payouts_per_ist_day = Column(Integer, nullable=False, default=1)
    dispute_window_days = Column(Integer, nullable=False, default=7)
    daily_incentive_order_threshold = Column(Integer, nullable=False, default=12)
    updated_at = Column(String, nullable=True)


def init_db():
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        inspector = inspect(conn)
        table_names = set(inspector.get_table_names())
        if "riders" in table_names:
            existing_cols = {col["name"] for col in inspector.get_columns("riders")}
            if "email" not in existing_cols:
                conn.execute(text("ALTER TABLE riders ADD COLUMN email VARCHAR"))
        if "conversation_messages" in table_names:
            msg_cols = {col["name"] for col in inspector.get_columns("conversation_messages")}
            if "thread_id" not in msg_cols:
                conn.execute(text("ALTER TABLE conversation_messages ADD COLUMN thread_id VARCHAR"))
        if "ops_disputes" in table_names:
            ops_cols = {col["name"] for col in inspector.get_columns("ops_disputes")}
            if "payout_ref" not in ops_cols:
                conn.execute(text("ALTER TABLE ops_disputes ADD COLUMN payout_ref VARCHAR"))
            if "admin_note" not in ops_cols:
                conn.execute(text("ALTER TABLE ops_disputes ADD COLUMN admin_note TEXT"))
        if "policy_configs" in table_names:
            count_row = conn.execute(text("SELECT COUNT(*) FROM policy_configs")).scalar()
            if not count_row:
                conn.execute(
                    text(
                        "INSERT INTO policy_configs "
                        "(id, auto_payout_cap_inr, max_auto_payouts_per_ist_day, dispute_window_days, daily_incentive_order_threshold) "
                        "VALUES (1, 200.0, 1, 7, 12)"
                    )
                )