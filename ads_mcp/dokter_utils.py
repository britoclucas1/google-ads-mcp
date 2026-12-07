# Copyright 2026 Google LLC.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Small helpers shared by the Dokter fork's write tools."""

import json
from typing import Any

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp import utils


def run_query(ga_service: Any, customer_id: str, query: str) -> list[Any]:
    """Runs a GAQL query with search_stream and returns the raw rows."""
    utils.logger.info(f"ads_mcp.dokter query {query}")
    try:
        rows: list[Any] = []
        for batch in ga_service.search_stream(
            customer_id=customer_id, query=query
        ):
            rows.extend(batch.results)
        return rows
    except GoogleAdsException as ex:
        raise ToolError(utils.format_google_ads_error(ex)) from ex


def enum_name(value: Any) -> str:
    """Name of a proto-plus enum value ('PAUSED'), or str() of anything else."""
    return str(getattr(value, "name", value))


def require_id(value: str | int | None, field: str) -> str:
    """Digits-only id or a ToolError naming the field."""
    cleaned = "".join(ch for ch in str(value or "") if ch.isdigit())
    if not cleaned:
        raise ToolError(f"Error: '{field}' must contain digits.")
    return cleaned


def gaql_string(text: str) -> str:
    """Quotes a value for a GAQL string literal."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def with_summary(proposal_json: str, summary: str, **extra: Any) -> str:
    """Adds a one-line human summary (and extra keys) to a proposal response."""
    payload = json.loads(proposal_json)
    payload = {"summary": summary, **extra, **payload}
    return json.dumps(payload, indent=2, ensure_ascii=False)


def micros_to_amount(micros: int) -> str:
    return f"{micros / 1_000_000:.2f}"


def parse_pair(raw: Any, what: str) -> str:
    """'{parent_id}~{child_id}' with digits on both sides, or a ToolError."""
    parts = str(raw).strip().split("~")
    if len(parts) != 2 or not all(p.strip().isdigit() for p in parts):
        raise ToolError(
            f"Error: '{raw}' is not in '{what}' format."
        )
    return f"{parts[0].strip()}~{parts[1].strip()}"


def unique_ids(values: Any, field: str) -> list[str]:
    """Digits-only ids, in order, without repetition."""
    out: list[str] = []
    for raw in values or []:
        value = require_id(raw, field)
        if value not in out:
            out.append(value)
    return out


def amount_to_micros(amount: Any, field: str) -> int:
    """Positive amount in the account currency, rounded to cents, in micros."""
    from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

    try:
        value = Decimal(str(amount)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, ValueError) as exc:
        raise ToolError(
            f"Error: '{amount}' is not a valid amount for '{field}' (use e.g. 2 or 1.50)."
        ) from exc
    if value <= 0:
        raise ToolError(f"Error: '{field}' must be greater than zero.")
    return int(value * 1_000_000)


def percent_change(before_micros: int, after_micros: int) -> str:
    if not before_micros:
        return "n/a"
    return f"{(after_micros - before_micros) / before_micros * 100:+.1f}%"
