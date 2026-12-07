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

"""Bid tools added in the Dokter fork. Like the budget tool, they only PROPOSE.

- ``propose_cpc_bids``: max CPC of ad groups or keywords (manual CPC campaigns only;
  other strategies ignore those bids).
- ``propose_campaign_bid_target``: target CPA (Maximize conversions / Target CPA) or
  the max CPC limit (Maximize clicks) of a campaign.

Both apply only with ``validate_only=False``, the checksum AND ``confirm_apply=True``.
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

bids_mcp = FastMCP("bids")

MAX_ITEMS_PER_CALL = 200

_STRATEGY_PT = {
    "MANUAL_CPC": "CPC manual",
    "ENHANCED_CPC": "CPC otimizado",
    "MAXIMIZE_CONVERSIONS": "Maximizar conversões",
    "MAXIMIZE_CONVERSION_VALUE": "Maximizar valor de conversão",
    "TARGET_CPA": "CPA desejado",
    "TARGET_ROAS": "ROAS desejado",
    "TARGET_SPEND": "Maximizar cliques",
    "TARGET_IMPRESSION_SHARE": "Parcela de impressões desejada",
}


def _strategy(value: Any) -> str:
    name = du.enum_name(value)
    return f"{_STRATEGY_PT.get(name, name)} ({name})"


def _need_confirm(validate_only: bool, confirm_apply: bool, what: str) -> None:
    if not validate_only and not confirm_apply:
        raise ToolError(
            f"Error: nothing applied. Applying {what} needs confirm_apply=True "
            "together with validate_only=False and the checksum, and only after the "
            "user approved the proposed values."
        )


class CpcLevel(str, Enum):
    AD_GROUP = "AD_GROUP"
    KEYWORD = "KEYWORD"


class CampaignTarget(str, Enum):
    TARGET_CPA = "TARGET_CPA"
    MAX_CPC_LIMIT = "MAX_CPC_LIMIT"


def _value(v: Enum | str) -> str:
    return (v.value if isinstance(v, Enum) else str(v)).strip().upper()


@bids_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def propose_cpc_bids(
    customer_id: str | int,
    level: CpcLevel,
    ids: list[str | int],
    new_cpc: float,
    confirm_apply: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Proposes a new max CPC for ad groups or keywords; applies only with explicit confirmation.

    Only for campaigns with manual CPC: with automated strategies (Maximize clicks,
    Maximize conversions...) Google ignores these bids, so those are refused — use
    `bids_propose_campaign_bid_target` instead. Items already at the new value are
    skipped. A keyword without its own bid shows the ad group bid it inherits.

    Default behaviour only PROPOSES (validated by the API without changing anything):
    current -> new for each item, with the difference, plus a `checksum`. To APPLY,
    after the user explicitly approves, call again with the same parameters,
    `validate_only=False`, the `checksum` AND `confirm_apply=True`. If a bid changed in
    between, the checksum stops matching and nothing is applied. Every applied change
    is written to the change log.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        level: 'AD_GROUP' or 'KEYWORD'.
        ids: Ad group IDs, or keywords as '{ad_group_id}~{criterion_id}'. Up to 200.
        new_cpc: New max CPC in the account currency (e.g. 2 or 1.50), for every item.
        confirm_apply: Must be True to apply (only after the user approved the proposal).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only proposes. False applies and needs `checksum` and `confirm_apply=True`.
        checksum: Checksum returned by the previous proposal.
    """
    cid = du.require_id(customer_id, "customer_id")
    level_v = _value(level)
    if level_v not in CpcLevel.__members__:
        raise ToolError("Error: 'level' must be 'AD_GROUP' or 'KEYWORD'.")
    new_micros = du.amount_to_micros(new_cpc, "new_cpc")
    if level_v == "KEYWORD":
        keys: list[str] = []
        for raw in ids or []:
            k = du.parse_pair(raw, "{ad_group_id}~{criterion_id}")
            if k not in keys:
                keys.append(k)
    else:
        keys = du.unique_ids(ids, "ids")
    if not keys:
        raise ToolError("Error: 'ids' must contain at least one item.")
    if len(keys) > MAX_ITEMS_PER_CALL:
        raise ToolError(f"Error: at most {MAX_ITEMS_PER_CALL} items per call.")
    _need_confirm(validate_only, confirm_apply, "bids")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")

    items: dict[str, dict[str, Any]] = {}
    currency = ""
    if level_v == "AD_GROUP":
        rows = du.run_query(
            ga_service, cid,
            "SELECT ad_group.id, ad_group.name, ad_group.status, ad_group.cpc_bid_micros, "
            "campaign.name, campaign.bidding_strategy_type, customer.currency_code "
            f"FROM ad_group WHERE ad_group.id IN ({', '.join(keys)})",
        )
        for r in rows:
            currency = r.customer.currency_code or currency
            items[str(r.ad_group.id)] = {
                "label": f'Grupo "{r.ad_group.name}" ({r.ad_group.id}) da campanha "{r.campaign.name}"',
                "status": du.enum_name(r.ad_group.status),
                "own": int(r.ad_group.cpc_bid_micros),
                "effective": int(r.ad_group.cpc_bid_micros),
                "strategy": r.campaign.bidding_strategy_type,
                "campaign": r.campaign.name,
            }
    else:
        names = [f"customers/{cid}/adGroupCriteria/{k}" for k in keys]
        rows = du.run_query(
            ga_service, cid,
            "SELECT ad_group_criterion.resource_name, ad_group_criterion.keyword.text, "
            "ad_group_criterion.keyword.match_type, ad_group_criterion.status, "
            "ad_group_criterion.negative, ad_group_criterion.type, "
            "ad_group_criterion.cpc_bid_micros, ad_group_criterion.effective_cpc_bid_micros, "
            "ad_group.id, ad_group.name, campaign.name, campaign.bidding_strategy_type, "
            "customer.currency_code FROM ad_group_criterion WHERE "
            "ad_group_criterion.resource_name IN ("
            + ", ".join(du.gaql_string(n) for n in names) + ")",
        )
        for r in rows:
            currency = r.customer.currency_code or currency
            c = r.ad_group_criterion
            key = c.resource_name.rsplit("/", 1)[-1]
            if du.enum_name(c.type_) != "KEYWORD" or c.negative:
                raise ToolError(f"Error: {key} is not a positive keyword.")
            items[key] = {
                "label": (
                    f'"{c.keyword.text}" [{du.enum_name(c.keyword.match_type)}] — grupo '
                    f'"{r.ad_group.name}", campanha "{r.campaign.name}" ({key})'
                ),
                "status": du.enum_name(c.status),
                "own": int(c.cpc_bid_micros),
                "effective": int(c.effective_cpc_bid_micros),
                "strategy": r.campaign.bidding_strategy_type,
                "campaign": r.campaign.name,
            }
    missing = [k for k in keys if k not in items]
    if missing:
        raise ToolError(f"Error: not found in account {cid}: {', '.join(missing)}.")
    removed = [items[k]["label"] for k in keys if items[k]["status"] == "REMOVED"]
    if removed:
        raise ToolError("Error: removed: " + "; ".join(removed) + ".")
    not_manual = sorted({
        f'"{items[k]["campaign"]}": {_strategy(items[k]["strategy"])}'
        for k in keys
        if du.enum_name(items[k]["strategy"]) != "MANUAL_CPC"
    })
    if not_manual:
        raise ToolError(
            "Error: nothing proposed. Ad group and keyword bids are only used with "
            "manual CPC; these campaigns use another strategy: "
            + "; ".join(not_manual)
            + ". Use bids_propose_campaign_bid_target (target CPA or max CPC limit)."
        )

    def before_label(k: str) -> str:
        it = items[k]
        value = du.micros_to_amount(it["effective"])
        if level_v == "KEYWORD" and not it["own"]:
            return f"{value} (herdado do grupo)"
        return value

    to_change = [k for k in keys if items[k]["own"] != new_micros]
    unchanged = [items[k]["label"] for k in keys if items[k]["own"] == new_micros]
    if not to_change:
        raise ToolError(
            f"Nothing to change: every item already has {currency} "
            f"{du.micros_to_amount(new_micros)}."
        )
    after = du.micros_to_amount(new_micros)

    if level_v == "AD_GROUP":
        service = utils.get_googleads_service_from_client(ga_client, "AdGroupService")
        mutate = service.mutate_ad_groups
        request = ga_client.get_type("MutateAdGroupsRequest")
        op_type, path = "AdGroupOperation", "adGroups"
    else:
        service = utils.get_googleads_service_from_client(ga_client, "AdGroupCriterionService")
        mutate = service.mutate_ad_group_criteria
        request = ga_client.get_type("MutateAdGroupCriteriaRequest")
        op_type, path = "AdGroupCriterionOperation", "adGroupCriteria"
    request.customer_id = cid
    for k in to_change:
        op = ga_client.get_type(op_type)
        op.update.resource_name = f"customers/{cid}/{path}/{k}"
        op.update.cpc_bid_micros = new_micros
        op.update_mask.paths.append("cpc_bid_micros")
        request.operations.append(op)

    operation_payload = {
        "tool": "propose_cpc_bids",
        "level": level_v,
        "new_cpc_micros": new_micros,
        # Bound to the bids read now.
        "current": {k: [items[k]["own"], items[k]["effective"]] for k in to_change},
    }
    change_items = [
        pac.ChangeItem(
            operation="UPDATE",
            entity_readable="Lance de CPC máximo",
            primary_key_readable=items[k]["label"],
            field_readable=f"CPC máximo ({currency})",
            value_readable=after,
            original_value_readable=before_label(k),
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
                tool="propose_cpc_bids",
                customer_id=cid,
                item=f"CPC máximo — {items[k]['label']}",
                before={"cpc": before_label(k), "moeda": currency},
                after={"cpc": after, "moeda": currency},
                result=res.resource_name,
            )
        return f"CPC máximo alterado para {currency} {after} em {len(to_change)} item(ns): " + "; ".join(
            f"{items[k]['label']} (era {before_label(k)})" for k in to_change
        )

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to change CPC bids",
    )
    if not validate_only:
        return result
    summary = (
        f"PROPOSTA (nada foi alterado): CPC máximo de {len(to_change)} item(ns) para "
        f"{currency} {after}: "
        + "; ".join(
            f"{items[k]['label']} de {before_label(k)} "
            f"({du.percent_change(items[k]['effective'], new_micros)})"
            for k in to_change
        )
        + ". Para aplicar, o usuário precisa aprovar; aí chamar de novo com "
        "validate_only=False, o checksum e confirm_apply=True."
    )
    return du.with_summary(result, summary, currency=currency, already_in_value=unchanged)


@bids_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def propose_campaign_bid_target(
    customer_id: str | int,
    campaign_id: str | int,
    target: CampaignTarget,
    new_amount: float,
    confirm_apply: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Proposes a campaign's target CPA or max CPC limit; applies only with explicit confirmation.

    - target 'TARGET_CPA': for campaigns with Maximize conversions or Target CPA.
    - target 'MAX_CPC_LIMIT': the max CPC bid limit of Maximize clicks campaigns.
    Other strategies and portfolio (shared) strategies are refused. When the campaign
    has no target/limit today, the summary warns that setting one changes how Google bids.

    Default behaviour only PROPOSES (validated by the API without changing anything):
    current and new amount with the difference, plus a `checksum`. To APPLY, after the
    user explicitly approves the exact amount, call again with the same parameters,
    `validate_only=False`, the `checksum` AND `confirm_apply=True`. If the value changed
    in between, the checksum stops matching and nothing is applied. Every applied change
    is written to the change log.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        campaign_id: ID of the campaign.
        target: 'TARGET_CPA' or 'MAX_CPC_LIMIT'.
        new_amount: New amount in the account currency (e.g. 40 or 2.50).
        confirm_apply: Must be True to apply (only after the user approved the proposal).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only proposes. False applies and needs `checksum` and `confirm_apply=True`.
        checksum: Checksum returned by the previous proposal.
    """
    cid = du.require_id(customer_id, "customer_id")
    camp = du.require_id(campaign_id, "campaign_id")
    target_v = _value(target)
    if target_v not in CampaignTarget.__members__:
        raise ToolError("Error: 'target' must be 'TARGET_CPA' or 'MAX_CPC_LIMIT'.")
    new_micros = du.amount_to_micros(new_amount, "new_amount")
    _need_confirm(validate_only, confirm_apply, "a campaign bid target")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    rows = du.run_query(
        ga_service, cid,
        "SELECT campaign.id, campaign.name, campaign.status, campaign.bidding_strategy_type, "
        "campaign.bidding_strategy, campaign.maximize_conversions.target_cpa_micros, "
        "campaign.target_cpa.target_cpa_micros, campaign.target_spend.cpc_bid_ceiling_micros, "
        f"customer.currency_code FROM campaign WHERE campaign.id = {camp}",
    )
    if not rows:
        raise ToolError(f"Error: campaign {camp} not found in account {cid}.")
    row = rows[0]
    c = row.campaign
    currency = row.customer.currency_code or ""
    label = f'Campanha "{c.name}" ({camp})'
    if du.enum_name(c.status) == "REMOVED":
        raise ToolError(f"Error: {label} was removed.")
    if c.bidding_strategy:
        raise ToolError(
            f"Error: {label} uses a portfolio (shared) bid strategy; changing it would "
            "change every campaign that uses it. Change it in Google Ads instead."
        )
    strategy = du.enum_name(c.bidding_strategy_type)
    if target_v == "TARGET_CPA" and strategy == "MAXIMIZE_CONVERSIONS":
        path, current = "maximize_conversions.target_cpa_micros", int(c.maximize_conversions.target_cpa_micros)
        what = "CPA desejado"
    elif target_v == "TARGET_CPA" and strategy == "TARGET_CPA":
        path, current = "target_cpa.target_cpa_micros", int(c.target_cpa.target_cpa_micros)
        what = "CPA desejado"
    elif target_v == "MAX_CPC_LIMIT" and strategy == "TARGET_SPEND":
        path, current = "target_spend.cpc_bid_ceiling_micros", int(c.target_spend.cpc_bid_ceiling_micros)
        what = "Limite de CPC máximo"
    else:
        hint = {
            "TARGET_SPEND": "use target MAX_CPC_LIMIT",
            "MAXIMIZE_CONVERSIONS": "use target TARGET_CPA",
            "TARGET_CPA": "use target TARGET_CPA",
            "MANUAL_CPC": "use bids_propose_cpc_bids",
        }.get(strategy, "not supported by this tool")
        raise ToolError(
            f"Error: {label} uses {_strategy(c.bidding_strategy_type)}; {target_v} does "
            f"not apply ({hint})."
        )
    if current == new_micros:
        raise ToolError(
            f"Nothing to change: {what} of {label} is already {currency} "
            f"{du.micros_to_amount(new_micros)}."
        )
    before = du.micros_to_amount(current) if current else "(sem valor)"
    after = du.micros_to_amount(new_micros)
    pct = du.percent_change(current, new_micros)

    service = utils.get_googleads_service_from_client(ga_client, "CampaignService")
    op = ga_client.get_type("CampaignOperation")
    op.update.resource_name = f"customers/{cid}/campaigns/{camp}"
    obj = op.update
    parts = path.split(".")
    for p in parts[:-1]:
        obj = getattr(obj, p)
    setattr(obj, parts[-1], new_micros)
    op.update_mask.paths.append(path)
    request = ga_client.get_type("MutateCampaignsRequest")
    request.customer_id = cid
    request.operations.append(op)

    operation_payload = {
        "tool": "propose_campaign_bid_target",
        "campaign_id": camp,
        "field": path,
        "strategy": strategy,
        # Bound to the value read now.
        "current_micros": current,
        "new_micros": new_micros,
    }
    change_items = [
        pac.ChangeItem(
            operation="UPDATE",
            entity_readable=f"Estratégia de lances — {_STRATEGY_PT.get(strategy, strategy)}",
            primary_key_readable=label,
            field_readable=f"{what} ({currency})",
            value_readable=after,
            original_value_readable=before,
        )
    ]

    def _validate() -> None:
        request.validate_only = True
        service.mutate_campaigns(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = service.mutate_campaigns(request=request)
        change_log.record_change(
            tool="propose_campaign_bid_target",
            customer_id=cid,
            item=f"{what} — {label}",
            before={"valor": before, "moeda": currency},
            after={"valor": after, "moeda": currency},
            result=response.results[0].resource_name,
        )
        return f"{what} de {label} alterado: {currency} {before} → {currency} {after} ({pct})."

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to change the campaign bid target",
    )
    if not validate_only:
        return result
    summary = (
        f"PROPOSTA (nada foi alterado): {what} de {label} ({_strategy(c.bidding_strategy_type)}) "
        f"de {currency} {before} para {currency} {after} ({pct})."
    )
    if not current:
        summary += (
            " Hoje a campanha não tem esse valor: definir um muda como o Google dá "
            "lances a partir de agora."
        )
    summary += (
        " Para aplicar, o usuário precisa aprovar este valor; aí chamar de novo com "
        "validate_only=False, o checksum e confirm_apply=True."
    )
    return du.with_summary(
        result, summary, current_amount=before, new_amount=after,
        currency=currency, change_percent=pct,
    )
