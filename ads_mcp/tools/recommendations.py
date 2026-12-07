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

"""Recommendation tool added in the Dokter fork: dismiss recommendations.

The Google Ads API has no ``validate_only`` for DismissRecommendation, so the
proposal step only READS each recommendation (type, campaign, already
dismissed) and binds the checksum to that state. The dismissal itself happens
only on the ``validate_only=False`` call with the checksum.
"""

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import change_log
from ads_mcp import dokter_utils as du
from ads_mcp import propose_and_confirm as pac
import ads_mcp.utils as utils

recommendations_mcp = FastMCP("recommendations")

MAX_RECOMMENDATIONS_PER_CALL = 200


def _resource_name(cid: str, raw: str) -> str:
    """Accepts 'customers/{cid}/recommendations/{id}' or just '{id}'."""
    text = str(raw).strip()
    if not text:
        raise ToolError("Error: empty recommendation.")
    if text.startswith("customers/"):
        parts = text.split("/")
        if len(parts) != 4 or parts[2] != "recommendations" or not parts[3]:
            raise ToolError(
                f"Error: '{text}' is not a recommendation resource name "
                "('customers/{customer_id}/recommendations/{id}')."
            )
        if parts[1] != cid:
            raise ToolError(
                f"Error: recommendation '{text}' belongs to another account "
                f"(not {cid})."
            )
        return text
    if "/" in text or " " in text:
        raise ToolError(f"Error: '{text}' is not a recommendation ID.")
    return f"customers/{cid}/recommendations/{text}"


def _read(ga_service, cid: str, names: list[str], dismissed: bool) -> list:
    query = (
        "SELECT recommendation.resource_name, recommendation.type, "
        "recommendation.campaign, recommendation.dismissed FROM recommendation "
        "WHERE recommendation.resource_name IN ("
        + ", ".join(du.gaql_string(n) for n in names)
        + ")"
    )
    if dismissed:
        # Dismissed recommendations are only returned when asked for.
        query += " AND recommendation.dismissed = TRUE"
    return du.run_query(ga_service, cid, query)


@recommendations_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def dismiss_recommendations(
    customer_id: str | int,
    recommendations: list[str],
    allowed_types: list[str] | None = None,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Dismisses Google Ads recommendations (nothing else in the account changes).

    Recommendations already dismissed are skipped and reported. Every committed
    dismissal is written to the change log with its type and campaign.

    The Google Ads API has no dry run for dismissals, so the simulation only READS
    each recommendation (type, campaign, whether it is already dismissed).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). Nothing is dismissed; the tool
       returns a `summary`, `change_items` (ativa -> dispensada) and a `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`. If any recommendation changed in
       between (dismissed elsewhere, type changed), the checksum no longer matches
       and nothing is dismissed.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        recommendations: Recommendation resource names
            ('customers/{customer_id}/recommendations/{id}') or just the IDs. Get
            them with the search tool from the `recommendation` resource. Up to 200.
        allowed_types: Optional list of recommendation types (e.g.
            ['KEYWORD', 'CAMPAIGN_BUDGET']). When given, the call is refused if any
            recommendation is of another type.
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only reads and proposes. False dismisses and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    names: list[str] = []
    for raw in recommendations or []:
        name = _resource_name(cid, raw)
        if name not in names:
            names.append(name)
    if not names:
        raise ToolError(
            "Error: 'recommendations' must contain at least one recommendation."
        )
    if len(names) > MAX_RECOMMENDATIONS_PER_CALL:
        raise ToolError(
            f"Error: at most {MAX_RECOMMENDATIONS_PER_CALL} recommendations per call."
        )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    known_types = {
        e.name for e in ga_client.enums.RecommendationTypeEnum
    } - {"UNSPECIFIED", "UNKNOWN"}
    allowed: set[str] | None = None
    if allowed_types:
        allowed = {str(t).strip().upper() for t in allowed_types if str(t).strip()}
        unknown = sorted(allowed - known_types)
        if unknown:
            raise ToolError(
                "Error: unknown recommendation type(s) in 'allowed_types': "
                + ", ".join(unknown)
                + "."
            )

    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    found = {
        r.recommendation.resource_name: r.recommendation
        for r in _read(ga_service, cid, names, dismissed=False)
    }
    rest = [n for n in names if n not in found]
    if rest:
        for r in _read(ga_service, cid, rest, dismissed=True):
            found[r.recommendation.resource_name] = r.recommendation
    missing = [n.rsplit("/", 1)[-1] for n in names if n not in found]
    if missing:
        raise ToolError(
            f"Error: recommendations not found in account {cid} (they may have "
            f"expired; list them again): {', '.join(missing)}."
        )

    if allowed is not None:
        refused = [
            f"{n.rsplit('/', 1)[-1]} ({du.enum_name(found[n].type_)})"
            for n in names
            if du.enum_name(found[n].type_) not in allowed
        ]
        if refused:
            raise ToolError(
                "Error: nothing dismissed. Recommendations of a type outside "
                f"allowed_types ({', '.join(sorted(allowed))}): "
                + ", ".join(refused)
                + "."
            )

    campaign_names: dict[str, str] = {}
    campaign_rns = sorted(
        {found[n].campaign for n in names if found[n].campaign}
    )
    if campaign_rns:
        for r in du.run_query(
            ga_service,
            cid,
            "SELECT campaign.resource_name, campaign.name FROM campaign "
            "WHERE campaign.resource_name IN ("
            + ", ".join(du.gaql_string(c) for c in campaign_rns)
            + ")",
        ):
            campaign_names[r.campaign.resource_name] = r.campaign.name

    def label(name: str) -> str:
        rec = found[name]
        rid = name.rsplit("/", 1)[-1]
        rtype = du.enum_name(rec.type_)
        if rec.campaign:
            camp_id = rec.campaign.rsplit("/", 1)[-1]
            where = (
                f'campanha "{campaign_names.get(rec.campaign, "?")}" ({camp_id})'
            )
        else:
            where = "conta"
        return f"{rtype} — {where} ({rid})"

    to_dismiss = [n for n in names if not found[n].dismissed]
    already = [label(n) for n in names if found[n].dismissed]
    if not to_dismiss:
        raise ToolError(
            "Nada a dispensar: todas as recomendações já estão dispensadas."
        )

    operation_payload = {
        "tool": "dismiss_recommendations",
        # Bound to what was read now: type and dismissed state of each one.
        "recommendations": [
            {"name": n, "type": du.enum_name(found[n].type_), "dismissed": False}
            for n in to_dismiss
        ],
        "allowed_types": sorted(allowed) if allowed is not None else None,
    }
    change_items = [
        pac.ChangeItem(
            operation="UPDATE",
            entity_readable="Recomendação",
            primary_key_readable=label(n),
            field_readable="Situação",
            value_readable="dispensada",
            original_value_readable="ativa",
        )
        for n in to_dismiss
    ]

    def _commit() -> str:
        service = utils.get_googleads_service_from_client(
            ga_client, "RecommendationService"
        )
        request = ga_client.get_type("DismissRecommendationRequest")
        request.customer_id = cid
        for n in to_dismiss:
            op = type(request).DismissRecommendationOperation(resource_name=n)
            request.operations.append(op)
        response = service.dismiss_recommendation(request=request)
        results = [r.resource_name for r in response.results]
        for n, res in zip(to_dismiss, results):
            change_log.record_change(
                tool="dismiss_recommendations",
                customer_id=cid,
                item=f"Recomendação {label(n)}",
                before={"situacao": "ativa"},
                after={"situacao": "dispensada"},
                result=res,
            )
        return (
            f"Dispensadas {len(results)} recomendação(ões): "
            + "; ".join(label(n) for n in to_dismiss)
            + (f". Já dispensadas: {'; '.join(already)}." if already else ".")
        )

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=None,
        commit_fn=_commit,
        error_prefix="Failed to dismiss recommendations",
    )
    if not validate_only:
        return result
    summary = (
        f"Vai dispensar {len(to_dismiss)} recomendação(ões) (nada foi dispensado "
        "ainda; a API não simula dispensa, então só foram lidas): "
        + "; ".join(label(n) for n in to_dismiss)
        + "."
    )
    return du.with_summary(result, summary, already_dismissed=already)


# Types this tool applies: they add a keyword, an asset or an ad. Types that move
# money, change the bid strategy or widen the reach (budget, opt-ins, broad match...)
# are refused: those go through the dedicated tools after the user decides.
APPLICABLE_TYPES = frozenset({
    "KEYWORD",
    "SITELINK_ASSET",
    "CALLOUT_ASSET",
    "CALL_ASSET",
    "RESPONSIVE_SEARCH_AD",
    "RESPONSIVE_SEARCH_AD_ASSET",
    "RESPONSIVE_SEARCH_AD_IMPROVE_AD_STRENGTH",
})


@recommendations_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def apply_recommendations(
    customer_id: str | int,
    recommendations: list[str],
    allowed_types: list[str],
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Applies Google Ads recommendations that add a keyword, an asset or an ad.

    Only these types can be applied: KEYWORD, SITELINK_ASSET, CALLOUT_ASSET,
    CALL_ASSET, RESPONSIVE_SEARCH_AD,
    RESPONSIVE_SEARCH_AD_ASSET, RESPONSIVE_SEARCH_AD_IMPROVE_AD_STRENGTH. Budget,
    bid strategy, opt-in (search partners, display expansion, Performance Max...) and
    broad match recommendations are refused: use the dedicated tools or dismiss them.
    `allowed_types` is required and the call is refused if any recommendation is of
    another type. Dismissed recommendations are skipped. Each one is applied with
    Google's suggested content; if Google needs more data for one, the API refuses
    and nothing is applied. Every applied recommendation goes to the change log.

    The Google Ads API has no dry run for applying, so the simulation only READS
    each recommendation (type, campaign, suggested keyword).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). Nothing is applied; the tool
       returns a `summary`, `change_items` and a `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`. If a recommendation changed in between,
       the checksum no longer matches and nothing is applied.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        recommendations: Recommendation resource names or IDs (from the search tool,
            resource `recommendation`). Up to 200.
        allowed_types: Types the user agreed to apply (e.g. ['KEYWORD']). Required.
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only reads and proposes. False applies and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    names: list[str] = []
    for raw in recommendations or []:
        name = _resource_name(cid, raw)
        if name not in names:
            names.append(name)
    if not names:
        raise ToolError(
            "Error: 'recommendations' must contain at least one recommendation."
        )
    if len(names) > MAX_RECOMMENDATIONS_PER_CALL:
        raise ToolError(
            f"Error: at most {MAX_RECOMMENDATIONS_PER_CALL} recommendations per call."
        )
    allowed = {str(t).strip().upper() for t in allowed_types or [] if str(t).strip()}
    if not allowed:
        raise ToolError("Error: 'allowed_types' is required (e.g. ['KEYWORD']).")
    not_applicable = sorted(allowed - APPLICABLE_TYPES)
    if not_applicable:
        raise ToolError(
            "Error: this tool does not apply these types: "
            + ", ".join(not_applicable)
            + ". It applies only: " + ", ".join(sorted(APPLICABLE_TYPES))
            + ". Budget, bids and opt-ins go through the dedicated tools."
        )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    fields = (
        "SELECT recommendation.resource_name, recommendation.type, "
        "recommendation.campaign, recommendation.dismissed, "
        # GAQL accepts the whole keyword_recommendation, not its subfields (v26).
        "recommendation.keyword_recommendation FROM recommendation "
        "WHERE recommendation.resource_name IN ("
    )
    found = {
        r.recommendation.resource_name: r.recommendation
        for r in du.run_query(
            ga_service, cid,
            fields + ", ".join(du.gaql_string(n) for n in names) + ")",
        )
    }
    rest = [n for n in names if n not in found]
    if rest:
        for r in du.run_query(
            ga_service, cid,
            fields + ", ".join(du.gaql_string(n) for n in rest)
            + ") AND recommendation.dismissed = TRUE",
        ):
            found[r.recommendation.resource_name] = r.recommendation
    missing = [n.rsplit("/", 1)[-1] for n in names if n not in found]
    if missing:
        raise ToolError(
            f"Error: recommendations not found in account {cid} (they may have "
            f"expired; list them again): {', '.join(missing)}."
        )
    refused = [
        f"{n.rsplit('/', 1)[-1]} ({du.enum_name(found[n].type_)})"
        for n in names
        if du.enum_name(found[n].type_) not in allowed
    ]
    if refused:
        raise ToolError(
            "Error: nothing applied. Recommendations of a type outside "
            f"allowed_types ({', '.join(sorted(allowed))}): " + ", ".join(refused) + "."
        )

    campaign_names: dict[str, str] = {}
    campaign_rns = sorted({found[n].campaign for n in names if found[n].campaign})
    if campaign_rns:
        for r in du.run_query(
            ga_service, cid,
            "SELECT campaign.resource_name, campaign.name FROM campaign "
            "WHERE campaign.resource_name IN ("
            + ", ".join(du.gaql_string(c) for c in campaign_rns) + ")",
        ):
            campaign_names[r.campaign.resource_name] = r.campaign.name

    def detail(name: str) -> str:
        rec = found[name]
        try:
            kw = rec.keyword_recommendation.keyword
            if kw.text:
                return f' "{kw.text}" [{du.enum_name(kw.match_type)}]'
        except AttributeError:
            pass
        return ""

    def label(name: str) -> str:
        rec = found[name]
        rid = name.rsplit("/", 1)[-1]
        if rec.campaign:
            where = (
                f'campanha "{campaign_names.get(rec.campaign, "?")}" '
                f"({rec.campaign.rsplit('/', 1)[-1]})"
            )
        else:
            where = "conta"
        return f"{du.enum_name(rec.type_)}{detail(name)} — {where} ({rid})"

    to_apply = [n for n in names if not found[n].dismissed]
    dismissed = [label(n) for n in names if found[n].dismissed]
    if not to_apply:
        raise ToolError("Nada a aplicar: todas as recomendações estão dispensadas.")

    operation_payload = {
        "tool": "apply_recommendations",
        "recommendations": [
            {"name": n, "type": du.enum_name(found[n].type_), "detail": detail(n)}
            for n in to_apply
        ],
        "allowed_types": sorted(allowed),
    }
    change_items = [
        pac.ChangeItem(
            operation="UPDATE",
            entity_readable="Recomendação",
            primary_key_readable=label(n),
            field_readable="Situação",
            value_readable="aplicada",
            original_value_readable="aberta",
        )
        for n in to_apply
    ]

    def _commit() -> str:
        service = utils.get_googleads_service_from_client(
            ga_client, "RecommendationService"
        )
        request = ga_client.get_type("ApplyRecommendationRequest")
        request.customer_id = cid
        for n in to_apply:
            op = ga_client.get_type("ApplyRecommendationOperation")
            op.resource_name = n
            request.operations.append(op)
        response = service.apply_recommendation(request=request)
        results = [r.resource_name for r in response.results]
        for n, res in zip(to_apply, results):
            change_log.record_change(
                tool="apply_recommendations",
                customer_id=cid,
                item=f"Recomendação {label(n)}",
                before={"situacao": "aberta"},
                after={"situacao": "aplicada"},
                result=res,
            )
        return f"Aplicadas {len(results)} recomendação(ões): " + "; ".join(
            label(n) for n in to_apply
        )

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=None,
        commit_fn=_commit,
        error_prefix="Failed to apply recommendations",
    )
    if not validate_only:
        return result
    summary = (
        f"Vai aplicar {len(to_apply)} recomendação(ões) com o conteúdo sugerido pelo "
        "Google (nada foi aplicado ainda; a API não simula, então só foram lidas): "
        + "; ".join(label(n) for n in to_apply) + "."
    )
    return du.with_summary(result, summary, already_dismissed=dismissed)
