import logging
import os
import re
from typing import Any, Dict, List
import pandas as pd
from app.db.session import SessionLocal
from app.db.models import init_db, Rider, Trip, PayoutLine
from app.agent.calculator import normalize_rider_id, to_ist_date
from app.cache import app_cache

logger = logging.getLogger(__name__)

BATCH_SIZE = 1000


def _insert_in_batches(db, model, mappings: List[Dict[str, Any]], batch_size: int = BATCH_SIZE) -> None:
    """Bulk-insert ORM mapping dictionaries in bounded batches for fast startup seeding."""
    for start in range(0, len(mappings), batch_size):
        db.bulk_insert_mappings(model, mappings[start : start + batch_size])


def _prepare_rider_mappings(data_dir: str) -> List[Dict[str, Any]]:
    riders_path = os.path.join(data_dir, "riders.csv")
    if not os.path.exists(riders_path):
        return []
    df_riders = pd.read_csv(riders_path)
    df_riders["rider_id"] = df_riders["rider_id"].apply(lambda x: normalize_rider_id(str(x)))
    df_riders.drop_duplicates(subset=["rider_id"], inplace=True)

    mappings: List[Dict[str, Any]] = []
    for row in df_riders.to_dict(orient="records"):
        canon_id = str(row.get("rider_id"))
        raw_email = row.get("email")
        email_val = (
            str(raw_email).strip()
            if pd.notna(raw_email) and str(raw_email).strip()
            else f"{canon_id.lower()}@rider.local"
        )
        raw_phone = row.get("phone")
        if pd.notna(raw_phone) and str(raw_phone).strip():
            phone_val = str(raw_phone).strip()
        else:
            rider_num = int(re.sub(r"\D", "", canon_id) or 0)
            phone_val = f"+9198000{rider_num:05d}"

        mappings.append({
            "rider_id": canon_id,
            "name": str(row.get("name", "")),
            "email": email_val,
            "phone": phone_val,
            "city": str(row.get("city", "")),
        })
    return mappings


def _prepare_trip_mappings(data_dir: str) -> List[Dict[str, Any]]:
    trips_path = os.path.join(data_dir, "trips.csv")
    if not os.path.exists(trips_path):
        return []
    df_trips = pd.read_csv(trips_path)
    df_trips["rider_id"] = df_trips["rider_id"].apply(lambda x: normalize_rider_id(str(x)))

    # Check for duplicate trip_ids and log a warning if duplicate rows differ
    dup_mask = df_trips.duplicated(subset=["trip_id"], keep=False)
    if dup_mask.any():
        dup_df = df_trips[dup_mask]
        for tid, group in dup_df.groupby("trip_id"):
            non_id_cols = [c for c in group.columns if c != "trip_id"]
            if group[non_id_cols].drop_duplicates().shape[0] > 1:
                logger.warning(
                    f"Duplicate rows for trip_id {tid} have differing data: {group.to_dict(orient='records')}"
                )

    # Dedupe trips on trip_id only
    df_trips.drop_duplicates(subset=["trip_id"], keep="first", inplace=True)

    mappings: List[Dict[str, Any]] = []
    for row in df_trips.to_dict(orient="records"):
        raw_ts = str(row.get("started_at") or row.get("date", ""))
        ist_day = to_ist_date(raw_ts)
        # Raw unconverted distance from CSV (normalize_distance called at calculation time)
        raw_dist = float(row.get("distance_km", 0.0))
        surge = float(row.get("surge_multiplier", 1.0))
        status = str(row.get("status", ""))

        mappings.append({
            "trip_id": str(row.get("trip_id")),
            "rider_id": str(row.get("rider_id")),
            "date": ist_day,
            "distance_km_raw": raw_dist,
            "status": status,
            "surge_multiplier": surge,
        })
    return mappings


def _prepare_payout_mappings(data_dir: str) -> List[Dict[str, Any]]:
    payout_path = os.path.join(data_dir, "payout_lines.csv")
    if not os.path.exists(payout_path):
        return []
    df_payout = pd.read_csv(payout_path)
    df_payout["rider_id"] = df_payout["rider_id"].apply(lambda x: normalize_rider_id(str(x)))
    df_payout.drop_duplicates(subset=["line_id"], inplace=True)

    mappings: List[Dict[str, Any]] = []
    for row in df_payout.to_dict(orient="records"):
        cat = str(row.get("line_type") or row.get("category", ""))
        date_val = str(row.get("payout_date") or row.get("date", ""))
        mappings.append({
            "line_id": str(row.get("line_id")),
            "rider_id": str(row.get("rider_id")),
            "trip_id": str(row.get("trip_id")) if pd.notna(row.get("trip_id")) else None,
            "amount": float(row.get("amount", 0.0)),
            "category": cat,
            "date": date_val,
        })
    return mappings


def seed_database():
    init_db()
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    data_dir = os.path.join(base_dir, "data")

    rider_rows = _prepare_rider_mappings(data_dir)
    trip_rows = _prepare_trip_mappings(data_dir)
    payout_rows = _prepare_payout_mappings(data_dir)

    db = SessionLocal()
    try:
        existing_riders = db.query(Rider).count()
        existing_trips = db.query(Trip).count()
        existing_payouts = db.query(PayoutLine).count()

        if (
            existing_riders >= len(rider_rows)
            and existing_trips >= len(trip_rows)
            and existing_payouts >= len(payout_rows)
            and (existing_riders > 0 or len(rider_rows) == 0)
        ):
            print("Database already seeded. Skipping.")
            return

        if existing_riders > 0 or existing_trips > 0 or existing_payouts > 0:
            logger.warning(
                f"Partial or mismatched seed detected "
                f"(riders={existing_riders}/{len(rider_rows)}, "
                f"trips={existing_trips}/{len(trip_rows)}, "
                f"payout_lines={existing_payouts}/{len(payout_rows)}); "
                "clearing partial rows before bulk re-seeding."
            )
            db.query(PayoutLine).delete()
            db.query(Trip).delete()
            db.query(Rider).delete()
            db.commit()

        _insert_in_batches(db, Rider, rider_rows)
        _insert_in_batches(db, Trip, trip_rows)
        _insert_in_batches(db, PayoutLine, payout_rows)
        db.commit()
        app_cache.clear()
        print("Database seeding completed successfully.")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    seed_database()