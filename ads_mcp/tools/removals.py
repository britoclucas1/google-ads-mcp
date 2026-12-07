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

"""Removal tools added in the Dokter fork.

Removing has no undo in the API: to bring an item back it must be created again.
So every tool here applies only with ``validate_only=False``, the checksum AND
``confirm_apply=True``, and the change log keeps how each item was (enough to
recreate it). Campaigns, ad groups and ads are never removed (pause them).
"""

from enum import Enum
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import change_log
from ads_mcp import dokter_utils as du
from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools.asset_links import _asset_label
from ads_mcp.tools.targeting import EU_DECLARATION_PT, eu_undeclared, explain_eu
from ads_mcp.tools.shared_sets import NEGATIVE_KEYWORDS, _find_set_by_id, _find_sets_by_name, _set_label
import ads_mcp.utils as utils

removals_mcp = FastMCP("removals")

MAX_ITEMS_PER_CALL = 200
NO_UNDO = (
    "Remover não tem desfazer: para voltar é preciso criar de novo (o registro de "
    "alterações guarda como cada item era)."
)
_DAY_PT = {"MONDAY": "seg", "TUESDAY": "ter", "WEDNESDAY": "qua", "THURSDAY": "qui",
           "FRIDAY": "sex", "SATURDAY": "sáb", "SUNDAY": "dom"}
_MINUTE = {"ZERO": 0, "FIFTEEN": 15, "THIRTY": 30, "FORTY_FIVE": 45}


def _need_confirm(validate_only: bool, confirm_apply: bool) -> None:
    if not validate_only and not confirm_apply:
        raise ToolError(
            "Error: nothing removed. Removing needs confirm_apply=True together with "
            "validate_only=False and the checksum, and only after the user approved "
            "the exact list of items."
        )


def _check_count(n: int) -> None:
    if n == 0:
        raise ToolError("Error: give at least one item to remove.")
    if n > MAX_ITEMS_PER_CALL:
        raise ToolError(f"Error: at most {MAX_ITEMS_PER_CALL} items per call.")


def _finish(result: str, validate_only: bool, summary: str, warnings: list[str], **extra: Any) -> str:
    if not validate_only:
        return result
    summary += " " + NO_UNDO
    if warnings:
        summary += " Atenção: " + " ".join(warnings)
    return du.with_summary(result, summary, warnings=warnings, **extra)


def _kw_label(text: str, match: Any) -> str:
    return f'"{text}" [{du.enum_name(match)}]'


@removals_mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def remove_ad_group_keywords(
    customer_id: str | int,
    keywords: list[str],
    confirm_apply: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """REMOVES keywords or negative keywords of ad groups (no undo).

    Prefer `keywords_set_keyword_status` (pause) when the keyword may come back.
    Each item is '{ad_group_id}~{criterion_id}' (search tool, resource
    ad_group_criterion). Items already removed or not found are refused. Warns when an
    ad group is left without any enabled keyword.

    Propose & Confirm Workflow:
    1. Call with `validate_only=True` (the default): the API validates the removal
       without changing anything; returns `summary`, `change_items` and `checksum`.
    2. Show the exact list to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the same parameters,
       the `checksum` AND `confirm_apply=True`.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        keywords: Items '{ad_group_id}~{criterion_id}', e.g. '207903883811~1234567'.
        confirm_apply: Must be True to remove (only after the user approved the list).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only proposes. False removes and needs `checksum` and `confirm_apply=True`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    pairs: list[str] = []
    for raw in keywords or []:
        p = du.parse_pair(raw, "{ad_group_id}~{criterion_id}")
        if p not in pairs:
            pairs.append(p)
    _check_count(len(pairs))
    _need_confirm(validate_only, confirm_apply)
    groups = sorted({p.split("~")[0] for p in pairs})

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    rows = du.run_query(
        ga_service, cid,
        "SELECT ad_group.id, ad_group.name, campaign.name, ad_group_criterion.criterion_id, "
        "ad_group_criterion.negative, ad_group_criterion.status, ad_group_criterion.keyword.text, "
        "ad_group_criterion.keyword.match_type, ad_group_criterion.cpc_bid_micros FROM ad_group_criterion "
        f"WHERE ad_group.id IN ({', '.join(groups)}) AND ad_group_criterion.type = KEYWORD "
        "AND ad_group_criterion.status != REMOVED",
    )
    found = {f"{r.ad_group.id}~{r.ad_group_criterion.criterion_id}": r for r in rows}
    missing = [p for p in pairs if p not in found]
    if missing:
        raise ToolError(
            f"Error: keywords not found or already removed in account {cid}: {', '.join(missing)}."
        )
    warnings = []
    for g in groups:
        left = [k for k, r in found.items() if k.startswith(f"{g}~") and k not in pairs
                and not r.ad_group_criterion.negative
                and du.enum_name(r.ad_group_criterion.status) == "ENABLED"]
        removing_pos = [p for p in pairs if p.startswith(f"{g}~") and not found[p].ad_group_criterion.negative]
        if removing_pos and not left:
            r = found[removing_pos[0]]
            warnings.append(f'O grupo "{r.ad_group.name}" ({g}) fica sem nenhuma palavra-chave ativa.')

    def describe(p: str) -> dict[str, Any]:
        c = found[p].ad_group_criterion
        return {
            "palavra": c.keyword.text,
            "correspondencia": du.enum_name(c.keyword.match_type),
            "negativa": bool(c.negative),
            "status": du.enum_name(c.status),
            **({"lance": du.micros_to_amount(int(c.cpc_bid_micros))} if c.cpc_bid_micros else {}),
        }

    def where(p: str) -> str:
        r = found[p]
        return f'grupo "{r.ad_group.name}" ({r.ad_group.id}) da campanha "{r.campaign.name}"'

    service = utils.get_googleads_service_from_client(ga_client, "AdGroupCriterionService")
    request = ga_client.get_type("MutateAdGroupCriteriaRequest")
    request.customer_id = cid
    for p in pairs:
        op = ga_client.get_type("AdGroupCriterionOperation")
        op.remove = f"customers/{cid}/adGroupCriteria/{p}"
        request.operations.append(op)

    change_items = [
        pac.ChangeItem(
            "REMOVE",
            "Palavra negativa do grupo" if found[p].ad_group_criterion.negative else "Palavra-chave",
            where(p), "Palavra",
            "(removida)",
            f"{_kw_label(found[p].ad_group_criterion.keyword.text, found[p].ad_group_criterion.keyword.match_type)} "
            f"{du.enum_name(found[p].ad_group_criterion.status)}",
        )
        for p in pairs
    ]

    def _validate() -> None:
        request.validate_only = True
        service.mutate_ad_group_criteria(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = service.mutate_ad_group_criteria(request=request)
        for p, res in zip(pairs, response.results):
            change_log.record_change(
                tool="remove_ad_group_keywords", customer_id=cid,
                item=f"Palavra {p} — {where(p)}", before=describe(p), after="(removida)",
                result=res.resource_name,
            )
        return f"{len(pairs)} palavra(s) removida(s): " + "; ".join(
            _kw_label(found[p].ad_group_criterion.keyword.text, found[p].ad_group_criterion.keyword.match_type)
            for p in pairs
        )

    result = pac.propose_and_confirm(
        customer_id=cid, validate_only=validate_only, checksum=checksum,
        operation_payload={"tool": "remove_ad_group_keywords", "items": {p: describe(p) for p in pairs}},
        change_items=change_items, validate_fn=_validate, commit_fn=_commit,
        error_prefix="Failed to remove keywords",
    )
    summary = f"Vai REMOVER {len(pairs)} palavra(s): " + "; ".join(
        f"{_kw_label(found[p].ad_group_criterion.keyword.text, found[p].ad_group_criterion.keyword.match_type)}"
        f"{' (negativa)' if found[p].ad_group_criterion.negative else ''} em {where(p)}" for p in pairs
    ) + "."
    return _finish(result, validate_only, summary, warnings)


_CAMPAIGN_KINDS = {"KEYWORD", "LOCATION", "PROXIMITY", "AD_SCHEDULE"}


@removals_mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def remove_campaign_criteria(
    customer_id: str | int,
    campaign_id: str | int,
    criterion_ids: list[str | int],
    confirm_apply: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """REMOVES campaign negative keywords, locations, location exclusions, radius targets or ad schedule periods (no undo).

    Get the criterion IDs with the search tool (resource campaign_criterion). Device
    criteria cannot be removed (use `targeting_set_device_bid_adjustments`). Warns when
    the campaign is left without any location (it then shows ads everywhere) or
    without any schedule period (it then shows ads at all times).

    Propose & Confirm Workflow:
    1. Call with `validate_only=True` (the default): the API validates the removal
       without changing anything; returns `summary`, `change_items` and `checksum`.
    2. Show the exact list to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the same parameters,
       the `checksum` AND `confirm_apply=True`.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        campaign_id: ID of the campaign.
        criterion_ids: Campaign criterion IDs to remove.
        confirm_apply: Must be True to remove (only after the user approved the list).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only proposes. False removes and needs `checksum` and `confirm_apply=True`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    camp = du.require_id(campaign_id, "campaign_id")
    ids = du.unique_ids(criterion_ids, "criterion_ids")
    _check_count(len(ids))
    _need_confirm(validate_only, confirm_apply)

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    rows = du.run_query(
        ga_service, cid,
        "SELECT campaign.name, campaign.contains_eu_political_advertising, "
        "campaign_criterion.criterion_id, campaign_criterion.type, "
        "campaign_criterion.negative, campaign_criterion.bid_modifier, "
        "campaign_criterion.keyword.text, campaign_criterion.keyword.match_type, "
        "campaign_criterion.location.geo_target_constant, campaign_criterion.proximity.radius, "
        "campaign_criterion.proximity.address.street_address, campaign_criterion.proximity.address.city_name, "
        "campaign_criterion.ad_schedule.day_of_week, campaign_criterion.ad_schedule.start_hour, "
        "campaign_criterion.ad_schedule.start_minute, campaign_criterion.ad_schedule.end_hour, "
        "campaign_criterion.ad_schedule.end_minute FROM campaign_criterion "
        f"WHERE campaign.id = {camp} AND campaign_criterion.status != REMOVED",
    )
    if not rows:
        raise ToolError(f"Error: campaign {camp} not found in account {cid} or has no criteria.")
    label = f'Campanha "{rows[0].campaign.name}" ({camp})'
    found = {str(r.campaign_criterion.criterion_id): r.campaign_criterion for r in rows}
    missing = [i for i in ids if i not in found]
    if missing:
        raise ToolError(f"Error: criteria not found or already removed in {label}: {', '.join(missing)}.")
    for i in ids:
        kind = du.enum_name(found[i].type_)
        if kind not in _CAMPAIGN_KINDS:
            raise ToolError(
                f"Error: criterion {i} is {kind}; only negative keywords, locations, radius "
                "and ad schedule are removed here"
                + (" (for devices use targeting_set_device_bid_adjustments, -100 = do not show)."
                   if kind == "DEVICE" else ".")
            )
        if kind == "KEYWORD" and not found[i].negative:
            raise ToolError(f"Error: criterion {i} is a positive keyword; remove it at the ad group.")

    geo_ids = [found[i].location.geo_target_constant.rsplit("/", 1)[-1] for i in found
               if du.enum_name(found[i].type_) == "LOCATION"]
    geo_names: dict[str, str] = {}
    if geo_ids:
        for r in du.run_query(
            ga_service, cid,
            "SELECT geo_target_constant.id, geo_target_constant.canonical_name FROM geo_target_constant "
            f"WHERE geo_target_constant.id IN ({', '.join(sorted(set(geo_ids)))})",
        ):
            geo_names[str(r.geo_target_constant.id)] = r.geo_target_constant.canonical_name

    def describe(i: str) -> dict[str, Any]:
        c = found[i]
        kind = du.enum_name(c.type_)
        if kind == "KEYWORD":
            return {"tipo": "negativa", "palavra": c.keyword.text, "correspondencia": du.enum_name(c.keyword.match_type)}
        if kind == "LOCATION":
            gid = c.location.geo_target_constant.rsplit("/", 1)[-1]
            return {"tipo": "local excluído" if c.negative else "local",
                    "local": f"{geo_names.get(gid, gid)} ({gid})"}
        if kind == "PROXIMITY":
            a = c.proximity.address
            return {"tipo": "raio", "raio_km": float(c.proximity.radius),
                    "endereco": f"{a.street_address}, {a.city_name}".strip(", ")}
        s = c.ad_schedule
        return {"tipo": "horário",
                "horario": f"{_DAY_PT.get(du.enum_name(s.day_of_week), du.enum_name(s.day_of_week))} "
                           f"{int(s.start_hour):02d}:{_MINUTE.get(du.enum_name(s.start_minute), 0):02d}–"
                           f"{int(s.end_hour):02d}:{_MINUTE.get(du.enum_name(s.end_minute), 0):02d}"}

    def text(i: str) -> str:
        d = describe(i)
        return d["tipo"] + ": " + " ".join(str(v) for k, v in d.items() if k != "tipo")

    def positive_geo(i: str) -> bool:
        k = du.enum_name(found[i].type_)
        return k == "PROXIMITY" or (k == "LOCATION" and not found[i].negative)

    warnings = []
    if any(positive_geo(i) for i in ids) and not any(positive_geo(i) for i in found if i not in ids):
        warnings.append("A campanha fica sem nenhum local: passa a aparecer em todos os lugares.")
    sched = [i for i in found if du.enum_name(found[i].type_) == "AD_SCHEDULE"]
    if any(i in ids for i in sched) and all(i in ids for i in sched):
        warnings.append("A campanha fica sem programação: passa a rodar o tempo todo.")

    touches_geo = any(du.enum_name(found[i].type_) in ("LOCATION", "PROXIMITY") for i in ids)
    declare = touches_geo and eu_undeclared(rows[0].campaign)
    ops = []
    for i in ids:
        op = ga_client.get_type("MutateOperation")
        op.campaign_criterion_operation.remove = f"customers/{cid}/campaignCriteria/{camp}~{i}"
        ops.append(op)
    if declare:
        op = ga_client.get_type("MutateOperation")
        op.campaign_operation.update.resource_name = f"customers/{cid}/campaigns/{camp}"
        op.campaign_operation.update.contains_eu_political_advertising = (
            ga_client.enums.EuPoliticalAdvertisingStatusEnum.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING
        )
        op.campaign_operation.update_mask.paths.append("contains_eu_political_advertising")
        ops.append(op)
    request = ga_client.get_type("MutateGoogleAdsRequest")
    request.customer_id = cid
    request.mutate_operations.extend(ops)

    change_items = [pac.ChangeItem("REMOVE", "Critério da campanha", label, describe(i)["tipo"], "(removido)", text(i))
                    for i in ids]
    if declare:
        change_items.append(pac.ChangeItem(
            "UPDATE", "Campanha", label, "Anúncio político da UE", "não contém", "(não declarado)"))

    def _validate() -> None:
        request.validate_only = True
        ga_service.mutate(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = ga_service.mutate(request=request)
        results = list(response.mutate_operation_responses)
        for i, res in zip(ids, results):
            change_log.record_change(
                tool="remove_campaign_criteria", customer_id=cid, item=f"{label} — {text(i)}",
                before=describe(i), after="(removido)",
                result=res.campaign_criterion_result.resource_name,
            )
        if declare:
            change_log.record_change(
                tool="remove_campaign_criteria", customer_id=cid, item=f"{label} — declaração UE",
                before={"anuncio_politico_ue": "não declarado"}, after={"anuncio_politico_ue": "não contém"},
                result=results[-1].campaign_result.resource_name,
            )
        return f"{label}: {len(ids)} critério(s) removido(s): " + "; ".join(text(i) for i in ids)

    try:
        result = pac.propose_and_confirm(
            customer_id=cid, validate_only=validate_only, checksum=checksum,
            operation_payload={"tool": "remove_campaign_criteria", "campaign_id": camp,
                               "items": {i: describe(i) for i in ids},
                               "remaining": sorted(i for i in found if i not in ids),
                               "declare_eu": declare},
            change_items=change_items, validate_fn=_validate, commit_fn=_commit,
            error_prefix="Failed to remove campaign criteria",
        )
    except ToolError as exc:
        raise explain_eu(exc) from exc
    summary = f"Vai REMOVER de {label}: " + "; ".join(text(i) for i in ids) + "."
    if declare:
        summary += f" Junto: {EU_DECLARATION_PT[0].lower() + EU_DECLARATION_PT[1:]}."
    return _finish(result, validate_only, summary, warnings)


@removals_mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def remove_from_negative_list(
    customer_id: str | int,
    shared_set: str | int,
    keywords: list[str] | None = None,
    detach_campaign_ids: list[str | int] | None = None,
    confirm_apply: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """REMOVES terms from a negative keyword list and/or detaches the list from campaigns (no undo).

    The list itself is never deleted. `keywords` are the exact texts of the terms in
    the list (every match type with that text is removed). Detaching affects only the
    campaigns given. Terms not in the list and campaigns not attached are refused.

    Propose & Confirm Workflow:
    1. Call with `validate_only=True` (the default): the API validates without changing
       anything; returns `summary`, `change_items` and `checksum`.
    2. Show the exact list to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the same parameters,
       the `checksum` AND `confirm_apply=True`.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        shared_set: List ID or exact list name.
        keywords: Terms to remove from the list.
        detach_campaign_ids: Campaigns to detach the list from.
        confirm_apply: Must be True to remove (only after the user approved).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only proposes. False removes and needs `checksum` and `confirm_apply=True`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    texts: list[str] = []
    for k in keywords or []:
        t = " ".join(str(k).split()).lower()
        if t and t not in texts:
            texts.append(t)
    camps = du.unique_ids(detach_campaign_ids, "detach_campaign_ids")
    _check_count(len(texts) + len(camps))
    _need_confirm(validate_only, confirm_apply)

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    ref = str(shared_set).strip()
    found_set = _find_set_by_id(ga_service, cid, ref) if ref.isdigit() else None
    if found_set is None:
        sets = _find_sets_by_name(ga_service, cid, ref)
        if len(sets) > 1:
            raise ToolError(f'Error: more than one list named "{ref}"; use the ID.')
        found_set = sets[0] if sets else None
    if found_set is None or du.enum_name(found_set.status) == "REMOVED":
        raise ToolError(f'Error: negative keyword list "{ref}" not found in account {cid}.')
    if du.enum_name(found_set.type_) != NEGATIVE_KEYWORDS:
        raise ToolError(f"Error: {_set_label(found_set)} is not a negative keyword list.")
    sid = str(found_set.id)
    label = _set_label(found_set)

    terms: list[tuple[str, str, str]] = []
    if texts:
        rows = du.run_query(
            ga_service, cid,
            "SELECT shared_criterion.criterion_id, shared_criterion.keyword.text, "
            f"shared_criterion.keyword.match_type FROM shared_criterion WHERE shared_set.id = {sid}",
        )
        have = [(str(r.shared_criterion.criterion_id), r.shared_criterion.keyword.text,
                 du.enum_name(r.shared_criterion.keyword.match_type)) for r in rows]
        missing = [t for t in texts if t not in {h[1].lower() for h in have}]
        if missing:
            raise ToolError(f"Error: not in {label}: {', '.join(missing)}.")
        terms = [h for h in have if h[1].lower() in texts]
    links: dict[str, str] = {}
    if camps:
        rows = du.run_query(
            ga_service, cid,
            "SELECT campaign.id, campaign.name, campaign_shared_set.status FROM campaign_shared_set "
            f"WHERE shared_set.id = {sid} AND campaign.id IN ({', '.join(camps)}) "
            "AND campaign_shared_set.status = ENABLED",
        )
        links = {str(r.campaign.id): r.campaign.name for r in rows}
        missing = [c for c in camps if c not in links]
        if missing:
            raise ToolError(f"Error: {label} is not attached to campaigns: {', '.join(missing)}.")

    request = ga_client.get_type("MutateGoogleAdsRequest")
    request.customer_id = cid
    for crit, _, _ in terms:
        op = ga_client.get_type("MutateOperation")
        op.shared_criterion_operation.remove = f"customers/{cid}/sharedCriteria/{sid}~{crit}"
        request.mutate_operations.append(op)
    for c in camps:
        op = ga_client.get_type("MutateOperation")
        op.campaign_shared_set_operation.remove = f"customers/{cid}/campaignSharedSets/{c}~{sid}"
        request.mutate_operations.append(op)

    items = [f'termo "{t}" [{m}]' for _, t, m in terms] + [
        f'ligação com a campanha "{links[c]}" ({c})' for c in camps]
    change_items = [pac.ChangeItem("REMOVE", "Lista de negativas", label, "Item", "(removido)", i) for i in items]

    def _validate() -> None:
        request.validate_only = True
        ga_service.mutate(request=request)

    def _commit() -> str:
        request.validate_only = False
        ga_service.mutate(request=request)
        for _, t, m in terms:
            change_log.record_change(
                tool="remove_from_negative_list", customer_id=cid, item=f"{label} — termo",
                before={"termo": t, "correspondencia": m}, after="(removido)", result=sid,
            )
        for c in camps:
            change_log.record_change(
                tool="remove_from_negative_list", customer_id=cid, item=f"{label} — campanha {c}",
                before={"ligada_a": f'"{links[c]}" ({c})'}, after="(desligada)", result=sid,
            )
        return f"{label}: removido " + "; ".join(items)

    result = pac.propose_and_confirm(
        customer_id=cid, validate_only=validate_only, checksum=checksum,
        operation_payload={"tool": "remove_from_negative_list", "set": sid,
                           "terms": [list(t) for t in terms], "campaigns": links},
        change_items=change_items, validate_fn=_validate, commit_fn=_commit,
        error_prefix="Failed to change the negative keyword list",
    )
    warnings = []
    if camps:
        warnings.append("As campanhas desligadas deixam de bloquear todos os termos da lista.")
    summary = f"Vai REMOVER de {label}: " + "; ".join(items) + ". A lista continua existindo."
    return _finish(result, validate_only, summary, warnings)


class LinkLevel(str, Enum):
    CUSTOMER = "CUSTOMER"
    CAMPAIGN = "CAMPAIGN"
    AD_GROUP = "AD_GROUP"


@removals_mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def remove_asset_links(
    customer_id: str | int,
    level: LinkLevel,
    asset_ids: list[str | int],
    target_ids: list[str | int] | None = None,
    confirm_apply: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """REMOVES the link between extensions (assets) and the account, campaigns or ad groups (no undo).

    The asset itself stays in the account (it can be linked again with
    `assets_set_asset_links`); prefer pausing there when it may come back. Every link of
    each asset at each target is removed, whatever its field type. Pairs that are not
    linked are skipped and listed.

    Propose & Confirm Workflow:
    1. Call with `validate_only=True` (the default): the API validates without changing
       anything; returns `summary`, `change_items` and `checksum`.
    2. Show the exact list to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the same parameters,
       the `checksum` AND `confirm_apply=True`.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        level: 'CUSTOMER' (account), 'CAMPAIGN' or 'AD_GROUP'.
        asset_ids: Asset IDs.
        target_ids: Campaign or ad group IDs (required for CAMPAIGN / AD_GROUP; omit for CUSTOMER).
        confirm_apply: Must be True to remove (only after the user approved).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only proposes. False removes and needs `checksum` and `confirm_apply=True`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    lvl = (level.value if isinstance(level, Enum) else str(level)).strip().upper()
    if lvl not in LinkLevel.__members__:
        raise ToolError("Error: 'level' must be CUSTOMER, CAMPAIGN or AD_GROUP.")
    assets_ = du.unique_ids(asset_ids, "asset_ids")
    targets = du.unique_ids(target_ids, "target_ids")
    if lvl == "CUSTOMER" and targets:
        raise ToolError("Error: level CUSTOMER takes no 'target_ids'.")
    if lvl != "CUSTOMER" and not targets:
        raise ToolError(f"Error: level {lvl} needs 'target_ids'.")
    _check_count(len(assets_) * max(len(targets), 1))
    _need_confirm(validate_only, confirm_apply)

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    arows = du.run_query(
        ga_service, cid,
        "SELECT asset.id, asset.name, asset.type, asset.sitelink_asset.link_text, "
        "asset.callout_asset.callout_text, asset.structured_snippet_asset.header, "
        "asset.call_asset.phone_number, asset.text_asset.text FROM asset "
        f"WHERE asset.id IN ({', '.join(assets_)})",
    )
    alabel = {str(r.asset.id): _asset_label(r.asset) for r in arows}
    unknown = [a for a in assets_ if a not in alabel]
    if unknown:
        raise ToolError(f"Error: assets not found in account {cid}: {', '.join(unknown)}.")

    a_in = ", ".join(assets_)
    if lvl == "CUSTOMER":
        rows = du.run_query(
            ga_service, cid,
            "SELECT asset.id, customer_asset.field_type, customer_asset.status FROM customer_asset "
            f"WHERE asset.id IN ({a_in}) AND customer_asset.status != REMOVED",
        )
        links = [("", str(r.asset.id), du.enum_name(r.customer_asset.field_type),
                  du.enum_name(r.customer_asset.status)) for r in rows]
        tlabel = {"": "conta"}
    elif lvl == "CAMPAIGN":
        rows = du.run_query(
            ga_service, cid,
            "SELECT campaign.id, campaign.name, asset.id, campaign_asset.field_type, campaign_asset.status "
            f"FROM campaign_asset WHERE campaign.id IN ({', '.join(targets)}) AND asset.id IN ({a_in}) "
            "AND campaign_asset.status != REMOVED",
        )
        links = [(str(r.campaign.id), str(r.asset.id), du.enum_name(r.campaign_asset.field_type),
                  du.enum_name(r.campaign_asset.status)) for r in rows]
        tlabel = {str(r.campaign.id): f'campanha "{r.campaign.name}" ({r.campaign.id})' for r in rows}
    else:
        rows = du.run_query(
            ga_service, cid,
            "SELECT ad_group.id, ad_group.name, asset.id, ad_group_asset.field_type, ad_group_asset.status "
            f"FROM ad_group_asset WHERE ad_group.id IN ({', '.join(targets)}) AND asset.id IN ({a_in}) "
            "AND ad_group_asset.status != REMOVED",
        )
        links = [(str(r.ad_group.id), str(r.asset.id), du.enum_name(r.ad_group_asset.field_type),
                  du.enum_name(r.ad_group_asset.status)) for r in rows]
        tlabel = {str(r.ad_group.id): f'grupo "{r.ad_group.name}" ({r.ad_group.id})' for r in rows}
    linked_pairs = {(t, a) for t, a, _, _ in links}
    not_linked = [f"{alabel[a]} — {t if lvl != 'CUSTOMER' else 'conta'}"
                  for t in (targets or [""]) for a in assets_ if (t, a) not in linked_pairs]
    if not links:
        raise ToolError("Nada a remover: nenhuma dessas extensões está ligada ali.")

    svc_name, req_type, op_type, method, path = {
        "CUSTOMER": ("CustomerAssetService", "MutateCustomerAssetsRequest", "CustomerAssetOperation",
                     "mutate_customer_assets", "customerAssets/{a}~{ft}"),
        "CAMPAIGN": ("CampaignAssetService", "MutateCampaignAssetsRequest", "CampaignAssetOperation",
                     "mutate_campaign_assets", "campaignAssets/{t}~{a}~{ft}"),
        "AD_GROUP": ("AdGroupAssetService", "MutateAdGroupAssetsRequest", "AdGroupAssetOperation",
                     "mutate_ad_group_assets", "adGroupAssets/{t}~{a}~{ft}"),
    }[lvl]
    service = utils.get_googleads_service_from_client(ga_client, svc_name)
    request = ga_client.get_type(req_type)
    request.customer_id = cid
    for t, a, ft, _ in links:
        op = ga_client.get_type(op_type)
        op.remove = f"customers/{cid}/" + path.format(t=t, a=a, ft=ft)
        request.operations.append(op)

    def text(link: tuple[str, str, str, str]) -> str:
        t, a, ft, st = link
        return f"{alabel[a]} como {ft} — {tlabel.get(t, t)} ({st})"

    change_items = [pac.ChangeItem("REMOVE", "Ligação de extensão", tlabel.get(l[0], l[0]), l[2], "(desligada)", text(l))
                    for l in links]

    def _validate() -> None:
        request.validate_only = True
        getattr(service, method)(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = getattr(service, method)(request=request)
        for link, res in zip(links, response.results):
            change_log.record_change(
                tool="remove_asset_links", customer_id=cid, item=f"Extensão — {text(link)}",
                before={"ligada": text(link)}, after="(desligada)", result=res.resource_name,
            )
        return f"{len(links)} ligação(ões) removida(s): " + "; ".join(text(l) for l in links)

    result = pac.propose_and_confirm(
        customer_id=cid, validate_only=validate_only, checksum=checksum,
        operation_payload={"tool": "remove_asset_links", "level": lvl, "links": [list(l) for l in links]},
        change_items=change_items, validate_fn=_validate, commit_fn=_commit,
        error_prefix="Failed to remove asset links",
    )
    summary = (f"Vai REMOVER {len(links)} ligação(ões) de extensão: " + "; ".join(text(l) for l in links)
               + ". As extensões continuam na conta.")
    return _finish(result, validate_only, summary, [], not_linked=not_linked)
