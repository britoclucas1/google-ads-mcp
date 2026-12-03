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

"""Campaign daily budget tool added in the Dokter fork.

It only PROPOSES by default: returns the current and the new daily amount. It
applies only with ``validate_only=False``, the checksum of the proposal AND the
explicit ``confirm_apply=True``. Shared budgets are refused (changing one would
change every campaign that uses it).
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import change_log
from ads_mcp import dokter_utils as du
from ads_mcp import propose_and_confirm as pac
import ads_mcp.utils as utils

budgets_mcp = FastMCP("budgets")


def _to_micros(amount: float | str) -> int:
    try:
        value = Decimal(str(amount)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, ValueError) as exc:
        raise ToolError(
            f"Error: '{amount}' is not a valid amount (use e.g. 50 or 49.90)."
        ) from exc
    if value <= 0:
        raise ToolError("Error: 'new_daily_amount' must be greater than zero.")
    return int(value * 1_000_000)


@budgets_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def propose_campaign_daily_budget(
    customer_id: str | int,
    campaign_id: str | int,
    new_daily_amount: float,
    confirm_apply: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Proposes a new daily budget for a campaign; applies it only with explicit confirmation.

    Default behaviour only PROPOSES: it reads the campaign's current daily budget and
    returns the current and the new amount (with the difference), validated by the
    Google Ads API without changing anything, plus a `checksum`.

    To APPLY, after the user explicitly approves the exact amount, call again with the
    same parameters, `validate_only=False`, the returned `checksum` AND
    `confirm_apply=True`. Without all three nothing changes. If the budget changed in
    between, the checksum stops matching and nothing is applied. Shared budgets are refused.
    Every applied change is written to the change log.

    Args:
        customer_id: Google Ads customer ID of the account (digits).
        campaign_id: ID of the campaign.
        new_daily_amount: New daily budget in the account currency (e.g. 50 or 49.90).
        confirm_apply: Must be True to apply (only after the user approved the proposal).
        login_customer_id: Optional manager customer ID for the login-customer-id header.
        validate_only: True (default) only proposes. False applies and needs `checksum` and `confirm_apply=True`.
        checksum: Checksum returned by the previous proposal.
    """
    cid = du.require_id(customer_id, "customer_id")
    camp = du.require_id(campaign_id, "campaign_id")
    new_micros = _to_micros(new_daily_amount)

    if not validate_only and not confirm_apply:
        raise ToolError(
            "Error: nothing applied. Applying a budget needs confirm_apply=True "
            "together with validate_only=False and the checksum, and only after "
            "the user approved the proposed amount."
        )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    rows = du.run_query(
        ga_service,
        cid,
        "SELECT campaign.id, campaign.name, campaign.status, "
        "campaign_budget.resource_name, campaign_budget.amount_micros, "
        "campaign_budget.explicitly_shared, campaign_budget.reference_count, "
        "campaign_budget.period, customer.currency_code "
        f"FROM campaign WHERE campaign.id = {camp}",
    )
    if not rows:
        raise ToolError(f"Error: campaign {camp} not found in account {cid}.")
    row = rows[0]
    budget = row.campaign_budget
    currency = row.customer.currency_code or ""
    label = f'Campanha "{row.campaign.name}" ({camp})'

    if not budget.resource_name:
        raise ToolError(f"Error: {label} has no campaign budget.")
    if du.enum_name(budget.period) not in ("DAILY", "UNSPECIFIED", "0"):
        raise ToolError(
            f"Error: the budget of {label} is not a daily budget "
            f"({du.enum_name(budget.period)})."
        )
    if budget.explicitly_shared or (budget.reference_count or 0) > 1:
        raise ToolError(
            f"Error: the budget of {label} is shared by "
            f"{budget.reference_count} campaigns; changing it would change all "
            "of them. Change it in Google Ads instead."
        )
    current_micros = int(budget.amount_micros)
    if current_micros == new_micros:
        raise ToolError(
            f"Nothing to change: the daily budget of {label} is already "
            f"{currency} {du.micros_to_amount(new_micros)}."
        )

    before = du.micros_to_amount(current_micros)
    after = du.micros_to_amount(new_micros)
    pct = (
        f"{(new_micros - current_micros) / current_micros * 100:+.1f}%"
        if current_micros
        else "n/a"
    )

    service = utils.get_googleads_service_from_client(
        ga_client, "CampaignBudgetService"
    )
    op = ga_client.get_type("CampaignBudgetOperation")
    op.update.resource_name = budget.resource_name
    op.update.amount_micros = new_micros
    op.update_mask.paths.append("amount_micros")
    request = ga_client.get_type("MutateCampaignBudgetsRequest")
    request.customer_id = cid
    request.operations.append(op)

    operation_payload = {
        "tool": "propose_campaign_daily_budget",
        "campaign_id": camp,
        "budget": budget.resource_name,
        # Bound to the amount read now: a change in between invalidates the checksum.
        "current_amount_micros": current_micros,
        "new_amount_micros": new_micros,
    }
    change_items = [
        pac.ChangeItem(
            operation="UPDATE",
            entity_readable="Orçamento diário",
            primary_key_readable=label,
            field_readable=f"Valor diário ({currency})",
            value_readable=after,
            original_value_readable=before,
        )
    ]

    def _validate() -> None:
        request.validate_only = True
        service.mutate_campaign_budgets(request=request)

    def _commit() -> str:
        request.validate_only = False
        response = service.mutate_campaign_budgets(request=request)
        change_log.record_change(
            tool="propose_campaign_daily_budget",
            customer_id=cid,
            item=f"Orçamento diário — {label}",
            before={"valor_diario": before, "moeda": currency},
            after={"valor_diario": after, "moeda": currency},
            result=response.results[0].resource_name,
        )
        return (
            f"Orçamento diário de {label} alterado: {currency} {before} → "
            f"{currency} {after} ({pct})."
        )

    result = pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to change the campaign budget",
    )
    if not validate_only:
        return result
    return du.with_summary(
        result,
        f"PROPOSTA (nada foi alterado): orçamento diário de {label} de "
        f"{currency} {before} para {currency} {after} ({pct}). Para aplicar, o "
        "usuário precisa aprovar este valor; aí chamar de novo com "
        "validate_only=False, o checksum e confirm_apply=True.",
        current_daily_amount=before,
        new_daily_amount=after,
        currency=currency,
        change_percent=pct,
    )
