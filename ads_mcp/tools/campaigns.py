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

"""Status tool added in the Dokter fork: pause or re-enable campaigns, ad groups and ads.

Only the ``status`` field changes (PAUSED <-> ENABLED); nothing is removed.
"""

from enum import Enum
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import change_log
from ads_mcp import dokter_utils as du
from ads_mcp import propose_and_confirm as pac
import ads_mcp.utils as utils

campaigns_mcp = FastMCP("campaigns")

MAX_ITEMS_PER_CALL = 200


class StatusLevel(str, Enum):
    CAMPAIGN = "CAMPAIGN"
    AD_GROUP = "AD_GROUP"
    AD = "AD"


class EntityStatus(str, Enum):
    PAUSED = "PAUSED"
    ENABLED = "ENABLED"


def _value(v: Enum | str) -> str:
    return (v.value if isinstance(v, Enum) else str(v)).strip().upper()


def _first_headline(ad: Any) -> str:
    try:
        heads = list(ad.responsive_search_ad.headlines)
    except AttributeError:
        heads = []
    return heads[0].text if heads else ""


@campaigns_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def set_status(
    customer_id: str | int,
    level: StatusLevel,
    ids: list[str | int],
    status: EntityStatus,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Pauses or re-enables campaigns, ad groups or ads (only the status changes).

    Items already in the requested status are skipped and reported. Removed items are
    refused. Every committed change is written to the change log with the status
    before and after. Pausing a campaign stops all of its ads.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool reads the current status,
       validates the change without applying it and returns a `summary`,
       `change_items` (before -> after) and a `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`. If a status changed in between, the
       checksum no longer matches and nothing is applied.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        level: 'CAMPAIGN', 'AD_GROUP' or 'AD'.
        ids: Campaign IDs, ad group IDs, or ads as '{ad_group_id}~{ad_id}'
            (from ad_group_ad: ad_group.id and ad_group_ad.ad.id). Up to 200 per call.
        status: 'PAUSED' to pause or 'ENABLED' to re-enable.
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only simulates and proposes. False commits and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    level_v = _value(level)
    status_v = _value(status)
    if level_v not in StatusLevel.__members__:
        raise ToolError("Error: 'level' must be 'CAMPAIGN', 'AD_GROUP' or 'AD'.")
    if status_v not in EntityStatus.__members__:
        raise ToolError("Error: 'status' must be 'PAUSED' or 'ENABLED'.")
    if level_v == "AD":
        keys: list[str] = []
        for raw in ids or []:
            key = du.parse_pair(raw, "{ad_group_id}~{ad_id}")
            if key not in keys:
                keys.append(key)
    else:
        keys = du.unique_ids(ids, "ids")
    if not keys:
        raise ToolError("Error: 'ids' must contain at least one item.")
    if len(keys) > MAX_ITEMS_PER_CALL:
        raise ToolError(f"Error: at most {MAX_ITEMS_PER_CALL} items per call.")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")

    rows_by_key: dict[str, Any] = {}
    if level_v == "CAMPAIGN":
        for r in du.run_query(
            ga_service, cid,
            "SELECT campaign.id, campaign.name, campaign.status FROM campaign "
            f"WHERE campaign.id IN ({', '.join(keys)})",
        ):
            rows_by_key[str(r.campaign.id)] = (
                r.campaign.status, f'Campanha "{r.campaign.name}" ({r.campaign.id})'
            )
    elif level_v == "AD_GROUP":
        for r in du.run_query(
            ga_service, cid,
            "SELECT ad_group.id, ad_group.name, ad_group.status, campaign.name "
            f"FROM ad_group WHERE ad_group.id IN ({', '.join(keys)})",
        ):
            rows_by_key[str(r.ad_group.id)] = (
                r.ad_group.status,
                f'Grupo "{r.ad_group.name}" ({r.ad_group.id}) da campanha "{r.campaign.name}"',
            )
    else:
        names = [f"customers/{cid}/adGroupAds/{k}" for k in keys]
        for r in du.run_query(
            ga_service, cid,
            "SELECT ad_group_ad.resource_name, ad_group_ad.status, ad_group_ad.ad.id, "
            "ad_group_ad.ad.type, ad_group_ad.ad.responsive_search_ad.headlines, "
            "ad_group.id, ad_group.name, campaign.name FROM ad_group_ad "
            "WHERE ad_group_ad.resource_name IN ("
            + ", ".join(du.gaql_string(n) for n in names) + ")",
        ):
            key = f"{r.ad_group.id}~{r.ad_group_ad.ad.id}"
            head = _first_headline(r.ad_group_ad.ad)
            rows_by_key[key] = (
                r.ad_group_ad.status,
                f"Anúncio {du.enum_name(r.ad_group_ad.ad.type_)}"
                + (f' "{head}"' if head else "")
                + f' ({key}) — grupo "{r.ad_group.name}", campanha "{r.campaign.name}"',
            )
    missing = [k for k in keys if k not in rows_by_key]
    if missing:
        raise ToolError(f"Error: not found in account {cid}: {', '.join(missing)}.")

    current: dict[str, str] = {}
    to_change: list[str] = []
    unchanged: list[str] = []
    for k in keys:
        before = du.enum_name(rows_by_key[k][0])
        if before == "REMOVED":
            raise ToolError(f"Error: {rows_by_key[k][1]} was removed.")
        current[k] = before
        (unchanged if before == status_v else to_change).append(k)
    if not to_change:
        raise ToolError(f"Nothing to change: every item is already {status_v}.")

    label = {k: rows_by_key[k][1] for k in keys}
    svc_name, req_type, op_type, mutate_name, path, enum_name = {
        "CAMPAIGN": ("CampaignService", "MutateCampaignsRequest", "CampaignOperation",
                     "mutate_campaigns", "campaigns", "CampaignStatusEnum"),
        "AD_GROUP": ("AdGroupService", "MutateAdGroupsRequest", "AdGroupOperation",
                     "mutate_ad_groups", "adGroups", "AdGroupStatusEnum"),
        "AD": ("AdGroupAdService", "MutateAdGroupAdsRequest", "AdGroupAdOperation",
               "mutate_ad_group_ads", "adGroupAds", "AdGroupAdStatusEnum"),
    }[level_v]
    service = utils.get_googleads_service_from_client(ga_client, svc_name)
    mutate = getattr(service, mutate_name)
    request = ga_client.get_type(req_type)
    request.customer_id = cid
    status_enum = getattr(getattr(ga_client.enums, enum_name), status_v)
    for k in to_change:
        op = ga_client.get_type(op_type)
        op.update.resource_name = f"customers/{cid}/{path}/{k}"
        op.update.status = status_enum
        op.update_mask.paths.append("status")
        request.operations.append(op)

    operation_payload = {
        "tool": "set_status",
        "level": level_v,
        "status": status_v,
        # Bound to the status read now.
        "current": {k: current[k] for k in to_change},
    }
    entity = {"CAMPAIGN": "Campanha", "AD_GROUP": "Grupo de anúncios", "AD": "Anúncio"}[level_v]
    change_items = [
        pac.ChangeItem(
            operation="UPDATE",
            entity_readable=entity,
            primary_key_readable=label[k],
            field_readable="Status",
            value_readable=status_v,
            original_value_readable=current[k],
        )
        for k in to_change
    ]

    def _validate() -> None:
        request.validate_only = True
        mutate(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = mutate(request=request)
        for k, res in zip(to_change, response.results):
            change_log.record_change(
                tool="set_status",
                customer_id=cid,
                item=label[k],
                before={"status": current[k]},
                after={"status": status_v},
                result=res.resource_name,
            )
        verb = "Pausados" if status_v == "PAUSED" else "Reativados"
        return f"{verb} {len(to_change)} item(ns): " + "; ".join(label[k] for k in to_change)

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to change status",
    )
    if not validate_only:
        return result
    verb = "pausar" if status_v == "PAUSED" else "reativar"
    summary = f"Vai {verb} {len(to_change)} item(ns): " + "; ".join(label[k] for k in to_change) + "."
    if level_v == "CAMPAIGN" and status_v == "PAUSED":
        summary += " Pausar a campanha interrompe todos os anúncios dela."
    return du.with_summary(
        result, summary, already_in_status=[label[k] for k in unchanged]
    )
