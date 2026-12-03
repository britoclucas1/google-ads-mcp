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

"""Append-only on-disk log of every change committed by the write tools.

Added in the Dokter fork. Each committed (or failed) mutation becomes one JSON
line in ``GOOGLE_ADS_MCP_CHANGE_LOG`` (default
``/var/log/google-ads-mcp/alteracoes.jsonl``) with the date, account, item and
the values before and after. Proposals (``validate_only=True``) are never
logged: nothing changed.
"""

from collections.abc import Mapping
from datetime import datetime, timezone
import json
import logging
import os
import threading
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

CHANGE_LOG_ENV_VAR = "GOOGLE_ADS_MCP_CHANGE_LOG"
DEFAULT_CHANGE_LOG_PATH = "/var/log/google-ads-mcp/alteracoes.jsonl"
_BRT = ZoneInfo("America/Sao_Paulo")
_lock = threading.Lock()


def change_log_path() -> str:
    return os.environ.get(CHANGE_LOG_ENV_VAR) or DEFAULT_CHANGE_LOG_PATH


def _current_user_email() -> str | None:
    """Best-effort e-mail of the authenticated user (remote OAuth mode only)."""
    try:
        from fastmcp.server.dependencies import get_access_token

        token = get_access_token()
        if token is None:
            return None
        claims = getattr(token, "claims", None) or {}
        email = claims.get("email")
        return str(email) if email else None
    except Exception:  # noqa: BLE001 — never block a change because of the log
        return None


def record_change(
    *,
    tool: str,
    customer_id: str,
    item: str,
    before: Mapping[str, Any] | str | None,
    after: Mapping[str, Any] | str | None,
    result: str,
    status: str = "aplicado",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Appends one change to the on-disk log and returns the written entry.

    A failure to write is logged as an error but never raised: the change has
    already been made in Google Ads, and hiding that from the user would be
    worse than a missing log line.
    """
    moment = now or datetime.now(timezone.utc)
    entry: dict[str, Any] = {
        "data_utc": moment.astimezone(timezone.utc).isoformat(
            timespec="seconds"
        ),
        "data_brt": moment.astimezone(_BRT).strftime("%d/%m/%Y %H:%M:%S"),
        "ferramenta": tool,
        "conta": customer_id,
        "item": item,
        "antes": before,
        "depois": after,
        "situacao": status,
        "resultado": result,
        "usuario": _current_user_email(),
    }
    path = change_log_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True)
        with _lock, open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        logger.error("Could not write change log %s: %s", path, exc)
    return entry


def read_changes(
    limit: int = 50, customer_id: str | None = None
) -> list[dict[str, Any]]:
    """Returns the most recent log entries (newest first)."""
    path = change_log_path()
    if not os.path.exists(path):
        return []
    entries: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if customer_id and entry.get("conta") != customer_id:
                continue
            entries.append(entry)
    entries.reverse()
    return entries[: max(1, limit)]
