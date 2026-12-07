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

"""Read-only access to the Dokter fork's on-disk change log."""

from typing import Any

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from ads_mcp import change_log
from ads_mcp import dokter_utils as du

changes_mcp = FastMCP("changes")


@changes_mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def list_recent_changes(
    customer_id: str | int | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Lists the changes this server applied, newest first.

    Covers negatives, keyword status, new keywords, negative keyword lists (created,
    terms added, applied to campaigns), dismissed recommendations, asset links,
    campaign/ad group/ad status, CPC bids, campaign bid targets, budgets, applied
    recommendations, new responsive search ads, ad schedule, locations and device
    bid adjustments, new campaigns and removals (with how the item was).

    Only changes made through this server's write tools are listed (date in UTC and
    Brasília time, account, item, before, after, user). Proposals that were never
    applied are not listed.

    Args:
        customer_id: Optional account to filter by (digits).
        limit: How many entries to return (default 30, at most 500).
    """
    cid = du.require_id(customer_id, "customer_id") if customer_id else None
    return change_log.read_changes(
        limit=min(max(limit, 1), 500), customer_id=cid
    )
