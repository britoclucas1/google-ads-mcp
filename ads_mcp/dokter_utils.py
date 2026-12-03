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
