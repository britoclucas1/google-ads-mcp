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

"""Asset link tool added in the Dokter fork (in the ``assets`` namespace).

``create_asset`` only creates an asset; nothing shows it in an ad until it is
linked to the account, a campaign or an ad group. ``set_asset_links`` links
assets (or re-enables a paused link) and pauses links. It never removes a link.
"""

from enum import Enum
from typing import Any

from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import change_log
from ads_mcp import dokter_utils as du
from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools import assets_mcp
import ads_mcp.utils as utils

MAX_LINKS_PER_CALL = 200


class LinkLevel(str, Enum):
    CUSTOMER = "CUSTOMER"
    CAMPAIGN = "CAMPAIGN"
    AD_GROUP = "AD_GROUP"


class LinkStatus(str, Enum):
    ENABLED = "ENABLED"
    PAUSED = "PAUSED"


# Field type used when the asset type alone decides it.
_AUTO_FIELD = {
    "SITELINK": "SITELINK",
    "CALLOUT": "CALLOUT",
    "STRUCTURED_SNIPPET": "STRUCTURED_SNIPPET",
    "CALL": "CALL",
    "PRICE": "PRICE",
    "PROMOTION": "PROMOTION",
    "LEAD_FORM": "LEAD_FORM",
}
# Field type -> asset type it needs.
_FIELD_NEEDS = {
    **{ft: ft for ft in _AUTO_FIELD},
    "AD_IMAGE": "IMAGE",
    "BUSINESS_LOGO": "IMAGE",
    "BUSINESS_NAME": "TEXT",
}

_LEVEL_LABEL = {"CUSTOMER": "conta", "CAMPAIGN": "campanha", "AD_GROUP": "grupo"}


def _value(v: Enum | str | None) -> str:
    return (v.value if isinstance(v, Enum) else str(v or "")).strip().upper()


def _asset_label(asset: Any) -> str:
    atype = du.enum_name(asset.type_)
    text = (
        asset.sitelink_asset.link_text
        or asset.callout_asset.callout_text
        or asset.structured_snippet_asset.header
        or asset.call_asset.phone_number
        or asset.text_asset.text
        or asset.name
    )
    return f'{atype} "{text}" ({asset.id})' if text else f"{atype} ({asset.id})"


@assets_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def set_asset_links(
    customer_id: str | int,
    level: LinkLevel,
    asset_ids: list[str | int],
    status: LinkStatus = LinkStatus.ENABLED,
    target_ids: list[str | int] | None = None,
    field_type: str | None = None,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Links assets (sitelinks, callouts, snippets, call...) to the account, campaigns or ad groups, or pauses those links.

    `create_asset` only creates an asset; it only shows in ads once linked here.
    - status 'ENABLED' (default): creates the missing links and re-enables paused ones.
      Links already enabled are skipped and reported.
    - status 'PAUSED': pauses enabled links. Links already paused, or that do not
      exist, are skipped and reported. Links are never removed.
    Removed campaigns and ad groups are refused. Every committed change is written
    to the change log.

    The link's field type comes from the asset type (SITELINK, CALLOUT,
    STRUCTURED_SNIPPET, CALL, PRICE, PROMOTION, LEAD_FORM). IMAGE and TEXT assets need
    `field_type`: 'AD_IMAGE' or 'BUSINESS_LOGO' (IMAGE), 'BUSINESS_NAME' (TEXT).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The Google Ads API validates the
       request without changing anything and the tool returns a `summary`,
       `change_items` (before -> after) and a `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`. If a link changed in between, the
       checksum no longer matches and nothing is applied.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        level: 'CUSTOMER' (whole account), 'CAMPAIGN' or 'AD_GROUP'.
        asset_ids: IDs of the assets (find them with the search tool on `asset`).
        status: 'ENABLED' (default) to link / re-enable, 'PAUSED' to pause the links.
        target_ids: Campaign IDs (level CAMPAIGN) or ad group IDs (level AD_GROUP).
            Not used with level CUSTOMER. Assets x targets: up to 200 links per call.
        field_type: Optional; required only for IMAGE/TEXT assets (see above).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only simulates and proposes. False commits and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    level_v = _value(level)
    status_v = _value(status)
    if level_v not in LinkLevel.__members__:
        raise ToolError("Error: 'level' must be 'CUSTOMER', 'CAMPAIGN' or 'AD_GROUP'.")
    if status_v not in LinkStatus.__members__:
        raise ToolError("Error: 'status' must be 'ENABLED' or 'PAUSED'.")
    forced = _value(field_type) if field_type else None
    if forced and forced not in _FIELD_NEEDS:
        raise ToolError(
            "Error: 'field_type' must be one of: " + ", ".join(sorted(_FIELD_NEEDS)) + "."
        )
    assets_ids = du.unique_ids(asset_ids, "asset_ids")
    if not assets_ids:
        raise ToolError("Error: 'asset_ids' must contain at least one asset.")
    if level_v == "CUSTOMER":
        if target_ids:
            raise ToolError("Error: 'target_ids' is not used with level CUSTOMER.")
        targets = [cid]
    else:
        targets = du.unique_ids(target_ids, "target_ids")
        if not targets:
            raise ToolError(
                "Error: 'target_ids' must contain the campaign or ad group IDs."
            )
    if len(assets_ids) * len(targets) > MAX_LINKS_PER_CALL:
        raise ToolError(
            f"Error: at most {MAX_LINKS_PER_CALL} links (assets x targets) per call."
        )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")

    asset_rows = du.run_query(
        ga_service,
        cid,
        "SELECT asset.id, asset.type, asset.name, asset.sitelink_asset.link_text, "
        "asset.callout_asset.callout_text, asset.structured_snippet_asset.header, "
        "asset.call_asset.phone_number, asset.text_asset.text FROM asset "
        f"WHERE asset.id IN ({', '.join(assets_ids)})",
    )
    assets = {str(r.asset.id): r.asset for r in asset_rows}
    missing = [a for a in assets_ids if a not in assets]
    if missing:
        raise ToolError(f"Error: assets not found in account {cid}: {', '.join(missing)}.")
    fields: dict[str, str] = {}
    for a in assets_ids:
        atype = du.enum_name(assets[a].type_)
        ft = forced or _AUTO_FIELD.get(atype)
        if ft is None:
            raise ToolError(
                f"Error: {_asset_label(assets[a])} needs 'field_type' "
                "(IMAGE: AD_IMAGE or BUSINESS_LOGO; TEXT: BUSINESS_NAME); other "
                "asset types are not linked by this tool."
            )
        if _FIELD_NEEDS[ft] != atype:
            raise ToolError(
                f"Error: field_type {ft} needs a {_FIELD_NEEDS[ft]} asset, but "
                f"{_asset_label(assets[a])} is {atype}."
            )
        fields[a] = ft

    target_label: dict[str, str] = {}
    if level_v == "CUSTOMER":
        target_label[cid] = f"Conta {cid}"
    elif level_v == "CAMPAIGN":
        rows = du.run_query(
            ga_service,
            cid,
            "SELECT campaign.id, campaign.name, campaign.status FROM campaign "
            f"WHERE campaign.id IN ({', '.join(targets)})",
        )
        found = {str(r.campaign.id): r for r in rows}
        for t in targets:
            if t not in found:
                raise ToolError(f"Error: campaign {t} not found in account {cid}.")
            if du.enum_name(found[t].campaign.status) == "REMOVED":
                raise ToolError(f'Error: campaign "{found[t].campaign.name}" ({t}) was removed.')
            target_label[t] = f'Campanha "{found[t].campaign.name}" ({t})'
    else:
        rows = du.run_query(
            ga_service,
            cid,
            "SELECT ad_group.id, ad_group.name, ad_group.status, campaign.name "
            f"FROM ad_group WHERE ad_group.id IN ({', '.join(targets)})",
        )
        found = {str(r.ad_group.id): r for r in rows}
        for t in targets:
            if t not in found:
                raise ToolError(f"Error: ad group {t} not found in account {cid}.")
            if du.enum_name(found[t].ad_group.status) == "REMOVED":
                raise ToolError(f'Error: ad group "{found[t].ad_group.name}" ({t}) was removed.')
            target_label[t] = (
                f'Grupo "{found[t].ad_group.name}" ({t}) da campanha '
                f'"{found[t].campaign.name}"'
            )

    # Current links: (target, asset, field type) -> status.
    ids_in = ", ".join(assets_ids)
    if level_v == "CUSTOMER":
        query = (
            "SELECT asset.id, customer_asset.field_type, customer_asset.status "
            f"FROM customer_asset WHERE asset.id IN ({ids_in})"
        )
    elif level_v == "CAMPAIGN":
        query = (
            "SELECT campaign.id, asset.id, campaign_asset.field_type, campaign_asset.status "
            f"FROM campaign_asset WHERE campaign.id IN ({', '.join(targets)}) "
            f"AND asset.id IN ({ids_in})"
        )
    else:
        query = (
            "SELECT ad_group.id, asset.id, ad_group_asset.field_type, ad_group_asset.status "
            f"FROM ad_group_asset WHERE ad_group.id IN ({', '.join(targets)}) "
            f"AND asset.id IN ({ids_in})"
        )
    current: dict[tuple[str, str, str], str] = {}
    for r in du.run_query(ga_service, cid, query):
        if level_v == "CUSTOMER":
            link, tgt = r.customer_asset, cid
        elif level_v == "CAMPAIGN":
            link, tgt = r.campaign_asset, str(r.campaign.id)
        else:
            link, tgt = r.ad_group_asset, str(r.ad_group.id)
        st = du.enum_name(link.status)
        if st != "REMOVED":
            current[(tgt, str(r.asset.id), du.enum_name(link.field_type))] = st

    plan: list[tuple[str, str, str, str]] = []  # (target, asset, ft, before)
    skipped: list[str] = []
    not_linked: list[str] = []
    for t in targets:
        for a in assets_ids:
            key = (t, a, fields[a])
            before = current.get(key, "NOT_LINKED")
            desc = f"{_asset_label(assets[a])} — {target_label[t]}"
            if before == status_v:
                skipped.append(desc)
            elif status_v == "PAUSED" and before == "NOT_LINKED":
                not_linked.append(desc)
            else:
                plan.append((t, a, fields[a], before))
    if not plan:
        state = "ligadas" if status_v == "ENABLED" else "pausadas ou sem ligação"
        raise ToolError(f"Nada a mudar: todas as ligações já estão {state}.")

    svc_name, req_type, op_type, mutate_name = {
        "CUSTOMER": ("CustomerAssetService", "MutateCustomerAssetsRequest",
                     "CustomerAssetOperation", "mutate_customer_assets"),
        "CAMPAIGN": ("CampaignAssetService", "MutateCampaignAssetsRequest",
                     "CampaignAssetOperation", "mutate_campaign_assets"),
        "AD_GROUP": ("AdGroupAssetService", "MutateAdGroupAssetsRequest",
                     "AdGroupAssetOperation", "mutate_ad_group_assets"),
    }[level_v]
    service = utils.get_googleads_service_from_client(ga_client, svc_name)
    mutate = getattr(service, mutate_name)
    request = ga_client.get_type(req_type)
    request.customer_id = cid
    status_enum = getattr(ga_client.enums.AssetLinkStatusEnum, status_v)

    def link_name(t: str, a: str, ft: str) -> str:
        if level_v == "CUSTOMER":
            return f"customers/{cid}/customerAssets/{a}~{ft}"
        if level_v == "CAMPAIGN":
            return f"customers/{cid}/campaignAssets/{t}~{a}~{ft}"
        return f"customers/{cid}/adGroupAssets/{t}~{a}~{ft}"

    for t, a, ft, before in plan:
        op = ga_client.get_type(op_type)
        if before == "NOT_LINKED":
            link = op.create
            link.asset = f"customers/{cid}/assets/{a}"
            link.field_type = getattr(ga_client.enums.AssetFieldTypeEnum, ft)
            if level_v == "CAMPAIGN":
                link.campaign = f"customers/{cid}/campaigns/{t}"
            elif level_v == "AD_GROUP":
                link.ad_group = f"customers/{cid}/adGroups/{t}"
        else:
            op.update.resource_name = link_name(t, a, ft)
            op.update.status = status_enum
            op.update_mask.paths.append("status")
        request.operations.append(op)

    def before_label(before: str) -> str:
        return "(não ligada)" if before == "NOT_LINKED" else before

    operation_payload = {
        "tool": "set_asset_links",
        "level": level_v,
        "status": status_v,
        # Bound to the link states read now.
        "plan": [[t, a, ft, before] for t, a, ft, before in plan],
    }
    change_items = [
        pac.ChangeItem(
            operation="CREATE" if before == "NOT_LINKED" else "UPDATE",
            entity_readable=f"Extensão na {_LEVEL_LABEL[level_v]} ({ft})",
            primary_key_readable=f"{_asset_label(assets[a])} — {target_label[t]}",
            field_readable="Ligação",
            value_readable=status_v,
            original_value_readable=before_label(before),
        )
        for t, a, ft, before in plan
    ]

    def _validate() -> None:
        request.validate_only = True
        mutate(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = mutate(request=request)
        for (t, a, ft, before), res in zip(plan, response.results):
            change_log.record_change(
                tool="set_asset_links",
                customer_id=cid,
                item=f"Extensão {ft} {_asset_label(assets[a])} — {target_label[t]}",
                before={"ligacao": before_label(before)},
                after={"ligacao": status_v},
                result=res.resource_name,
            )
        verb = "Ligadas/reativadas" if status_v == "ENABLED" else "Pausadas"
        return f"{verb} {len(plan)} extensão(ões): " + "; ".join(
            f"{_asset_label(assets[a])} — {target_label[t]}" for t, a, _, _ in plan
        )

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to change asset links",
    )
    if not validate_only:
        return result
    new = sum(1 for p in plan if p[3] == "NOT_LINKED")
    if status_v == "ENABLED":
        summary = (
            f"Vai ligar {new} extensão(ões) nova(s) e reativar {len(plan) - new} "
            f"pausada(s) ({_LEVEL_LABEL[level_v]})."
        )
    else:
        summary = f"Vai pausar {len(plan)} ligação(ões) de extensão ({_LEVEL_LABEL[level_v]})."
    return du.with_summary(
        result, summary, already_in_status=skipped, not_linked=not_linked
    )
