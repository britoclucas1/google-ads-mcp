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

"""Dokter fork: restrict tool calls to the team's Google accounts.

``GOOGLE_ADS_MCP_ALLOWED_EMAILS`` is a comma-separated list of e-mails and/or
``@domain`` entries. Unset or empty = no restriction (anyone who logs in with
Google can call the tools, limited to the Ads accounts that Google login can see).
It is read on every call, so turning it on needs only a restart, not a new login.
"""

import logging
import os
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware

ALLOWED_EMAILS_ENV_VAR = "GOOGLE_ADS_MCP_ALLOWED_EMAILS"
logger = logging.getLogger(__name__)


def allowed_entries() -> list[str]:
    raw = os.environ.get(ALLOWED_EMAILS_ENV_VAR, "")
    return [e.strip().lower() for e in raw.split(",") if e.strip()]


def is_allowed(email: str | None, entries: list[str]) -> bool:
    if not entries:
        return True
    if not email:
        return False
    email = email.strip().lower()
    domain = "@" + email.rsplit("@", 1)[-1] if "@" in email else ""
    return email in entries or (bool(domain) and domain in entries)


def _current_email() -> str | None:
    try:
        from fastmcp.server.dependencies import get_access_token

        token = get_access_token()
    except Exception:  # pylint: disable=broad-except
        return None
    claims = getattr(token, "claims", None) or {}
    email = claims.get("email")
    return str(email) if email else None


class AllowedEmailsMiddleware(Middleware):
    """Refuses tool calls from Google accounts outside the allow-list."""

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        entries = allowed_entries()
        if entries:
            email = _current_email()
            if not is_allowed(email, entries):
                logger.warning("[acesso] recusado para %s", email or "(sem e-mail)")
                raise ToolError(
                    "Acesso negado: esta conta Google não está liberada neste conector."
                )
        return await call_next(context)
