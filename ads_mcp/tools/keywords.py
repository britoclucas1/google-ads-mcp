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

"""Keyword write tools added in the Dokter fork.

- ``add_negative_keywords``: negative keywords on a campaign or an ad group.
- ``set_keyword_status``: pause or re-enable keywords.

Both follow the server's Propose & Confirm workflow (``validate_only=True`` by
default, then ``validate_only=False`` with the returned checksum) and write
every committed change to the on-disk change log.
"""

from enum import Enum

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import change_log
from ads_mcp import dokter_utils as du
from ads_mcp import propose_and_confirm as pac
import ads_mcp.utils as utils

keywords_mcp = FastMCP("keywords")

MAX_KEYWORDS_PER_CALL = 200


class NegativeLevel(str, Enum):
    CAMPAIGN = "CAMPAIGN"
    AD_GROUP = "AD_GROUP"


class MatchType(str, Enum):
    EXACT = "EXACT"
    PHRASE = "PHRASE"
    BROAD = "BROAD"


class KeywordStatus(str, Enum):
    PAUSED = "PAUSED"
    ENABLED = "ENABLED"


def _value(v: Enum | str) -> str:
    return (v.value if isinstance(v, Enum) else str(v)).strip().upper()


def _normalize_texts(keywords: list[str]) -> list[str]:
    """Strips, collapses spaces and removes case-insensitive duplicates."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in keywords or []:
        text = " ".join(str(raw).split())
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        result.append(text)
    return result


@keywords_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def add_negative_keywords(
    customer_id: str | int,
    level: NegativeLevel,
    target_id: str | int,
    keywords: list[str],
    match_type: MatchType,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Adds negative keywords to a campaign or to an ad group.

    Negatives that already exist at that level with the same text and match type
    are skipped and reported. Every committed negative is written to the change log.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The Google Ads API validates the
       request without changing anything and the tool returns a `summary`,
       `change_items` and a `checksum`.
    2. Show the summary and the change_items to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads customer ID of the account (digits, e.g. '1234567890').
        level: 'CAMPAIGN' (negative for the whole campaign) or 'AD_GROUP' (only that ad group).
        target_id: ID of the campaign (level CAMPAIGN) or of the ad group (level AD_GROUP).
        keywords: Texts of the negative keywords, without match-type symbols
            (e.g. ["gratuito", "curso online"]). Up to 200 per call.
        match_type: 'EXACT', 'PHRASE' or 'BROAD'. Applies to every keyword of the call.
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only simulates and proposes. False commits and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    tid = du.require_id(target_id, "target_id")
    level_v = _value(level)
    match_v = _value(match_type)
    if level_v not in NegativeLevel.__members__:
        raise ToolError("Error: 'level' must be 'CAMPAIGN' or 'AD_GROUP'.")
    if match_v not in MatchType.__members__:
        raise ToolError(
            "Error: 'match_type' must be 'EXACT', 'PHRASE' or 'BROAD'."
        )
    texts = _normalize_texts(keywords)
    if not texts:
        raise ToolError("Error: 'keywords' must contain at least one text.")
    if len(texts) > MAX_KEYWORDS_PER_CALL:
        raise ToolError(
            f"Error: at most {MAX_KEYWORDS_PER_CALL} keywords per call."
        )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )

    if level_v == "CAMPAIGN":
        rows = du.run_query(
            ga_service,
            cid,
            f"SELECT campaign.id, campaign.name FROM campaign WHERE campaign.id = {tid}",
        )
        if not rows:
            raise ToolError(
                f"Error: campaign {tid} not found in account {cid}."
            )
        target_label = f'Campanha "{rows[0].campaign.name}" ({tid})'
        existing_rows = du.run_query(
            ga_service,
            cid,
            "SELECT campaign_criterion.keyword.text, campaign_criterion.keyword.match_type "
            f"FROM campaign_criterion WHERE campaign.id = {tid} "
            "AND campaign_criterion.negative = TRUE AND campaign_criterion.type = KEYWORD",
        )
        existing = {
            (
                r.campaign_criterion.keyword.text.lower(),
                du.enum_name(r.campaign_criterion.keyword.match_type),
            )
            for r in existing_rows
        }
    else:
        rows = du.run_query(
            ga_service,
            cid,
            "SELECT ad_group.id, ad_group.name, campaign.name FROM ad_group "
            f"WHERE ad_group.id = {tid}",
        )
        if not rows:
            raise ToolError(
                f"Error: ad group {tid} not found in account {cid}."
            )
        target_label = (
            f'Grupo "{rows[0].ad_group.name}" ({tid}) da campanha '
            f'"{rows[0].campaign.name}"'
        )
        existing_rows = du.run_query(
            ga_service,
            cid,
            "SELECT ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type "
            f"FROM ad_group_criterion WHERE ad_group.id = {tid} "
            "AND ad_group_criterion.negative = TRUE AND ad_group_criterion.type = KEYWORD",
        )
        existing = {
            (
                r.ad_group_criterion.keyword.text.lower(),
                du.enum_name(r.ad_group_criterion.keyword.match_type),
            )
            for r in existing_rows
        }

    to_add = [t for t in texts if (t.lower(), match_v) not in existing]
    skipped = [t for t in texts if (t.lower(), match_v) in existing]
    if not to_add:
        raise ToolError(
            "Nothing to add: every keyword already exists as a "
            f"{match_v} negative in {target_label}."
        )

    match_enum = getattr(ga_client.enums.KeywordMatchTypeEnum, match_v)
    operations = []
    for text in to_add:
        if level_v == "CAMPAIGN":
            op = ga_client.get_type("CampaignCriterionOperation")
            crit = op.create
            crit.campaign = f"customers/{cid}/campaigns/{tid}"
        else:
            op = ga_client.get_type("AdGroupCriterionOperation")
            crit = op.create
            crit.ad_group = f"customers/{cid}/adGroups/{tid}"
        crit.negative = True
        crit.keyword.text = text
        crit.keyword.match_type = match_enum
        operations.append(op)

    if level_v == "CAMPAIGN":
        service = utils.get_googleads_service_from_client(
            ga_client, "CampaignCriterionService"
        )
        request = ga_client.get_type("MutateCampaignCriteriaRequest")
        mutate = service.mutate_campaign_criteria
    else:
        service = utils.get_googleads_service_from_client(
            ga_client, "AdGroupCriterionService"
        )
        request = ga_client.get_type("MutateAdGroupCriteriaRequest")
        mutate = service.mutate_ad_group_criteria
    request.customer_id = cid
    request.operations.extend(operations)

    operation_payload = {
        "tool": "add_negative_keywords",
        "level": level_v,
        "target_id": tid,
        "match_type": match_v,
        "keywords": to_add,
    }
    change_items = [
        pac.ChangeItem(
            operation="CREATE",
            entity_readable="Palavra-chave negativa",
            primary_key_readable=target_label,
            field_readable=f"Negativa ({match_v})",
            value_readable=text,
            original_value_readable="(não existe)",
        )
        for text in to_add
    ]

    def _validate() -> None:
        request.validate_only = True
        mutate(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = mutate(request=request)
        names = [r.resource_name for r in response.results]
        for text, name in zip(to_add, names):
            change_log.record_change(
                tool="add_negative_keywords",
                customer_id=cid,
                item=f'{target_label} — negativa {match_v} "{text}"',
                before="(não existia)",
                after={"negativa": text, "correspondencia": match_v},
                result=name,
            )
        return (
            f"Adicionadas {len(names)} negativas {match_v} em {target_label}: "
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
        error_prefix="Failed to add negative keywords",
    )
    if not validate_only:
        return result
    summary = (
        f"Vai adicionar {len(to_add)} negativa(s) {match_v} em {target_label}: "
        + ", ".join(f'"{t}"' for t in to_add)
        + "."
    )
    return du.with_summary(result, summary, already_exist=skipped)


@keywords_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def set_keyword_status(
    customer_id: str | int,
    keywords: list[str],
    status: KeywordStatus,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Pauses or re-enables keywords (positive keywords of ad groups).

    Keywords already in the requested status are skipped and reported. Every
    committed change is written to the change log with the status before and after.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The tool reads the current status,
       validates the change without applying it and returns a `summary`,
       `change_items` (before -> after) and a `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`. If the keywords changed in between,
       the checksum no longer matches and nothing is applied.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        keywords: Keywords as '{ad_group_id}~{criterion_id}' (e.g. ['123~456']).
            Get them with the search tool from ad_group_criterion
            (ad_group.id and ad_group_criterion.criterion_id). Up to 200 per call.
        status: 'PAUSED' to pause or 'ENABLED' to re-enable.
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only simulates and proposes. False commits and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    status_v = _value(status)
    if status_v not in KeywordStatus.__members__:
        raise ToolError("Error: 'status' must be 'PAUSED' or 'ENABLED'.")

    ids: list[str] = []
    for raw in keywords or []:
        parts = str(raw).strip().split("~")
        if len(parts) != 2 or not all(p.strip().isdigit() for p in parts):
            raise ToolError(
                f"Error: '{raw}' is not in '{{ad_group_id}}~{{criterion_id}}' format."
            )
        key = f"{parts[0].strip()}~{parts[1].strip()}"
        if key not in ids:
            ids.append(key)
    if not ids:
        raise ToolError("Error: 'keywords' must contain at least one keyword.")
    if len(ids) > MAX_KEYWORDS_PER_CALL:
        raise ToolError(
            f"Error: at most {MAX_KEYWORDS_PER_CALL} keywords per call."
        )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    names = [f"customers/{cid}/adGroupCriteria/{k}" for k in ids]
    rows = du.run_query(
        ga_service,
        cid,
        "SELECT ad_group_criterion.resource_name, ad_group_criterion.keyword.text, "
        "ad_group_criterion.keyword.match_type, ad_group_criterion.status, "
        "ad_group_criterion.negative, ad_group_criterion.type, ad_group.name, "
        "campaign.name FROM ad_group_criterion WHERE ad_group_criterion.resource_name IN ("
        + ", ".join(du.gaql_string(n) for n in names)
        + ")",
    )
    found = {r.ad_group_criterion.resource_name: r for r in rows}
    missing = [k for k, n in zip(ids, names) if n not in found]
    if missing:
        raise ToolError(
            f"Error: keywords not found in account {cid}: {', '.join(missing)}."
        )

    current: dict[str, str] = {}
    to_change: list[tuple[str, str, object]] = []
    unchanged: list[str] = []
    for key, name in zip(ids, names):
        row = found[name]
        crit = row.ad_group_criterion
        if du.enum_name(crit.type) != "KEYWORD" or crit.negative:
            raise ToolError(
                f"Error: {key} is not a positive keyword (negatives are not paused; "
                "remove them in Google Ads instead)."
            )
        before = du.enum_name(crit.status)
        if before == "REMOVED":
            raise ToolError(f"Error: keyword {key} was removed.")
        current[key] = before
        if before == status_v:
            unchanged.append(key)
        else:
            to_change.append((key, name, row))
    if not to_change:
        raise ToolError(
            f"Nothing to change: every keyword is already {status_v}."
        )

    status_enum = getattr(ga_client.enums.AdGroupCriterionStatusEnum, status_v)
    service = utils.get_googleads_service_from_client(
        ga_client, "AdGroupCriterionService"
    )
    request = ga_client.get_type("MutateAdGroupCriteriaRequest")
    request.customer_id = cid
    labels: dict[str, str] = {}
    for key, name, row in to_change:
        op = ga_client.get_type("AdGroupCriterionOperation")
        op.update.resource_name = name
        op.update.status = status_enum
        op.update_mask.paths.append("status")
        request.operations.append(op)
        crit = row.ad_group_criterion
        labels[key] = (
            f'"{crit.keyword.text}" [{du.enum_name(crit.keyword.match_type)}] '
            f'— grupo "{row.ad_group.name}", campanha "{row.campaign.name}" ({key})'
        )

    operation_payload = {
        "tool": "set_keyword_status",
        "status": status_v,
        # Bound to the status read now: if it changes before the confirmation,
        # the checksum stops matching and nothing is applied.
        "current": {k: current[k] for k, _, _ in to_change},
    }
    change_items = [
        pac.ChangeItem(
            operation="UPDATE",
            entity_readable="Palavra-chave",
            primary_key_readable=labels[key],
            field_readable="Status",
            value_readable=status_v,
            original_value_readable=current[key],
        )
        for key, _, _ in to_change
    ]

    def _validate() -> None:
        request.validate_only = True
        service.mutate_ad_group_criteria(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = service.mutate_ad_group_criteria(request=request)
        for (key, _, _), res in zip(to_change, response.results):
            change_log.record_change(
                tool="set_keyword_status",
                customer_id=cid,
                item=f"Palavra-chave {labels[key]}",
                before={"status": current[key]},
                after={"status": status_v},
                result=res.resource_name,
            )
        verb = "Pausadas" if status_v == "PAUSED" else "Reativadas"
        return f"{verb} {len(to_change)} palavra(s)-chave: " + "; ".join(
            labels[k] for k, _, _ in to_change
        )

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to change keyword status",
    )
    if not validate_only:
        return result
    verb = "pausar" if status_v == "PAUSED" else "reativar"
    summary = f"Vai {verb} {len(to_change)} palavra(s)-chave."
    return du.with_summary(result, summary, already_in_status=unchanged)
