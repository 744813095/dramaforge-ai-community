"""横屏动作视频的持久回执。临时 .task 用于续查，历史只保留必要的来源和账单字段。"""
import hashlib
import re
import uuid
from decimal import Decimal

from ...ai.providers.video_provider import video_account_key
from .tasks import _conn, _safe_task_value, _utc_now


def receipt_key(provider, query_id):
    if query_id:
        source = f"{video_account_key(provider)}:{query_id}"
        return hashlib.sha256(source.encode()).hexdigest()
    return uuid.uuid4().hex


def _file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _reported_price(result):
    # Only an explicit amount AND currency in a billing envelope is evidence of cost.
    envelopes = [result, result.get("raw")] if isinstance(result, dict) else []
    for envelope in envelopes:
        billing = envelope.get("billing") if isinstance(envelope, dict) else None
        if not isinstance(billing, dict):
            continue
        amount = str(billing.get("amount", ""))
        currency = str(billing.get("currency", "")).upper()
        if not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,12})?", amount) or not re.fullmatch(r"[A-Z]{3}", currency):
            continue
        return amount, currency
    return None, None


def record_video_event(sb, run_id, kind, *, provider=None, query_id=None, receipt=None, inputs=None,
                       clip=None, response=None):
    config = getattr(provider, "config", None)
    secret = getattr(config, "api_key", "") or ""
    def identifier(value):
        value = str(value or "")
        if not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,200}", value) or "://" in value or (secret and value == secret):
            return None
        return _safe_task_value(value)

    provider_name = identifier(getattr(config, "provider", None))
    model = identifier(getattr(config, "model", None))
    config_id = getattr(config, "config_id", None)
    if not isinstance(config_id, int):
        config_id = None
    provider_id = identifier(query_id)
    asset_hash = _file_digest(clip) if clip else None
    asset_name = hashlib.sha256(clip.name.encode()).hexdigest() if clip else None
    amount, currency = _reported_price(response)
    with _conn() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS comic_video_events (
            id INTEGER PRIMARY KEY, episode_id INTEGER NOT NULL, shot_number INTEGER NOT NULL, run_id TEXT,
            kind TEXT NOT NULL, recorded_at TEXT NOT NULL, receipt TEXT, provider_task_id TEXT,
            provider TEXT, model TEXT, config_id INTEGER, inputs TEXT, asset_sha256 TEXT, asset_name TEXT,
            billing_amount TEXT, billing_currency TEXT)""")
        if kind == "resumed" and provider_id:
            original = conn.execute("""SELECT receipt FROM comic_video_events WHERE episode_id=? AND shot_number=?
                                       AND inputs=? AND provider_task_id=? AND kind IN ('accepted','resumed')
                                       ORDER BY id DESC LIMIT 1""",
                                    (sb.episode_id, sb.shot_number, inputs, provider_id)).fetchone()
            if original:
                receipt = original["receipt"]
        if kind in ("reused", "recovered") and asset_hash:
            source = conn.execute("""SELECT receipt, provider_task_id, provider, model, config_id, inputs
                                     FROM comic_video_events WHERE episode_id=? AND shot_number=?
                                     AND kind='completed' AND asset_sha256=? AND asset_name=? ORDER BY id DESC LIMIT 1""",
                                  (sb.episode_id, sb.shot_number, asset_hash, asset_name)).fetchone()
            if source:
                receipt, provider_id, provider_name, model, config_id, inputs = tuple(source)
        conn.execute("""INSERT INTO comic_video_events
            (episode_id, shot_number, run_id, kind, recorded_at, receipt, provider_task_id,
             provider, model, config_id, inputs, asset_sha256, asset_name, billing_amount, billing_currency)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                sb.episode_id, sb.shot_number, run_id, kind, _utc_now(), receipt, provider_id,
                provider_name, model, config_id, inputs, asset_hash, asset_name, amount, currency,
            ))
    return receipt


def episode_video_receipts(episode_id):
    with _conn() as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='comic_video_events'").fetchone()
        events = [] if not exists else [dict(row) for row in conn.execute(
            """SELECT shot_number,run_id,kind,recorded_at,receipt,provider_task_id,provider,model,
                      config_id,inputs,asset_sha256,billing_amount,billing_currency
               FROM comic_video_events WHERE episode_id=? ORDER BY id""", (episode_id,))]
    # A legacy .task proves upstream acceptance, but its original acceptance time is unknown.
    receipts = {e["receipt"] for e in events if e["receipt"] and e["kind"] in ("accepted", "direct", "resumed")}
    legacy = receipts - {e["receipt"] for e in events if e["kind"] in ("accepted", "direct")}
    priced = {e["receipt"]: (e["billing_amount"], e["billing_currency"]) for e in events
              if e["receipt"] in receipts and e["billing_amount"] is not None}
    totals = {}
    for amount, currency in priced.values():
        totals[currency] = totals.get(currency, Decimal(0)) + Decimal(amount)
    return {
        "accepted": len(receipts), "legacy_receipts": len(legacy),
        "direct_outputs": sum(e["kind"] == "direct" for e in events),
        "reuses": sum(e["kind"] in ("reused", "recovered") for e in events),
        "resumptions": sum(e["kind"] == "resumed" for e in events),
        "priced": len(priced), "reported_costs": {k: str(v) for k, v in totals.items()}, "events": events,
    }
