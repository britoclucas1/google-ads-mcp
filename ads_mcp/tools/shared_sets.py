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

"""Negative keyword list tools added in the Dokter fork.

- ``upsert_negative_keyword_list``: creates the list if needed and adds the
  missing terms (never removes a term).
- ``attach_to_campaigns``: applies a negative keyword list to campaigns.

Both follow the Propose & Confirm workflow and write every committed change to
the on-disk change log.
"""

from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import change_log
from ads_mcp import dokter_utils as du
from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools.keywords import MatchType, _normalize_texts, _value
import ads_mcp.utils as utils

shared_sets_mcp = FastMCP("shared_sets")

MAX_ITEMS_PER_CALL = 200
NEGATIVE_KEYWORDS = "NEGATIVE_KEYWORDS"

_SET_FIELDS = (
    "SELECT shared_set.id, shared_set.name, shared_set.type, shared_set.status, "
    "shared_set.member_count, shared_set.reference_count FROM shared_set "
)


def _find_sets_by_name(ga_service: Any, cid: str, name: str) -> list[Any]:
    rows = du.run_query(
        ga_service,
        cid,
        _SET_FIELDS
        + f"WHERE shared_set.name = {du.gaql_string(name)} "
        "AND shared_set.status != REMOVED",
    )
    return [r.shared_set for r in rows]


def _find_set_by_id(ga_service: Any, cid: str, set_id: str) -> Any | None:
    rows = du.run_query(
        ga_service, cid, _SET_FIELDS + f"WHERE shared_set.id = {set_id}"
    )
    return rows[0].shared_set if rows else None


def _set_label(shared_set: Any) -> str:
    return f'Lista "{shared_set.name}" ({shared_set.id})'


@shared_sets_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def upsert_negative_keyword_list(
    customer_id: str | int,
    list_name: str,
    keywords: list[str],
    match_type: MatchType = MatchType.PHRASE,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a negative keyword list (if it does not exist) and adds the missing terms.

    Looks the list up by its exact name. If there is none, it is created as a shared
    set of type NEGATIVE_KEYWORDS together with the terms, in one atomic request.
    Terms already in the list with the same text and match type are skipped and
    reported. Terms are NEVER removed from the list. The list is not applied to any
    campaign here: use `shared_sets_attach_to_campaigns` for that.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The Google Ads API validates the
       request without changing anything and the tool returns a `summary`,
       `change_items` and a `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`. If the list changed in between
       (created elsewhere, terms added), the checksum no longer matches and nothing
       is applied.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        list_name: Exact name of the list (e.g. 'DK | Negativas padrão').
        keywords: Negative terms, without match-type symbols. Up to 200 per call.
        match_type: 'PHRASE' (default), 'EXACT' or 'BROAD'. Applies to every term.
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only simulates and proposes. False commits and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    name = " ".join(str(list_name or "").split())
    if not name:
        raise ToolError("Error: 'list_name' must not be empty.")
    match_v = _value(match_type)
    if match_v not in MatchType.__members__:
        raise ToolError(
            "Error: 'match_type' must be 'EXACT', 'PHRASE' or 'BROAD'."
        )
    texts = _normalize_texts(keywords)
    if not texts:
        raise ToolError("Error: 'keywords' must contain at least one text.")
    if len(texts) > MAX_ITEMS_PER_CALL:
        raise ToolError(f"Error: at most {MAX_ITEMS_PER_CALL} terms per call.")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    sets = _find_sets_by_name(ga_service, cid, name)
    if len(sets) > 1:
        raise ToolError(
            f'Error: more than one shared set is named "{name}" in account {cid} '
            "(" + ", ".join(str(s.id) for s in sets) + "). Rename one in Google Ads."
        )
    existing_set = sets[0] if sets else None
    if existing_set is not None and du.enum_name(existing_set.type_) != NEGATIVE_KEYWORDS:
        raise ToolError(
            f'Error: the shared set "{name}" ({existing_set.id}) is of type '
            f"{du.enum_name(existing_set.type_)}, not {NEGATIVE_KEYWORDS}."
        )

    existing: set[tuple[str, str]] = set()
    if existing_set is not None:
        rows = du.run_query(
            ga_service,
            cid,
            "SELECT shared_criterion.keyword.text, shared_criterion.keyword.match_type "
            f"FROM shared_criterion WHERE shared_set.id = {existing_set.id} "
            "AND shared_criterion.type = KEYWORD",
        )
        existing = {
            (
                r.shared_criterion.keyword.text.lower(),
                du.enum_name(r.shared_criterion.keyword.match_type),
            )
            for r in rows
        }
        set_label = _set_label(existing_set)
    else:
        set_label = f'Lista "{name}" (nova)'

    to_add = [t for t in texts if (t.lower(), match_v) not in existing]
    skipped = [t for t in texts if (t.lower(), match_v) in existing]
    if not to_add:
        raise ToolError(
            f"Nada a acrescentar: todos os termos já existem como {match_v} em {set_label}."
        )

    set_rn = (
        f"customers/{cid}/sharedSets/{existing_set.id}"
        if existing_set is not None
        else f"customers/{cid}/sharedSets/-1"  # temporary id, same request
    )
    match_enum = getattr(ga_client.enums.KeywordMatchTypeEnum, match_v)
    request = ga_client.get_type("MutateGoogleAdsRequest")
    request.customer_id = cid
    if existing_set is None:
        op = ga_client.get_type("MutateOperation")
        op.shared_set_operation.create.resource_name = set_rn
        op.shared_set_operation.create.name = name
        op.shared_set_operation.create.type_ = (
            ga_client.enums.SharedSetTypeEnum.NEGATIVE_KEYWORDS
        )
        request.mutate_operations.append(op)
    for text in to_add:
        op = ga_client.get_type("MutateOperation")
        crit = op.shared_criterion_operation.create
        crit.shared_set = set_rn
        crit.keyword.text = text
        crit.keyword.match_type = match_enum
        request.mutate_operations.append(op)

    operation_payload = {
        "tool": "upsert_negative_keyword_list",
        "list_name": name,
        # Bound to the list found now (or its absence).
        "existing_set_id": str(existing_set.id) if existing_set is not None else None,
        "match_type": match_v,
        "keywords": to_add,
    }
    change_items: list[pac.ChangeItem] = []
    if existing_set is None:
        change_items.append(
            pac.ChangeItem(
                operation="CREATE",
                entity_readable="Lista de palavras-chave negativas",
                primary_key_readable=f'Lista "{name}"',
                field_readable="Lista",
                value_readable=f'"{name}" ({NEGATIVE_KEYWORDS})',
                original_value_readable="(não existe)",
            )
        )
    change_items += [
        pac.ChangeItem(
            operation="CREATE",
            entity_readable="Negativa na lista",
            primary_key_readable=set_label,
            field_readable=f"Negativa ({match_v})",
            value_readable=text,
            original_value_readable="(não existe)",
        )
        for text in to_add
    ]

    def _validate() -> None:
        request.validate_only = True
        ga_service.mutate(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = ga_service.mutate(request=request)
        results = list(response.mutate_operation_responses)
        label = set_label
        if existing_set is None:
            created_rn = results[0].shared_set_result.resource_name
            created_id = created_rn.rsplit("/", 1)[-1]
            label = f'Lista "{name}" ({created_id})'
            change_log.record_change(
                tool="upsert_negative_keyword_list",
                customer_id=cid,
                item=f"Lista de negativas {label}",
                before="(não existia)",
                after={"lista": name, "tipo": NEGATIVE_KEYWORDS},
                result=created_rn,
            )
            results = results[1:]
        for text, res in zip(to_add, results):
            change_log.record_change(
                tool="upsert_negative_keyword_list",
                customer_id=cid,
                item=f'{label} — negativa {match_v} "{text}"',
                before="(não existia)",
                after={"negativa": text, "correspondencia": match_v},
                result=res.shared_criterion_result.resource_name,
            )
        verb = "Criada a lista e adicionadas" if existing_set is None else "Adicionadas"
        return (
            f"{verb} {len(to_add)} negativas {match_v} em {label}: "
            + ", ".join(f'"{t}"' for t in to_add)
            + (f". Já existiam: {', '.join(skipped)}." if skipped else ".")
        )

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to update the negative keyword list",
    )
    if not validate_only:
        return result
    if existing_set is None:
        summary = (
            f'Vai criar a lista de negativas "{name}" e adicionar {len(to_add)} '
            f"termo(s) {match_v}: "
        )
    else:
        summary = f"Vai adicionar {len(to_add)} termo(s) {match_v} em {set_label}: "
    summary += ", ".join(f'"{t}"' for t in to_add) + "."
    return du.with_summary(
        result,
        summary,
        list_exists=existing_set is not None,
        already_exist=skipped,
    )


@shared_sets_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def attach_to_campaigns(
    customer_id: str | int,
    shared_set: str | int,
    campaign_ids: list[str | int],
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Applies a negative keyword list (shared set) to campaigns.

    Campaigns that already have the list are skipped and reported. Removed campaigns
    and lists that are not NEGATIVE_KEYWORDS are refused. Nothing is detached here.
    Every committed link is written to the change log.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The Google Ads API validates the
       request without changing anything and the tool returns a `summary`,
       `change_items` and a `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`. If a campaign got the list in
       between, the checksum no longer matches and nothing is applied.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        shared_set: ID of the list, or its exact name (e.g. 'DK | Negativas padrão').
        campaign_ids: IDs of the campaigns. Up to 200 per call.
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only simulates and proposes. False commits and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    ref = " ".join(str(shared_set or "").split())
    if not ref:
        raise ToolError("Error: 'shared_set' must be the list ID or its exact name.")
    camps: list[str] = []
    for raw in campaign_ids or []:
        camp = du.require_id(raw, "campaign_ids")
        if camp not in camps:
            camps.append(camp)
    if not camps:
        raise ToolError("Error: 'campaign_ids' must contain at least one campaign.")
    if len(camps) > MAX_ITEMS_PER_CALL:
        raise ToolError(f"Error: at most {MAX_ITEMS_PER_CALL} campaigns per call.")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    found_set = _find_set_by_id(ga_service, cid, ref) if ref.isdigit() else None
    if found_set is None:
        sets = _find_sets_by_name(ga_service, cid, ref)
        if len(sets) > 1:
            raise ToolError(
                f'Error: more than one shared set is named "{ref}" in account {cid} '
                "(" + ", ".join(str(s.id) for s in sets) + "). Use the ID."
            )
        found_set = sets[0] if sets else None
    if found_set is None:
        raise ToolError(f'Error: shared set "{ref}" not found in account {cid}.')
    if du.enum_name(found_set.status) == "REMOVED":
        raise ToolError(f"Error: {_set_label(found_set)} was removed.")
    if du.enum_name(found_set.type_) != NEGATIVE_KEYWORDS:
        raise ToolError(
            f"Error: {_set_label(found_set)} is of type "
            f"{du.enum_name(found_set.type_)}, not {NEGATIVE_KEYWORDS}."
        )
    set_label = _set_label(found_set)
    set_rn = f"customers/{cid}/sharedSets/{found_set.id}"

    id_list = ", ".join(camps)
    camp_rows = du.run_query(
        ga_service,
        cid,
        "SELECT campaign.id, campaign.name, campaign.status FROM campaign "
        f"WHERE campaign.id IN ({id_list})",
    )
    campaigns = {str(r.campaign.id): r.campaign for r in camp_rows}
    missing = [c for c in camps if c not in campaigns]
    if missing:
        raise ToolError(
            f"Error: campaigns not found in account {cid}: {', '.join(missing)}."
        )
    removed = [c for c in camps if du.enum_name(campaigns[c].status) == "REMOVED"]
    if removed:
        raise ToolError(
            "Error: nothing applied. Removed campaigns: "
            + ", ".join(f'"{campaigns[c].name}" ({c})' for c in removed)
            + "."
        )

    linked_rows = du.run_query(
        ga_service,
        cid,
        "SELECT campaign.id, campaign_shared_set.status FROM campaign_shared_set "
        f"WHERE shared_set.id = {found_set.id} AND campaign.id IN ({id_list}) "
        "AND campaign_shared_set.status = ENABLED",
    )
    linked = {str(r.campaign.id) for r in linked_rows}

    def camp_label(c: str) -> str:
        return f'Campanha "{campaigns[c].name}" ({c})'

    to_link = [c for c in camps if c not in linked]
    already = [camp_label(c) for c in camps if c in linked]
    if not to_link:
        raise ToolError(
            f"Nada a aplicar: todas as campanhas já têm {set_label}."
        )

    service = utils.get_googleads_service_from_client(
        ga_client, "CampaignSharedSetService"
    )
    request = ga_client.get_type("MutateCampaignSharedSetsRequest")
    request.customer_id = cid
    for c in to_link:
        op = ga_client.get_type("CampaignSharedSetOperation")
        op.create.campaign = f"customers/{cid}/campaigns/{c}"
        op.create.shared_set = set_rn
        request.operations.append(op)

    operation_payload = {
        "tool": "attach_to_campaigns",
        "shared_set_id": str(found_set.id),
        # Bound to the campaigns that do not have the list now.
        "campaigns": to_link,
    }
    change_items = [
        pac.ChangeItem(
            operation="CREATE",
            entity_readable="Lista de negativas na campanha",
            primary_key_readable=camp_label(c),
            field_readable="Lista de negativas",
            value_readable=set_label,
            original_value_readable="(sem a lista)",
        )
        for c in to_link
    ]

    def _validate() -> None:
        request.validate_only = True
        service.mutate_campaign_shared_sets(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = service.mutate_campaign_shared_sets(request=request)
        for c, res in zip(to_link, response.results):
            change_log.record_change(
                tool="attach_to_campaigns",
                customer_id=cid,
                item=f"{camp_label(c)} — {set_label}",
                before="(sem a lista)",
                after={"lista": found_set.name, "lista_id": str(found_set.id)},
                result=res.resource_name,
            )
        return (
            f"{set_label} aplicada em {len(to_link)} campanha(s): "
            + "; ".join(camp_label(c) for c in to_link)
            + (f". Já tinham a lista: {'; '.join(already)}." if already else ".")
        )

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to apply the negative keyword list",
    )
    if not validate_only:
        return result
    summary = (
        f"Vai aplicar {set_label} em {len(to_link)} campanha(s): "
        + "; ".join(camp_label(c) for c in to_link)
        + "."
    )
    return du.with_summary(result, summary, already_attached=already)
