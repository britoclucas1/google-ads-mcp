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

"""Dokter fork: create a complete Search campaign in one atomic request.

Budget, campaign, language, locations, negatives, ad groups, keywords and one
responsive search ad per group. The campaign is ALWAYS created PAUSED: nothing
spends until someone enables it with ``campaigns_set_status``. Applying needs
``validate_only=False``, the checksum AND ``confirm_apply=True``.
"""

import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from ads_mcp import change_log
from ads_mcp import dokter_utils as du
from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools.ads import DESCRIPTION_MAX, HEADLINE_MAX, PATH_MAX, _clean
from ads_mcp.tools.campaigns import campaigns_mcp
from ads_mcp.tools.keyword_planner import PORTUGUESE, resolve_locations
from ads_mcp.tools.keywords import _blocking_negative
import ads_mcp.utils as utils

MAX_AD_GROUPS = 20
MAX_KEYWORDS_TOTAL = 500
MAX_NEGATIVES = 200
_STRATEGIES = ("MAXIMIZE_CLICKS", "MAXIMIZE_CONVERSIONS", "MANUAL_CPC")
_STRATEGY_PT = {"MAXIMIZE_CLICKS": "Maximizar cliques", "MAXIMIZE_CONVERSIONS": "Maximizar conversões",
                "MANUAL_CPC": "CPC manual"}
_MATCHES = ("EXACT", "PHRASE", "BROAD")


class NewAdGroup(BaseModel):
    name: str = Field(description="Ad group name, e.g. 'Rinoplastia'")
    keywords: list[str] = Field(description="Keywords of this ad group")
    match_type: str = Field(default="PHRASE", description="EXACT, PHRASE (default) or BROAD")
    headlines: list[str] = Field(description="3 to 15 headlines, up to 30 characters")
    descriptions: list[str] = Field(description="2 to 4 descriptions, up to 90 characters")
    final_url: str = Field(description="Landing page URL")
    path1: str | None = Field(default=None, description="Optional display path (up to 15)")
    path2: str | None = Field(default=None, description="Optional second display path (up to 15)")


def _texts(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for v in values or []:
        t = " ".join(str(v).split())
        if t and t.lower() not in {x.lower() for x in out}:
            out.append(t)
    return out


def _date(value: str | None, field: str) -> datetime.date | None:
    if not value:
        return None
    try:
        return datetime.date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise ToolError(f"Error: '{field}' must be YYYY-MM-DD.") from exc


@campaigns_mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def create_search_campaign(
    customer_id: str | int,
    name: str,
    daily_budget: float,
    locations: list[str],
    ad_groups: list[NewAdGroup],
    bidding_strategy: str = "MAXIMIZE_CLICKS",
    max_cpc: float | None = None,
    target_cpa: float | None = None,
    presence_only: bool = True,
    negative_keywords: list[str] | None = None,
    negative_match_type: str = "PHRASE",
    search_partners: bool = False,
    language_id: str = PORTUGUESE,
    start_date: str | None = None,
    end_date: str | None = None,
    confirm_apply: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a complete Search campaign, PAUSED, in one atomic request.

    Creates: its own daily budget, the campaign (Google Search only, no Display; search
    partners optional), language, locations ("presence only" by default — people in the
    place), campaign negative keywords, and for each ad group its keywords and one
    responsive search ad. The campaign is ALWAYS created PAUSED: nothing spends until it
    is enabled with `campaigns_set_status` (separate approval). A campaign with the
    same name is refused. Ad schedule, device adjustments and extensions are added
    afterwards with the targeting_* and assets_* tools.

    Bidding: MAXIMIZE_CLICKS (default; `max_cpc` = optional CPC ceiling),
    MAXIMIZE_CONVERSIONS (`target_cpa` optional; needs conversion tracking) or
    MANUAL_CPC (`max_cpc` required = bid of every ad group).

    Propose & Confirm Workflow:
    1. Call with `validate_only=True` (the default): the Google Ads API validates the
       whole campaign without creating anything; returns `summary`, `change_items` and
       `checksum`.
    2. Show the summary to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters, the `checksum` AND `confirm_apply=True`.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        name: Campaign name (unique in the account).
        daily_budget: Daily budget in the account currency (e.g. 30 = R$ 30,00).
        locations: Places to target: city/state names in Brazil or geo target IDs.
        ad_groups: 1 to 20 groups, each {name, keywords, match_type, headlines, descriptions, final_url, path1, path2}.
        bidding_strategy: MAXIMIZE_CLICKS (default), MAXIMIZE_CONVERSIONS or MANUAL_CPC.
        max_cpc: CPC ceiling (MAXIMIZE_CLICKS, optional) or ad group bid (MANUAL_CPC, required).
        target_cpa: Target CPA for MAXIMIZE_CONVERSIONS (optional).
        presence_only: True (default) = only people in the places; False = presence or interest.
        negative_keywords: Campaign negative keywords.
        negative_match_type: EXACT, PHRASE (default) or BROAD, for all negatives.
        search_partners: Also show on Google search partners (default False).
        language_id: Language constant ID (default 1014 = Portuguese).
        start_date: Optional start date YYYY-MM-DD (default: when enabled).
        end_date: Optional end date YYYY-MM-DD.
        confirm_apply: Must be True to create (only after the user approved the summary).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only proposes. False creates and needs `checksum` and `confirm_apply=True`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    if not validate_only and not confirm_apply:
        raise ToolError(
            "Error: nothing created. Creating a campaign needs confirm_apply=True together "
            "with validate_only=False and the checksum, and only after the user approved the summary."
        )
    cname = " ".join(str(name or "").split())
    if not cname or len(cname) > 255:
        raise ToolError("Error: 'name' must have 1 to 255 characters.")
    budget_micros = du.amount_to_micros(daily_budget, "daily_budget")
    strategy = str(bidding_strategy).strip().upper()
    if strategy not in _STRATEGIES:
        raise ToolError(f"Error: 'bidding_strategy' must be one of {', '.join(_STRATEGIES)}.")
    cpc_micros = du.amount_to_micros(max_cpc, "max_cpc") if max_cpc is not None else None
    cpa_micros = du.amount_to_micros(target_cpa, "target_cpa") if target_cpa is not None else None
    if strategy == "MANUAL_CPC" and cpc_micros is None:
        raise ToolError("Error: MANUAL_CPC needs 'max_cpc'.")
    if strategy != "MAXIMIZE_CONVERSIONS" and cpa_micros is not None:
        raise ToolError("Error: 'target_cpa' is only for MAXIMIZE_CONVERSIONS.")
    if strategy == "MAXIMIZE_CONVERSIONS" and cpc_micros is not None:
        raise ToolError("Error: MAXIMIZE_CONVERSIONS does not take 'max_cpc'.")
    neg_match = str(negative_match_type).strip().upper()
    if neg_match not in _MATCHES:
        raise ToolError("Error: 'negative_match_type' must be EXACT, PHRASE or BROAD.")
    negatives = _texts(negative_keywords)
    if len(negatives) > MAX_NEGATIVES:
        raise ToolError(f"Error: at most {MAX_NEGATIVES} negative keywords.")
    if not locations:
        raise ToolError("Error: 'locations' is required (a campaign without places shows everywhere).")
    today = datetime.datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    start = _date(start_date, "start_date")
    end = _date(end_date, "end_date")
    if start and start < today:
        raise ToolError("Error: 'start_date' cannot be in the past.")
    if end and end < (start or today):
        raise ToolError("Error: 'end_date' must be on or after the start.")
    lang = du.require_id(language_id, "language_id")

    groups: list[dict[str, Any]] = []
    raw_groups = [g if isinstance(g, NewAdGroup) else NewAdGroup(**dict(g)) for g in ad_groups or []]
    if not 1 <= len(raw_groups) <= MAX_AD_GROUPS:
        raise ToolError(f"Error: give 1 to {MAX_AD_GROUPS} ad groups.")
    for g in raw_groups:
        gname = " ".join(g.name.split())
        if not gname:
            raise ToolError("Error: every ad group needs a 'name'.")
        if gname.lower() in {x["name"].lower() for x in groups}:
            raise ToolError(f'Error: repeated ad group name "{gname}".')
        match = g.match_type.strip().upper()
        if match not in _MATCHES:
            raise ToolError(f'Error: ad group "{gname}": match_type must be EXACT, PHRASE or BROAD.')
        kws = _texts(g.keywords)
        if not kws:
            raise ToolError(f'Error: ad group "{gname}" needs keywords.')
        url = g.final_url.strip()
        if not url.startswith(("http://", "https://")):
            raise ToolError(f'Error: ad group "{gname}": final_url must start with http:// or https://.')
        p1, p2 = (g.path1 or "").strip(), (g.path2 or "").strip()
        if p2 and not p1:
            raise ToolError(f'Error: ad group "{gname}": path2 needs path1.')
        if len(p1) > PATH_MAX or len(p2) > PATH_MAX:
            raise ToolError(f'Error: ad group "{gname}": paths have at most {PATH_MAX} characters.')
        groups.append({
            "name": gname, "match": match, "keywords": kws, "url": url, "paths": [p1, p2],
            "headlines": _clean(g.headlines, f'headline (group "{gname}")', 3, 15, HEADLINE_MAX),
            "descriptions": _clean(g.descriptions, f'description (group "{gname}")', 2, 4, DESCRIPTION_MAX),
        })
    if sum(len(g["keywords"]) for g in groups) > MAX_KEYWORDS_TOTAL:
        raise ToolError(f"Error: at most {MAX_KEYWORDS_TOTAL} keywords in total.")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    if du.run_query(
        ga_service, cid,
        f"SELECT campaign.id FROM campaign WHERE campaign.name = {du.gaql_string(cname)} "
        "AND campaign.status != REMOVED",
    ):
        raise ToolError(f'Error: a campaign named "{cname}" already exists in account {cid}.')
    budget_names = {
        r.campaign_budget.name for r in du.run_query(
            ga_service, cid,
            "SELECT campaign_budget.name FROM campaign_budget WHERE campaign_budget.name LIKE "
            + du.gaql_string(f"Orçamento — {cname}%"),
        )
    }
    budget_name, n = f"Orçamento — {cname}", 2
    while budget_name in budget_names:
        budget_name, n = f"Orçamento — {cname} ({n})", n + 1
    currency_rows = du.run_query(ga_service, cid, "SELECT customer.currency_code FROM customer")
    currency = currency_rows[0].customer.currency_code if currency_rows else ""
    has_conversions = bool(du.run_query(
        ga_service, cid,
        "SELECT conversion_action.id FROM conversion_action WHERE conversion_action.status = ENABLED",
    )) if strategy == "MAXIMIZE_CONVERSIONS" else True
    geos = resolve_locations(ga_client, cid, locations)

    enums = ga_client.enums
    budget_rn = f"customers/{cid}/campaignBudgets/-1"
    camp_rn = f"customers/{cid}/campaigns/-2"
    request = ga_client.get_type("MutateGoogleAdsRequest")
    request.customer_id = cid

    ops: list[Any] = []

    def new_op() -> Any:
        # Appending to a proto-plus repeated field copies the message: build every
        # operation first and add them to the request at the end.
        op = ga_client.get_type("MutateOperation")
        ops.append(op)
        return op

    b = new_op().campaign_budget_operation.create
    b.resource_name = budget_rn
    b.name = budget_name
    b.amount_micros = budget_micros
    b.delivery_method = enums.BudgetDeliveryMethodEnum.STANDARD
    b.explicitly_shared = False

    c = new_op().campaign_operation.create
    c.resource_name = camp_rn
    c.name = cname
    c.status = enums.CampaignStatusEnum.PAUSED
    c.advertising_channel_type = enums.AdvertisingChannelTypeEnum.SEARCH
    c.campaign_budget = budget_rn
    c.contains_eu_political_advertising = (
        enums.EuPoliticalAdvertisingStatusEnum.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING
    )
    c.network_settings.target_google_search = True
    c.network_settings.target_search_network = bool(search_partners)
    c.network_settings.target_content_network = False
    c.network_settings.target_partner_search_network = False
    c.geo_target_type_setting.positive_geo_target_type = (
        enums.PositiveGeoTargetTypeEnum.PRESENCE if presence_only
        else enums.PositiveGeoTargetTypeEnum.PRESENCE_OR_INTEREST
    )
    if strategy == "MAXIMIZE_CLICKS":
        c.target_spend = ga_client.get_type("TargetSpend")
        if cpc_micros is not None:
            c.target_spend.cpc_bid_ceiling_micros = cpc_micros
    elif strategy == "MAXIMIZE_CONVERSIONS":
        c.maximize_conversions = ga_client.get_type("MaximizeConversions")
        if cpa_micros is not None:
            c.maximize_conversions.target_cpa_micros = cpa_micros
    else:
        c.manual_cpc = ga_client.get_type("ManualCpc")
        c.manual_cpc.enhanced_cpc_enabled = False
    if start:
        c.start_date_time = f"{start.isoformat()} 00:00:00"
    if end:
        c.end_date_time = f"{end.isoformat()} 23:59:59"

    cc = new_op().campaign_criterion_operation.create
    cc.campaign = camp_rn
    cc.language.language_constant = f"languageConstants/{lang}"
    for geo, _ in geos:
        cc = new_op().campaign_criterion_operation.create
        cc.campaign = camp_rn
        cc.location.geo_target_constant = geo
    for t in negatives:
        cc = new_op().campaign_criterion_operation.create
        cc.campaign = camp_rn
        cc.negative = True
        cc.keyword.text = t
        cc.keyword.match_type = getattr(enums.KeywordMatchTypeEnum, neg_match)

    for i, g in enumerate(groups):
        ag_rn = f"customers/{cid}/adGroups/-{3 + i}"
        ag = new_op().ad_group_operation.create
        ag.resource_name = ag_rn
        ag.name = g["name"]
        ag.campaign = camp_rn
        ag.status = enums.AdGroupStatusEnum.ENABLED
        ag.type_ = enums.AdGroupTypeEnum.SEARCH_STANDARD
        if strategy == "MANUAL_CPC":
            ag.cpc_bid_micros = cpc_micros
        for t in g["keywords"]:
            k = new_op().ad_group_criterion_operation.create
            k.ad_group = ag_rn
            k.status = enums.AdGroupCriterionStatusEnum.ENABLED
            k.keyword.text = t
            k.keyword.match_type = getattr(enums.KeywordMatchTypeEnum, g["match"])
        ad = new_op().ad_group_ad_operation.create
        ad.ad_group = ag_rn
        ad.status = enums.AdGroupAdStatusEnum.ENABLED
        ad.ad.final_urls.append(g["url"])
        for h in g["headlines"]:
            a = ga_client.get_type("AdTextAsset")
            a.text = h
            ad.ad.responsive_search_ad.headlines.append(a)
        for d in g["descriptions"]:
            a = ga_client.get_type("AdTextAsset")
            a.text = d
            ad.ad.responsive_search_ad.descriptions.append(a)
        if g["paths"][0]:
            ad.ad.responsive_search_ad.path1 = g["paths"][0]
        if g["paths"][1]:
            ad.ad.responsive_search_ad.path2 = g["paths"][1]

    request.mutate_operations.extend(ops)

    money = lambda m: f"{currency} {du.micros_to_amount(m)}".strip()  # noqa: E731
    bid_txt = _STRATEGY_PT[strategy] + (
        f", teto de CPC {money(cpc_micros)}" if strategy == "MAXIMIZE_CLICKS" and cpc_micros else
        f", CPA desejado {money(cpa_micros)}" if cpa_micros else
        f", lance {money(cpc_micros)} por clique" if strategy == "MANUAL_CPC" else "")
    place_txt = "; ".join(label for _, label in geos)
    spec = {
        "nome": cname, "orcamento_diario": money(budget_micros), "orcamento_nome": budget_name,
        "estrategia": bid_txt, "locais": place_txt,
        "quem_ve": "só quem está no local" if presence_only else "presença ou interesse",
        "rede": "Google" + (" + parceiros" if search_partners else ""),
        "idioma": f"languageConstants/{lang}",
        "inicio": start.isoformat() if start else "quando for ativada",
        "fim": end.isoformat() if end else "sem fim",
        "negativas": [f"{t} [{neg_match}]" for t in negatives],
        "grupos": [{"nome": g["name"], "palavras": [f"{t} [{g['match']}]" for t in g["keywords"]],
                    "titulos": g["headlines"], "descricoes": g["descriptions"], "url": g["url"],
                    "caminho": "/".join(p for p in g["paths"] if p)} for g in groups],
    }
    target = f'Campanha nova "{cname}"'
    change_items = [
        pac.ChangeItem("CREATE", "Campanha de pesquisa (PAUSADA)", target, field, value, "(não existe)")
        for field, value in (
            ("Orçamento diário", spec["orcamento_diario"]),
            ("Estratégia", bid_txt),
            ("Locais", f"{place_txt} ({spec['quem_ve']})"),
            ("Rede", spec["rede"]),
            ("Datas", f"{spec['inicio']} a {spec['fim']}"),
            ("Negativas", ", ".join(spec["negativas"]) or "(nenhuma)"),
        )
    ] + [
        pac.ChangeItem("CREATE", "Grupo de anúncios", f'{target} — grupo "{g["name"]}"',
                       f"{len(g['keywords'])} palavras [{g['match']}] + 1 anúncio ({len(g['headlines'])} títulos)",
                       ", ".join(g["keywords"]), "(não existe)")
        for g in groups
    ]

    def _validate() -> None:
        request.validate_only = True
        ga_service.mutate(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = ga_service.mutate(request=request)
        camp_name = response.mutate_operation_responses[1].campaign_result.resource_name
        change_log.record_change(
            tool="create_search_campaign", customer_id=cid, item=f"{target} (pausada)",
            before="(não existia)", after=spec, result=camp_name,
        )
        return (f'Campanha "{cname}" criada PAUSADA ({camp_name.rsplit("/", 1)[-1]}), com '
                f"{len(groups)} grupo(s). Para começar a rodar: campaigns_set_status ENABLED.")

    result = pac.propose_and_confirm(
        customer_id=cid, validate_only=validate_only, checksum=checksum,
        operation_payload={"tool": "create_search_campaign", "spec": spec, "geos": [g for g, _ in geos]},
        change_items=change_items, validate_fn=_validate, commit_fn=_commit,
        error_prefix="Failed to create the campaign",
    )
    if not validate_only:
        return result

    warnings = []
    for g in groups:
        if len(g["headlines"]) < 8:
            warnings.append(f'Grupo "{g["name"]}": menos de 8 títulos costuma deixar a força do anúncio baixa.')
        blocked = [t for t in g["keywords"] for n in negatives if _blocking_negative(t, n, neg_match)]
        if blocked:
            warnings.append(f'Grupo "{g["name"]}": as negativas bloqueiam {", ".join(sorted(set(blocked)))}.')
    if not has_conversions:
        warnings.append("A conta não tem nenhuma ação de conversão ativa: Maximizar conversões não tem o que otimizar.")
    if not presence_only:
        warnings.append("'Presença ou interesse' mostra o anúncio para quem está fora e pesquisa a cidade.")
    monthly = du.micros_to_amount(round(budget_micros * 30.4))
    summary = (
        f'Vai criar a campanha "{cname}" PAUSADA: {money(budget_micros)}/dia (até ~{currency} {monthly}/mês), '
        f"{bid_txt}, {place_txt} ({spec['quem_ve']}), rede {spec['rede']}; "
        + "; ".join(f'grupo "{g["name"]}" com {len(g["keywords"])} palavra(s) e 1 anúncio' for g in groups)
        + (f"; {len(negatives)} negativa(s)" if negatives else "")
        + ". Nada gasta até ativar com campaigns_set_status. Para aplicar: confirm_apply=True."
    )
    if warnings:
        summary += " Atenção: " + " ".join(warnings)
    return du.with_summary(result, summary, warnings=warnings)
