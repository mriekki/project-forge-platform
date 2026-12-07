"""Read the native personal GitHub AI usage CSV, separately from Forge usage.

No account credentials, network requests, raw user names or repository fields
are retained. The source is account-wide, not a VS Code or Project bill.
"""

from __future__ import annotations

import csv
import io
import re
from decimal import Decimal, localcontext

from reporting import MAX_BYTES, MAX_ROWS, UsageError, _day, _label

REQUIRED = {
    "date", "product", "sku", "model", "unit_type",
    "quantity", "gross_amount", "discount_amount", "net_amount",
}
AMOUNTS = ("quantity", "gross_amount", "discount_amount", "net_amount")
TOKENS = ("input", "output", "cache_read", "cache_write")
CREDITS = {"credits", "ai credits", "ai_credits", "aic"}
DECIMAL = re.compile(r"[0-9]{1,18}(?:\.[0-9]{1,18})?")
CURRENCY = re.compile(r"[A-Z]{3}")


def _decimal(value: str, *, integer: bool = False) -> Decimal | None:
    if value == "":
        return None
    if not DECIMAL.fullmatch(value) or (integer and "." in value):
        raise UsageError("Invalid nonnegative billing metric")
    return Decimal(value)


def _add(row: dict, field: str, value: Decimal | None) -> None:
    metric = row[field]
    if value is None:
        metric["missing"] += 1
    else:
        metric["known"] += 1
        with localcontext() as context:
            context.prec = 64
            metric["total"] = format(Decimal(metric["total"] or "0") + value, "f")


def parse_personal_ai_usage_csv(payload: bytes, *, start: str, end: str) -> dict:
    """Normalize one explicitly selected account report, not a new billing authority.

    The supplied period is the selected native report period (UTC, end exclusive).
    Do not infer it from the first or last nonzero row. Replace overlapping imports
    explicitly in the calling storage layer rather than adding snapshots together.
    """
    if not isinstance(payload, bytes) or len(payload) > MAX_BYTES:
        raise UsageError("Invalid or oversized billing report")
    first, last = _day(start), _day(end)
    if first >= last or (last - first).days > 31:
        raise UsageError("Expected a native AI usage reporting period of up to 31 days")
    try:
        reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
        fields = reader.fieldnames or []
        if len(fields) != len(set(fields)) or not REQUIRED.issubset(fields):
            raise UsageError("Unsupported AI usage CSV header")
        rows: dict[tuple, dict] = {}
        excluded = 0
        # Identity values are only compared transiently to reject accidentally
        # selected multi-user files. Never store or expose these values.
        users: set[str] = set()
        for index, raw in enumerate(reader, start=1):
            if index > MAX_ROWS or None in raw or any(value is None for value in raw.values()):
                raise UsageError("Invalid or oversized AI usage report")
            if not first <= _day(raw["date"]) < last:
                raise UsageError("Billing observation outside selected period")
            # This is the personal Copilot credit view, not an organization
            # billing report, a premium-request estimate or other GitHub product.
            if (
                raw["product"].strip().casefold() not in {"copilot", "github copilot"}
                or raw.get("organization", "").strip()
                or raw.get("app_client_id", "").strip()
            ):
                excluded += 1
                continue
            if raw["unit_type"].strip().casefold() not in CREDITS:
                raise UsageError("Unsupported personal Copilot billing unit; verify native AI usage CSV")
            identity = raw.get("user_id", "").strip() or raw.get("username", "").strip()
            if identity:
                users.add(identity)
                if len(users) > 1:
                    raise UsageError("Expected a single personal account report")
            model = raw["model"].strip() or None
            if model is not None:
                _label(model)
            currency = raw.get("currency", "").strip().upper() or None
            if currency is not None and not CURRENCY.fullmatch(currency):
                raise UsageError("Invalid report currency")
            key = raw["date"], model, currency
            if key not in rows:
                rows[key] = {
                    "day": raw["date"],
                    "model": model,
                    "currency": currency,
                    **{field: {"total": None, "known": 0, "missing": 0} for field in (*AMOUNTS, *TOKENS)},
                }
            row = rows[key]
            for field in AMOUNTS:
                _add(row, field, _decimal(raw[field].strip()))
            for field in TOKENS:
                _add(row, field, _decimal(raw.get(field, "").strip(), integer=True))
        return {
            "source": "github-native-ai-usage-csv",
            "scope": "personal-account-copilot-credits-not-project-attributed",
            "start": start,
            "end": end,
            "excluded_rows": excluded,
            "rows": [rows[key] for key in sorted(rows, key=lambda k: tuple(v or "" for v in k))],
        }
    except (UnicodeError, csv.Error):
        raise UsageError("Invalid AI usage CSV") from None
