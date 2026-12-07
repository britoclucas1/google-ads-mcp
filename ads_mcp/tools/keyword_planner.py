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

"""Keyword Planner tools added in the Dokter fork (read-only).

KeywordPlanIdeaService is not available to developer tokens at the Explorer
access level; the tools then explain that the Basic level is needed.
"""

from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException
from mcp.types import ToolAnnotations

from ads_mcp import dokter_utils as du
import ads_mcp.utils as utils

keyword_planner_mcp = FastMCP("keyword_planner")

PORTUGUESE = "1014"
BRAZIL = "2076"
MAX_SEEDS = 20
MAX_KEYWORDS = 200

_ACCESS_HINTS = (
    "DEVELOPER_TOKEN_NOT_APPROVED",
    "NOT_ALLOWED",
    "PERMISSION_DENIED",
    "access level",
    "Basic",
    "Explorer",
)


def _api_error(ex: GoogleAdsException) -> ToolError:
    text = utils.format_google_ads_error(ex)
    if any(h.lower() in text.lower() for h in _ACCESS_HINTS):
        text += (
            "\n\nO Planejador de palavras-chave da API não é liberado no nível de acesso "
            "Exploração; ele precisa do nível Básico (pedir no Centro de API da conta "
            "de administrador do token de desenvolvedor)."
        )
    return ToolError(text)


def resolve_locations(ga_client: Any, cid: str, locations: list[str] | None) -> list[tuple[str, str]]:
    """Geo target IDs or names (Brazil) -> [(resource_name, label)]. Default: Brazil."""
    if not locations:
        return [(f"geoTargetConstants/{BRAZIL}", "Brasil")]
    ids = [str(l).strip() for l in locations if str(l).strip().isdigit()]
    names = [str(l).strip() for l in locations if str(l).strip() and not str(l).strip().isdigit()]
    out: list[tuple[str, str]] = []
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    if ids:
        rows = du.run_query(
            ga_service, cid,
            "SELECT geo_target_constant.id, geo_target_constant.canonical_name "
            "FROM geo_target_constant WHERE geo_target_constant.id IN ("
            + ", ".join(ids) + ")",
        )
        known = {str(r.geo_target_constant.id): r.geo_target_constant.canonical_name for r in rows}
        unknown = [i for i in ids if i not in known]
        if unknown:
            raise ToolError(f"Error: unknown location IDs: {', '.join(unknown)}.")
        out += [(f"geoTargetConstants/{i}", known[i]) for i in ids]
    if names:
        service = utils.get_googleads_service_from_client(ga_client, "GeoTargetConstantService")
        request = ga_client.get_type("SuggestGeoTargetConstantsRequest")
        request.locale = "pt"
        request.country_code = "BR"
        request.location_names.names.extend(names)
        try:
            response = service.suggest_geo_target_constants(request=request)
        except GoogleAdsException as ex:
            raise ToolError(utils.format_google_ads_error(ex)) from ex
        best: dict[str, Any] = {}
        for s in response.geo_target_constant_suggestions:
            term = s.search_term.strip().lower()
            if term not in best and du.enum_name(s.geo_target_constant.status) == "ENABLED":
                best[term] = s.geo_target_constant
        for name in names:
            geo = best.get(name.lower())
            if geo is None:
                raise ToolError(
                    f'Error: location "{name}" not found in Brazil. Use the geo target ID '
                    "(search tool, resource geo_target_constant)."
                )
            out.append((geo.resource_name, f"{geo.canonical_name} ({geo.id}, {du.enum_name(geo.target_type)})"))
    return out


def _metrics(m: Any, currency: str) -> dict[str, Any]:
    return {
        "buscas_mensais": int(m.avg_monthly_searches or 0),
        "concorrencia": du.enum_name(m.competition),
        "lance_topo_min": du.micros_to_amount(int(m.low_top_of_page_bid_micros or 0)),
        "lance_topo_max": du.micros_to_amount(int(m.high_top_of_page_bid_micros or 0)),
        "moeda": currency,
    }


def _currency(ga_client: Any, cid: str) -> str:
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    rows = du.run_query(ga_service, cid, "SELECT customer.currency_code FROM customer")
    return rows[0].customer.currency_code if rows else ""


def _network(ga_client: Any, include_search_partners: bool) -> Any:
    enum = ga_client.enums.KeywordPlanNetworkEnum
    return enum.GOOGLE_SEARCH_AND_PARTNERS if include_search_partners else enum.GOOGLE_SEARCH


@keyword_planner_mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def generate_keyword_ideas(
    customer_id: str | int,
    keywords: list[str] | None = None,
    page_url: str | None = None,
    locations: list[str] | None = None,
    language_id: str = PORTUGUESE,
    include_search_partners: bool = False,
    limit: int = 50,
    login_customer_id: str | int | None = None,
) -> dict[str, Any]:
    """Keyword Planner: keyword ideas with monthly searches, competition and top-of-page bids. Read-only.

    Seeds: `keywords` (up to 20), `page_url` (e.g. the doctor's landing page) or both.
    Results are sorted by average monthly searches. Needs the Basic API access level
    (at Explorer level Google refuses and the error says so).

    Args:
        customer_id: Google Ads customer ID used for the request (digits).
        keywords: Seed keywords (e.g. ["cirurgia plástica", "rinoplastia"]).
        page_url: Seed page URL.
        locations: City/state names in Brazil (e.g. ["Uberlândia"]) or geo target IDs.
            Default: Brazil.
        language_id: Language constant ID (default 1014 = Portuguese).
        include_search_partners: Include Google search partners (default False).
        limit: How many ideas to return (default 50, at most 500).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
    """
    cid = du.require_id(customer_id, "customer_id")
    seeds = [" ".join(str(k).split()) for k in keywords or [] if str(k).strip()]
    url = (page_url or "").strip()
    if not seeds and not url:
        raise ToolError("Error: give 'keywords' and/or 'page_url'.")
    if len(seeds) > MAX_SEEDS:
        raise ToolError(f"Error: at most {MAX_SEEDS} seed keywords.")
    if url and not url.startswith(("http://", "https://")):
        raise ToolError("Error: 'page_url' must start with http:// or https://.")
    lang = du.require_id(language_id, "language_id")
    limit = min(max(int(limit or 50), 1), 500)

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    geos = resolve_locations(ga_client, cid, locations)
    currency = _currency(ga_client, cid)
    service = utils.get_googleads_service_from_client(ga_client, "KeywordPlanIdeaService")
    request = ga_client.get_type("GenerateKeywordIdeasRequest")
    request.customer_id = cid
    request.language = f"languageConstants/{lang}"
    request.geo_target_constants.extend(g for g, _ in geos)
    request.include_adult_keywords = False
    request.keyword_plan_network = _network(ga_client, include_search_partners)
    if seeds and url:
        request.keyword_and_url_seed.url = url
        request.keyword_and_url_seed.keywords.extend(seeds)
    elif seeds:
        request.keyword_seed.keywords.extend(seeds)
    else:
        request.url_seed.url = url
    try:
        ideas = []
        for idea in service.generate_keyword_ideas(request=request):
            ideas.append({"palavra": idea.text, **_metrics(idea.keyword_idea_metrics, currency)})
            if len(ideas) >= 2000:
                break
    except GoogleAdsException as ex:
        raise _api_error(ex) from ex
    ideas.sort(key=lambda i: i["buscas_mensais"], reverse=True)
    return {
        "locais": [label for _, label in geos],
        "idioma": f"languageConstants/{lang}",
        "rede": "Google + parceiros" if include_search_partners else "Google",
        "total_encontradas": len(ideas),
        "ideias": ideas[:limit],
    }


@keyword_planner_mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_keyword_metrics(
    customer_id: str | int,
    keywords: list[str],
    locations: list[str] | None = None,
    language_id: str = PORTUGUESE,
    include_search_partners: bool = False,
    login_customer_id: str | int | None = None,
) -> dict[str, Any]:
    """Keyword Planner: monthly searches, competition and top-of-page bids of given keywords. Read-only.

    Needs the Basic API access level (at Explorer level Google refuses and the error says so).

    Args:
        customer_id: Google Ads customer ID used for the request (digits).
        keywords: Keywords to measure (up to 200).
        locations: City/state names in Brazil or geo target IDs. Default: Brazil.
        language_id: Language constant ID (default 1014 = Portuguese).
        include_search_partners: Include Google search partners (default False).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
    """
    cid = du.require_id(customer_id, "customer_id")
    texts: list[str] = []
    for k in keywords or []:
        t = " ".join(str(k).split())
        if t and t.lower() not in {x.lower() for x in texts}:
            texts.append(t)
    if not texts:
        raise ToolError("Error: 'keywords' must contain at least one keyword.")
    if len(texts) > MAX_KEYWORDS:
        raise ToolError(f"Error: at most {MAX_KEYWORDS} keywords per call.")
    lang = du.require_id(language_id, "language_id")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    geos = resolve_locations(ga_client, cid, locations)
    currency = _currency(ga_client, cid)
    service = utils.get_googleads_service_from_client(ga_client, "KeywordPlanIdeaService")
    request = ga_client.get_type("GenerateKeywordHistoricalMetricsRequest")
    request.customer_id = cid
    request.keywords.extend(texts)
    request.language = f"languageConstants/{lang}"
    request.geo_target_constants.extend(g for g, _ in geos)
    request.include_adult_keywords = False
    request.keyword_plan_network = _network(ga_client, include_search_partners)
    try:
        response = service.generate_keyword_historical_metrics(request=request)
    except GoogleAdsException as ex:
        raise _api_error(ex) from ex
    rows = [
        {
            "palavra": r.text,
            "variantes": list(r.close_variants),
            **_metrics(r.keyword_metrics, currency),
        }
        for r in response.results
    ]
    return {
        "locais": [label for _, label in geos],
        "idioma": f"languageConstants/{lang}",
        "palavras": rows,
    }
