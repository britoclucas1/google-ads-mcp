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

"""Ad tool added in the Dokter fork: create a responsive search ad.

The API does not edit the text of an existing ad: the way to change it is to
create a new one and pause the old one with ``campaigns_set_status`` (level AD).
"""

from enum import Enum

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import change_log
from ads_mcp import dokter_utils as du
from ads_mcp import propose_and_confirm as pac
import ads_mcp.utils as utils

ad_tools_mcp = FastMCP("ads")

HEADLINE_MAX, DESCRIPTION_MAX, PATH_MAX = 30, 90, 15
MAX_ENABLED_RSA_PER_GROUP = 3


class AdStatus(str, Enum):
    ENABLED = "ENABLED"
    PAUSED = "PAUSED"


def _clean(texts: list[str] | None, what: str, low: int, high: int, max_len: int) -> list[str]:
    out: list[str] = []
    for raw in texts or []:
        t = " ".join(str(raw).split())
        if not t:
            continue
        if len(t) > max_len:
            raise ToolError(f'Error: {what} "{t}" has {len(t)} characters (max {max_len}).')
        if t.lower() in {x.lower() for x in out}:
            raise ToolError(f'Error: repeated {what}: "{t}".')
        out.append(t)
    if not low <= len(out) <= high:
        raise ToolError(f"Error: give {low} to {high} {what}s (got {len(out)}).")
    return out


@ad_tools_mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def create_responsive_search_ad(
    customer_id: str | int,
    ad_group_id: str | int,
    headlines: list[str],
    descriptions: list[str],
    final_url: str,
    path1: str | None = None,
    path2: str | None = None,
    status: AdStatus = AdStatus.ENABLED,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a responsive search ad in an ad group.

    3 to 15 headlines (up to 30 characters each) and 2 to 4 descriptions (up to 90),
    final URL and optional display paths (up to 15). An identical ad already in the ad
    group (same headlines, descriptions and URL) is refused as "already exists". To
    change an existing ad, create the new one and pause the old one with
    `campaigns_set_status` (level AD). Google reviews the ad after it is created; the
    simulation already shows policy problems the API detects. The created ad goes to
    the change log.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default). The Google Ads API validates the
       ad without creating it and the tool returns a `summary`, `change_items` and a
       `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        ad_group_id: ID of the ad group.
        headlines: 3 to 15 headlines.
        descriptions: 2 to 4 descriptions.
        final_url: Landing page URL (http:// or https://).
        path1: Optional first display path.
        path2: Optional second display path (needs path1).
        status: 'ENABLED' (default) or 'PAUSED' (created paused).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only simulates and proposes. False commits and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    agid = du.require_id(ad_group_id, "ad_group_id")
    heads = _clean(headlines, "headline", 3, 15, HEADLINE_MAX)
    descs = _clean(descriptions, "description", 2, 4, DESCRIPTION_MAX)
    url = (final_url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ToolError("Error: 'final_url' must start with http:// or https://.")
    p1 = (path1 or "").strip()
    p2 = (path2 or "").strip()
    if p2 and not p1:
        raise ToolError("Error: 'path2' needs 'path1'.")
    for p in (p1, p2):
        if len(p) > PATH_MAX:
            raise ToolError(f'Error: path "{p}" has {len(p)} characters (max {PATH_MAX}).')
    status_v = (status.value if isinstance(status, Enum) else str(status)).strip().upper()
    if status_v not in AdStatus.__members__:
        raise ToolError("Error: 'status' must be 'ENABLED' or 'PAUSED'.")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    rows = du.run_query(
        ga_service, cid,
        "SELECT ad_group.id, ad_group.name, ad_group.status, campaign.name, campaign.status "
        f"FROM ad_group WHERE ad_group.id = {agid}",
    )
    if not rows:
        raise ToolError(f"Error: ad group {agid} not found in account {cid}.")
    g = rows[0]
    target = f'Grupo "{g.ad_group.name}" ({agid}) da campanha "{g.campaign.name}"'
    if du.enum_name(g.ad_group.status) == "REMOVED" or du.enum_name(g.campaign.status) == "REMOVED":
        raise ToolError(f"Error: {target} — removed.")

    existing = du.run_query(
        ga_service, cid,
        "SELECT ad_group_ad.ad.id, ad_group_ad.status, ad_group_ad.ad.final_urls, "
        "ad_group_ad.ad.responsive_search_ad.headlines, "
        "ad_group_ad.ad.responsive_search_ad.descriptions FROM ad_group_ad "
        f"WHERE ad_group.id = {agid} AND ad_group_ad.status != REMOVED "
        "AND ad_group_ad.ad.type = RESPONSIVE_SEARCH_AD",
    )
    want = (
        sorted(h.lower() for h in heads),
        sorted(d.lower() for d in descs),
        url.rstrip("/").lower(),
    )
    enabled = 0
    for r in existing:
        ad = r.ad_group_ad.ad
        have = (
            sorted(a.text.lower() for a in ad.responsive_search_ad.headlines),
            sorted(a.text.lower() for a in ad.responsive_search_ad.descriptions),
            (list(ad.final_urls)[0] if list(ad.final_urls) else "").rstrip("/").lower(),
        )
        if have == want:
            raise ToolError(
                f"Nothing to create: the same ad already exists in {target} "
                f"(ad {agid}~{ad.id}, {du.enum_name(r.ad_group_ad.status)})."
            )
        if du.enum_name(r.ad_group_ad.status) == "ENABLED":
            enabled += 1

    service = utils.get_googleads_service_from_client(ga_client, "AdGroupAdService")
    op = ga_client.get_type("AdGroupAdOperation")
    aga = op.create
    aga.ad_group = f"customers/{cid}/adGroups/{agid}"
    aga.status = getattr(ga_client.enums.AdGroupAdStatusEnum, status_v)
    aga.ad.final_urls.append(url)
    for h in heads:
        asset = ga_client.get_type("AdTextAsset")
        asset.text = h
        aga.ad.responsive_search_ad.headlines.append(asset)
    for d in descs:
        asset = ga_client.get_type("AdTextAsset")
        asset.text = d
        aga.ad.responsive_search_ad.descriptions.append(asset)
    if p1:
        aga.ad.responsive_search_ad.path1 = p1
    if p2:
        aga.ad.responsive_search_ad.path2 = p2
    request = ga_client.get_type("MutateAdGroupAdsRequest")
    request.customer_id = cid
    request.operations.append(op)

    operation_payload = {
        "tool": "create_responsive_search_ad",
        "ad_group_id": agid,
        "headlines": heads,
        "descriptions": descs,
        "final_url": url,
        "paths": [p1, p2],
        "status": status_v,
        "existing_ads": sorted(str(r.ad_group_ad.ad.id) for r in existing),
    }
    path_txt = "/".join(p for p in (p1, p2) if p) or "(sem caminho)"
    change_items = [
        pac.ChangeItem("CREATE", "Anúncio responsivo de pesquisa", target, field, value, "(não existe)")
        for field, value in (
            (f"Títulos ({len(heads)})", " | ".join(heads)),
            (f"Descrições ({len(descs)})", " | ".join(descs)),
            ("URL final", url),
            ("Caminho", path_txt),
            ("Status", status_v),
        )
    ]

    def _validate() -> None:
        request.validate_only = True
        service.mutate_ad_group_ads(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = service.mutate_ad_group_ads(request=request)
        name = response.results[0].resource_name
        change_log.record_change(
            tool="create_responsive_search_ad",
            customer_id=cid,
            item=f"Anúncio responsivo novo — {target}",
            before="(não existia)",
            after={
                "titulos": heads,
                "descricoes": descs,
                "url": url,
                "caminho": path_txt,
                "status": status_v,
            },
            result=name,
        )
        return f"Anúncio criado em {target} ({name.rsplit('/', 1)[-1]}), status {status_v}."

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to create the responsive search ad",
    )
    if not validate_only:
        return result
    summary = (
        f"Vai criar um anúncio responsivo ({status_v}) em {target}: {len(heads)} títulos, "
        f"{len(descs)} descrições, URL {url}."
    )
    warnings = []
    if status_v == "ENABLED" and enabled >= MAX_ENABLED_RSA_PER_GROUP:
        warnings.append(
            f"O grupo já tem {enabled} anúncios responsivos ativos (o Google aceita até "
            f"{MAX_ENABLED_RSA_PER_GROUP}); pause um antes ou crie este pausado."
        )
    if len(heads) < 8:
        warnings.append("Menos de 8 títulos costuma deixar a força do anúncio baixa.")
    if warnings:
        summary += " Atenção: " + " ".join(warnings)
    return du.with_summary(result, summary, warnings=warnings)
