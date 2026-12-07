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

"""Targeting tools added in the Dokter fork: ad schedule, locations and devices.

They only ADD criteria or change bid adjustments; nothing is removed. To stop
showing ads in a period or on a device, use a -100% adjustment; to stop showing
in a place, add it as an exclusion.
"""

from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from ads_mcp import change_log
from ads_mcp import dokter_utils as du
from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools.keyword_planner import resolve_locations
import ads_mcp.utils as utils

targeting_mcp = FastMCP("targeting")

MAX_ITEMS_PER_CALL = 200
_DAYS = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]
_DAY_PT = dict(zip(_DAYS, ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]))
_DAY_GROUPS = {"WEEKDAYS": _DAYS[:5], "WEEKEND": _DAYS[5:], "EVERYDAY": _DAYS}
_MINUTES = {0: "ZERO", 15: "FIFTEEN", 30: "THIRTY", 45: "FORTY_FIVE"}
_MANUAL = {"MANUAL_CPC", "ENHANCED_CPC"}


class SchedulePeriod(BaseModel):
    day: str = Field(description="MONDAY..SUNDAY, or WEEKDAYS (Mon-Fri), WEEKEND or EVERYDAY")
    start: str = Field(description="Start time HH:MM (minutes 00, 15, 30 or 45)")
    end: str = Field(description="End time HH:MM, after start (24:00 allowed)")


class RadiusTarget(BaseModel):
    address: str = Field(description="Street and number, e.g. 'Av. Rondon Pacheco, 1000'")
    city: str = Field(description="City, e.g. 'Uberlândia'")
    state: str | None = Field(default=None, description="State code, e.g. 'MG'")
    postal_code: str | None = Field(default=None, description="CEP")
    km: float = Field(description="Radius in kilometers")


def _campaign(ga_service: Any, cid: str, camp: str, extra: str = "") -> Any:
    rows = du.run_query(
        ga_service, cid,
        "SELECT campaign.id, campaign.name, campaign.status, campaign.bidding_strategy_type, "
        f"campaign.contains_eu_political_advertising{extra} FROM campaign WHERE campaign.id = {camp}",
    )
    if not rows:
        raise ToolError(f"Error: campaign {camp} not found in account {cid}.")
    if du.enum_name(rows[0].campaign.status) == "REMOVED":
        raise ToolError(f'Error: campaign "{rows[0].campaign.name}" ({camp}) was removed.')
    return rows[0]


EU_DECLARATION_PT = (
    "Declaração exigida pelo Google para mexer em local: a campanha NÃO contém anúncio "
    "político da União Europeia"
)


def eu_undeclared(campaign: Any) -> bool:
    """Whether the campaign never declared EU political ads (Google refuses location changes)."""
    value = getattr(campaign, "contains_eu_political_advertising", None)
    return value is not None and du.enum_name(value) in ("UNSPECIFIED", "UNKNOWN")


def explain_eu(exc: ToolError) -> ToolError:
    """Portuguese explanation for Google's 'confirm EU political ads' refusal."""
    if "European Union political" in str(exc):
        return ToolError(
            "O Google recusou: a campanha ainda não declarou se tem anúncio político da União "
            "Europeia, e sem isso não deixa mexer em local. Nada foi alterado. "
            f"Detalhe da API: {exc}"
        )
    return exc


def _pct_to_modifier(pct: float | None, field: str) -> float | None:
    if pct is None:
        return None
    pct = float(pct)
    if pct != -100 and not -90 <= pct <= 900:
        raise ToolError(
            f"Error: '{field}' must be -100 (do not show) or between -90 and +900 (%)."
        )
    return round(1 + pct / 100, 4)


def _modifier_label(mod: float | None) -> str:
    if mod is None:
        return "sem ajuste"
    pct = round((mod - 1) * 100)
    return "-100% (não exibir)" if mod == 0 else f"{pct:+d}%"


def _current_modifier(crit: Any) -> float | None:
    try:
        present = "bid_modifier" in crit
    except TypeError:
        value = getattr(crit, "bid_modifier", None)
        return None if value is None else round(float(value), 4)
    # Stored as float32 (1.2 comes back as 1.2000000477): round to compare.
    return round(float(crit.bid_modifier), 4) if present else None


def _smart_warning(row: Any, mods: list[float | None]) -> list[str]:
    strategy = du.enum_name(row.campaign.bidding_strategy_type)
    if strategy in _MANUAL or all(m in (None, 0) for m in mods):
        return []
    from ads_mcp.tools.bids import _STRATEGY_PT

    return [
        f"A campanha usa {_STRATEGY_PT.get(strategy, strategy)}: o Google ignora ajustes de lance nessa estratégia, "
        "exceto -100% (não exibir)."
    ]


def _time(text: str, field: str, allow_24: bool) -> tuple[int, int]:
    parts = str(text).strip().split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ToolError(f"Error: {field} '{text}' must be HH:MM.")
    h, m = int(parts[0]), int(parts[1])
    if m not in _MINUTES or not (0 <= h <= 23 or (allow_24 and h == 24 and m == 0)):
        raise ToolError(f"Error: {field} '{text}' is invalid (minutes 00, 15, 30 or 45).")
    return h, m


def _slot_label(day: str, sh: int, sm: int, eh: int, em: int) -> str:
    return f"{_DAY_PT[day]} {sh:02d}:{sm:02d}–{eh:02d}:{em:02d}"


@targeting_mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def add_ad_schedule(
    customer_id: str | int,
    campaign_id: str | int,
    periods: list[SchedulePeriod],
    bid_adjustment_percent: float | None = None,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Adds ad schedule periods to a campaign, or changes the bid adjustment of existing ones.

    IMPORTANT: a campaign without any schedule shows ads at all times; once it has
    periods, it shows ads ONLY in them (the summary warns when this is the first one).
    Identical periods already in the campaign are skipped (or get the new adjustment);
    a period that overlaps a different existing one on the same day is refused.
    Nothing is removed: to stop showing ads in a period, set -100. With automated
    bidding, Google ignores adjustments other than -100 (the summary warns).

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default): the API validates without changing
       anything; the tool returns a `summary`, `change_items` and a `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        campaign_id: ID of the campaign.
        periods: List of {day, start, end}, e.g. {"day": "WEEKDAYS", "start": "08:00", "end": "18:00"}.
        bid_adjustment_percent: Optional adjustment for these periods: -100 (do not show)
            or -90..+900. Without it, new periods have no adjustment.
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only simulates and proposes. False commits and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    camp = du.require_id(campaign_id, "campaign_id")
    modifier = _pct_to_modifier(bid_adjustment_percent, "bid_adjustment_percent")
    wanted: list[tuple[str, int, int, int, int]] = []
    for raw in periods or []:
        p = raw if isinstance(raw, SchedulePeriod) else SchedulePeriod(**dict(raw))
        day = p.day.strip().upper()
        days = _DAY_GROUPS.get(day, [day] if day in _DAYS else None)
        if not days:
            raise ToolError(
                f"Error: day '{p.day}' must be MONDAY..SUNDAY, WEEKDAYS, WEEKEND or EVERYDAY."
            )
        sh, sm = _time(p.start, "start", allow_24=False)
        eh, em = _time(p.end, "end", allow_24=True)
        if (eh, em) <= (sh, sm):
            raise ToolError(f"Error: end {p.end} must be after start {p.start}.")
        for d in days:
            slot = (d, sh, sm, eh, em)
            if slot not in wanted:
                wanted.append(slot)
    if not wanted:
        raise ToolError("Error: 'periods' must contain at least one period.")
    if len(wanted) > MAX_ITEMS_PER_CALL:
        raise ToolError(f"Error: at most {MAX_ITEMS_PER_CALL} periods per call.")
    for i, a in enumerate(wanted):
        for b in wanted[i + 1:]:
            if a[0] == b[0] and (a[1], a[2]) < (b[3], b[4]) and (b[1], b[2]) < (a[3], a[4]):
                raise ToolError(
                    f"Error: periods overlap: {_slot_label(*a)} and {_slot_label(*b)}."
                )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    row = _campaign(ga_service, cid, camp)
    label = f'Campanha "{row.campaign.name}" ({camp})'
    existing: dict[tuple[str, int, int, int, int], tuple[str, float | None]] = {}
    for r in du.run_query(
        ga_service, cid,
        "SELECT campaign_criterion.criterion_id, campaign_criterion.ad_schedule.day_of_week, "
        "campaign_criterion.ad_schedule.start_hour, campaign_criterion.ad_schedule.start_minute, "
        "campaign_criterion.ad_schedule.end_hour, campaign_criterion.ad_schedule.end_minute, "
        "campaign_criterion.bid_modifier FROM campaign_criterion "
        f"WHERE campaign.id = {camp} AND campaign_criterion.type = AD_SCHEDULE "
        "AND campaign_criterion.status != REMOVED",
    ):
        c = r.campaign_criterion
        s = c.ad_schedule
        minute = {v: k for k, v in _MINUTES.items()}
        key = (
            du.enum_name(s.day_of_week), int(s.start_hour), minute.get(du.enum_name(s.start_minute), 0),
            int(s.end_hour), minute.get(du.enum_name(s.end_minute), 0),
        )
        existing[key] = (str(c.criterion_id), _current_modifier(c))

    plan: list[tuple[tuple[str, int, int, int, int], str | None, float | None]] = []
    skipped: list[str] = []
    for slot in wanted:
        if slot in existing:
            crit_id, current = existing[slot]
            if modifier is None or current == modifier or (current is None and modifier == 1):
                skipped.append(f"{_slot_label(*slot)} ({_modifier_label(current)})")
            else:
                plan.append((slot, crit_id, current))
            continue
        for other in existing:
            if other[0] == slot[0] and (slot[1], slot[2]) < (other[3], other[4]) and (other[1], other[2]) < (slot[3], slot[4]):
                raise ToolError(
                    f"Error: {_slot_label(*slot)} overlaps the existing period "
                    f"{_slot_label(*other)} in {label}. Adjust that one in Google Ads."
                )
        plan.append((slot, None, None))
    if not plan:
        raise ToolError("Nada a mudar: todos os períodos já existem com esse ajuste.")

    service = utils.get_googleads_service_from_client(ga_client, "CampaignCriterionService")
    request = ga_client.get_type("MutateCampaignCriteriaRequest")
    request.customer_id = cid
    for slot, crit_id, _ in plan:
        op = ga_client.get_type("CampaignCriterionOperation")
        if crit_id is None:
            crit = op.create
            crit.campaign = f"customers/{cid}/campaigns/{camp}"
            crit.ad_schedule.day_of_week = getattr(ga_client.enums.DayOfWeekEnum, slot[0])
            crit.ad_schedule.start_hour = slot[1]
            crit.ad_schedule.start_minute = getattr(ga_client.enums.MinuteOfHourEnum, _MINUTES[slot[2]])
            crit.ad_schedule.end_hour = slot[3]
            crit.ad_schedule.end_minute = getattr(ga_client.enums.MinuteOfHourEnum, _MINUTES[slot[4]])
            if modifier is not None:
                crit.bid_modifier = modifier
        else:
            op.update.resource_name = f"customers/{cid}/campaignCriteria/{camp}~{crit_id}"
            op.update.bid_modifier = modifier
            op.update_mask.paths.append("bid_modifier")
        request.operations.append(op)

    operation_payload = {
        "tool": "add_ad_schedule",
        "campaign_id": camp,
        "modifier": modifier,
        "plan": [[list(s), c, m] for s, c, m in plan],
        "existing": sorted(list(k) for k in existing),
    }
    change_items = [
        pac.ChangeItem(
            "CREATE" if crit_id is None else "UPDATE",
            "Programação de anúncios",
            label,
            _slot_label(*slot),
            f"no horário, ajuste {_modifier_label(modifier)}",
            "(não existe)" if crit_id is None else f"ajuste {_modifier_label(current)}",
        )
        for slot, crit_id, current in plan
    ]

    def _validate() -> None:
        request.validate_only = True
        service.mutate_campaign_criteria(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = service.mutate_campaign_criteria(request=request)
        for (slot, crit_id, current), res in zip(plan, response.results):
            change_log.record_change(
                tool="add_ad_schedule",
                customer_id=cid,
                item=f"{label} — horário {_slot_label(*slot)}",
                before="(não existia)" if crit_id is None else {"ajuste": _modifier_label(current)},
                after={"horario": _slot_label(*slot), "ajuste": _modifier_label(modifier)},
                result=res.resource_name,
            )
        return f"Programação de {label}: {len(plan)} período(s) gravado(s): " + "; ".join(
            _slot_label(*s) for s, _, _ in plan
        )

    result = pac.propose_and_confirm(
        customer_id=cid, validate_only=validate_only, checksum=checksum,
        operation_payload=operation_payload, change_items=change_items,
        validate_fn=_validate, commit_fn=_commit,
        error_prefix="Failed to change the ad schedule",
    )
    if not validate_only:
        return result
    warnings = _smart_warning(row, [modifier])
    if not existing:
        warnings.insert(0, (
            "Hoje a campanha não tem programação (roda o tempo todo). Depois disso ela só "
            "vai rodar nos períodos listados."
        ))
    summary = f"Vai gravar {len(plan)} período(s) na programação de {label}: " + "; ".join(
        _slot_label(*s) for s, _, _ in plan
    ) + "."
    if warnings:
        summary += " Atenção: " + " ".join(warnings)
    return du.with_summary(result, summary, already_exist=skipped, warnings=warnings)


@targeting_mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def add_locations(
    customer_id: str | int,
    campaign_id: str | int,
    locations: list[str] | None = None,
    exclude: list[str] | None = None,
    radius: list[RadiusTarget] | None = None,
    presence_only: bool | None = None,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Adds locations, exclusions or radius targets to a campaign; optionally sets "presence only".

    - `locations`: places to show ads (city/state names in Brazil or geo target IDs).
    - `exclude`: places NOT to show ads.
    - `radius`: radius around an address (e.g. the clinic), in km.
    - `presence_only`: True = only people physically in the places (recommended for
      clinics); False = presence or interest; omitted = unchanged.
    Places already targeted the same way are skipped; a place targeted one way and
    requested the other way is refused. Nothing is removed (to stop showing somewhere,
    exclude it). Everything goes in one atomic request; each change goes to the log.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default): the API validates without changing
       anything; the tool returns a `summary`, `change_items` and a `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        campaign_id: ID of the campaign.
        locations: Places to target, e.g. ["Uberlândia"] or ["1001773"].
        exclude: Places to exclude.
        radius: List of {address, city, state, postal_code, km}.
        presence_only: True / False / omitted (no change).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only simulates and proposes. False commits and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    camp = du.require_id(campaign_id, "campaign_id")
    radii = [r if isinstance(r, RadiusTarget) else RadiusTarget(**dict(r)) for r in radius or []]
    for r in radii:
        if not (0 < r.km <= 800):
            raise ToolError("Error: radius 'km' must be between 0 and 800.")
        if not r.address.strip() or not r.city.strip():
            raise ToolError("Error: radius needs 'address' and 'city'.")
    if not (locations or exclude or radii) and presence_only is None:
        raise ToolError("Error: give locations, exclude, radius and/or presence_only.")
    if len(locations or []) + len(exclude or []) + len(radii) > MAX_ITEMS_PER_CALL:
        raise ToolError(f"Error: at most {MAX_ITEMS_PER_CALL} places per call.")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    row = _campaign(ga_service, cid, camp, ", campaign.geo_target_type_setting.positive_geo_target_type")
    label = f'Campanha "{row.campaign.name}" ({camp})'
    targets = resolve_locations(ga_client, cid, locations) if locations else []
    excludes = resolve_locations(ga_client, cid, exclude) if exclude else []

    current_geo: dict[str, bool] = {}
    current_radius: set[tuple[str, str, float]] = set()
    for r in du.run_query(
        ga_service, cid,
        "SELECT campaign_criterion.type, campaign_criterion.negative, "
        "campaign_criterion.location.geo_target_constant, campaign_criterion.proximity.radius, "
        "campaign_criterion.proximity.address.street_address, "
        "campaign_criterion.proximity.address.city_name FROM campaign_criterion "
        f"WHERE campaign.id = {camp} AND campaign_criterion.type IN (LOCATION, PROXIMITY) "
        "AND campaign_criterion.status != REMOVED",
    ):
        c = r.campaign_criterion
        if du.enum_name(c.type_) == "LOCATION":
            current_geo[c.location.geo_target_constant] = bool(c.negative)
        else:
            a = c.proximity.address
            current_radius.add((a.street_address.lower(), a.city_name.lower(), round(float(c.proximity.radius), 1)))
    has_positive = any(not neg for neg in current_geo.values()) or bool(current_radius)

    plan: list[tuple[str, Any, str]] = []  # (kind, data, label)
    skipped: list[str] = []
    for negative, items in ((False, targets), (True, excludes)):
        for geo, geo_label in items:
            if geo in current_geo:
                if current_geo[geo] == negative:
                    skipped.append(geo_label)
                    continue
                raise ToolError(
                    f"Error: {geo_label} is already {'excluded' if current_geo[geo] else 'targeted'} "
                    f"in {label}; change it in Google Ads."
                )
            plan.append(("exclude" if negative else "target", geo, geo_label))
    for r in radii:
        key = (r.address.strip().lower(), r.city.strip().lower(), round(float(r.km), 1))
        r_label = f"raio de {r.km:g} km em {r.address.strip()}, {r.city.strip()}"
        if key in current_radius:
            skipped.append(r_label)
        else:
            plan.append(("radius", r, r_label))

    current_presence = du.enum_name(row.campaign.geo_target_type_setting.positive_geo_target_type)
    new_presence = None
    if presence_only is not None:
        new_presence = "PRESENCE" if presence_only else "PRESENCE_OR_INTEREST"
        if new_presence == current_presence:
            skipped.append(f"opção de local já é {current_presence}")
            new_presence = None
    if not plan and new_presence is None:
        raise ToolError("Nada a mudar: todos os locais e a opção de local já estão como pedido.")

    request = ga_client.get_type("MutateGoogleAdsRequest")
    request.customer_id = cid
    for kind, data, _ in plan:
        op = ga_client.get_type("MutateOperation")
        crit = op.campaign_criterion_operation.create
        crit.campaign = f"customers/{cid}/campaigns/{camp}"
        if kind == "radius":
            crit.proximity.address.street_address = data.address.strip()
            crit.proximity.address.city_name = data.city.strip()
            if data.state:
                crit.proximity.address.province_code = data.state.strip().upper()
            if data.postal_code:
                crit.proximity.address.postal_code = data.postal_code.strip()
            crit.proximity.address.country_code = "BR"
            crit.proximity.radius = float(data.km)
            crit.proximity.radius_units = ga_client.enums.ProximityRadiusUnitsEnum.KILOMETERS
        else:
            crit.location.geo_target_constant = data
            crit.negative = kind == "exclude"
        request.mutate_operations.append(op)
    declare = eu_undeclared(row.campaign) and bool(plan or new_presence)
    if new_presence or declare:
        op = ga_client.get_type("MutateOperation")
        op.campaign_operation.update.resource_name = f"customers/{cid}/campaigns/{camp}"
        if new_presence:
            op.campaign_operation.update.geo_target_type_setting.positive_geo_target_type = getattr(
                ga_client.enums.PositiveGeoTargetTypeEnum, new_presence
            )
            op.campaign_operation.update_mask.paths.append(
                "geo_target_type_setting.positive_geo_target_type"
            )
        if declare:
            op.campaign_operation.update.contains_eu_political_advertising = (
                ga_client.enums.EuPoliticalAdvertisingStatusEnum.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING
            )
            op.campaign_operation.update_mask.paths.append("contains_eu_political_advertising")
        request.mutate_operations.append(op)

    kind_pt = {"target": "Local", "exclude": "Local excluído", "radius": "Raio"}
    operation_payload = {
        "tool": "add_locations",
        "campaign_id": camp,
        "plan": [[k, d if isinstance(d, str) else d.model_dump(), l] for k, d, l in plan],
        "presence": [current_presence, new_presence],
        "had_positive": has_positive,
        "declare_eu": declare,
    }
    change_items = [
        pac.ChangeItem("CREATE", "Segmentação geográfica", label, kind_pt[k], l, "(não existe)")
        for k, _, l in plan
    ]
    if new_presence:
        change_items.append(pac.ChangeItem(
            "UPDATE", "Opção de local", label, "Quem vê o anúncio", new_presence, current_presence
        ))
    if declare:
        change_items.append(pac.ChangeItem(
            "UPDATE", "Campanha", label, "Anúncio político da UE", "não contém", "(não declarado)"
        ))

    def _validate() -> None:
        request.validate_only = True
        ga_service.mutate(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = ga_service.mutate(request=request)
        results = list(response.mutate_operation_responses)
        for (k, _, l), res in zip(plan, results):
            change_log.record_change(
                tool="add_locations", customer_id=cid,
                item=f"{label} — {kind_pt[k].lower()}: {l}",
                before="(não existia)", after={kind_pt[k].lower(): l},
                result=res.campaign_criterion_result.resource_name,
            )
        if new_presence:
            change_log.record_change(
                tool="add_locations", customer_id=cid, item=f"{label} — opção de local",
                before={"opcao": current_presence}, after={"opcao": new_presence},
                result=results[-1].campaign_result.resource_name,
            )
        if declare:
            change_log.record_change(
                tool="add_locations", customer_id=cid, item=f"{label} — declaração UE",
                before={"anuncio_politico_ue": "não declarado"}, after={"anuncio_politico_ue": "não contém"},
                result=results[-1].campaign_result.resource_name,
            )
        return f"Locais de {label} atualizados: " + "; ".join(
            [f"{kind_pt[k]}: {l}" for k, _, l in plan] + ([f"opção {new_presence}"] if new_presence else [])
        )

    try:
        result = pac.propose_and_confirm(
            customer_id=cid, validate_only=validate_only, checksum=checksum,
            operation_payload=operation_payload, change_items=change_items,
            validate_fn=_validate, commit_fn=_commit,
            error_prefix="Failed to change locations",
        )
    except ToolError as exc:
        raise explain_eu(exc) from exc
    if not validate_only:
        return result
    parts = [f"{kind_pt[k]}: {l}" for k, _, l in plan]
    if new_presence:
        parts.append(f"opção de local {current_presence} → {new_presence}")
    if declare:
        parts.append(EU_DECLARATION_PT[0].lower() + EU_DECLARATION_PT[1:])
    summary = f"Vai alterar a segmentação de {label}: " + "; ".join(parts) + "."
    warnings = []
    if not has_positive and any(k != "exclude" for k, _, _ in plan):
        warnings.append(
            "Hoje a campanha não tem local definido (aparece em todos os lugares); depois "
            "ela só aparece nos locais listados."
        )
    if new_presence is None and presence_only is None and current_presence == "PRESENCE_OR_INTEREST":
        warnings.append(
            "A opção de local está em 'presença ou interesse': gente de fora que pesquisa a "
            "cidade também vê. Para clínica costuma ser melhor presence_only=True."
        )
    if warnings:
        summary += " Atenção: " + " ".join(warnings)
    return du.with_summary(result, summary, already_exist=skipped, warnings=warnings)


@targeting_mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def set_device_bid_adjustments(
    customer_id: str | int,
    campaign_id: str | int,
    mobile: float | None = None,
    desktop: float | None = None,
    tablet: float | None = None,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Sets the bid adjustment per device of a campaign (%).

    -100 = do not show on that device; -90..+900 = adjustment. Devices left out are
    unchanged; devices already at that value are skipped. With automated bidding,
    Google ignores adjustments other than -100 (the summary warns). Every change goes
    to the change log with the value before and after.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call with `validate_only=True` (the default): the API validates without changing
       anything; the tool returns a `summary`, `change_items` and a `checksum`.
    2. Show them to the user and wait for explicit approval.
    3. Only after approval, call again with `validate_only=False`, the exact same
       parameters and the returned `checksum`.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        campaign_id: ID of the campaign.
        mobile: Adjustment for mobile phones (%), e.g. 20 or -100.
        desktop: Adjustment for computers (%).
        tablet: Adjustment for tablets (%).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only simulates and proposes. False commits and needs `checksum`.
        checksum: Checksum returned by the previous `validate_only=True` call.
    """
    cid = du.require_id(customer_id, "customer_id")
    camp = du.require_id(campaign_id, "campaign_id")
    wanted = {
        dev: _pct_to_modifier(val, dev.lower())
        for dev, val in (("MOBILE", mobile), ("DESKTOP", desktop), ("TABLET", tablet))
        if val is not None
    }
    if not wanted:
        raise ToolError("Error: give mobile, desktop and/or tablet (%).")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(ga_client, "GoogleAdsService")
    row = _campaign(ga_service, cid, camp)
    label = f'Campanha "{row.campaign.name}" ({camp})'
    current: dict[str, tuple[str, float | None]] = {}
    for r in du.run_query(
        ga_service, cid,
        "SELECT campaign_criterion.criterion_id, campaign_criterion.device.type, "
        "campaign_criterion.bid_modifier FROM campaign_criterion "
        f"WHERE campaign.id = {camp} AND campaign_criterion.type = DEVICE",
    ):
        c = r.campaign_criterion
        current[du.enum_name(c.device.type_)] = (str(c.criterion_id), _current_modifier(c))

    dev_pt = {"MOBILE": "celular", "DESKTOP": "computador", "TABLET": "tablet"}
    plan: list[tuple[str, str | None, float | None, float]] = []
    skipped: list[str] = []
    for dev, mod in wanted.items():
        crit_id, before = current.get(dev, (None, None))
        if before == mod or (before is None and mod == 1):
            skipped.append(f"{dev_pt[dev]} ({_modifier_label(before)})")
        else:
            plan.append((dev, crit_id, before, mod))
    if not plan:
        raise ToolError("Nada a mudar: todos os aparelhos já têm esse ajuste.")

    service = utils.get_googleads_service_from_client(ga_client, "CampaignCriterionService")
    request = ga_client.get_type("MutateCampaignCriteriaRequest")
    request.customer_id = cid
    for dev, crit_id, _, mod in plan:
        op = ga_client.get_type("CampaignCriterionOperation")
        if crit_id is None:
            op.create.campaign = f"customers/{cid}/campaigns/{camp}"
            op.create.device.type_ = getattr(ga_client.enums.DeviceEnum, dev)
            op.create.bid_modifier = mod
        else:
            op.update.resource_name = f"customers/{cid}/campaignCriteria/{camp}~{crit_id}"
            op.update.bid_modifier = mod
            op.update_mask.paths.append("bid_modifier")
        request.operations.append(op)

    operation_payload = {
        "tool": "set_device_bid_adjustments",
        "campaign_id": camp,
        "plan": [[d, c, b, m] for d, c, b, m in plan],
    }
    change_items = [
        pac.ChangeItem("UPDATE" if c else "CREATE", "Ajuste de lance por aparelho", label,
                       dev_pt[d], _modifier_label(m), _modifier_label(b))
        for d, c, b, m in plan
    ]

    def _validate() -> None:
        request.validate_only = True
        service.mutate_campaign_criteria(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = service.mutate_campaign_criteria(request=request)
        for (d, _, b, m), res in zip(plan, response.results):
            change_log.record_change(
                tool="set_device_bid_adjustments", customer_id=cid,
                item=f"{label} — ajuste no {dev_pt[d]}",
                before={"ajuste": _modifier_label(b)}, after={"ajuste": _modifier_label(m)},
                result=res.resource_name,
            )
        return f"Ajustes por aparelho de {label}: " + "; ".join(
            f"{dev_pt[d]} {_modifier_label(b)} → {_modifier_label(m)}" for d, _, b, m in plan
        )

    result = pac.propose_and_confirm(
        customer_id=cid, validate_only=validate_only, checksum=checksum,
        operation_payload=operation_payload, change_items=change_items,
        validate_fn=_validate, commit_fn=_commit,
        error_prefix="Failed to change device bid adjustments",
    )
    if not validate_only:
        return result
    summary = f"Vai mudar os ajustes por aparelho de {label}: " + "; ".join(
        f"{dev_pt[d]} {_modifier_label(b)} → {_modifier_label(m)}" for d, _, b, m in plan
    ) + "."
    warnings = _smart_warning(row, [m for _, _, _, m in plan])
    if warnings:
        summary += " Atenção: " + " ".join(warnings)
    return du.with_summary(result, summary, already_in_value=skipped, warnings=warnings)
