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

"""Tests for the Dokter fork tools: negatives, keyword status, budget and change log."""

from datetime import datetime, timezone
import json
import os
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import MagicMock, patch

from fastmcp.exceptions import ToolError
from google.ads.googleads.client import GoogleAdsClient
from google.auth.credentials import AnonymousCredentials

from ads_mcp import change_log
from ads_mcp import access
from ads_mcp.tools import ads, asset_links, campaign_create, removals, bids, budgets, campaigns, changes, keyword_planner, keywords, recommendations, shared_sets, targeting

CID = "1234567890"


def _enum(name):
    return NS(name=name)


def _batch(rows):
    return [NS(results=rows)]


def _resp(*names):
    return NS(results=[NS(resource_name=n) for n in names])


class _Base(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.real = GoogleAdsClient(
            credentials=AnonymousCredentials(),
            developer_token="fake",
            use_proto_plus=True,
        )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log_path = os.path.join(self.tmp.name, "sub", "alteracoes.jsonl")
        env = patch.dict(
            os.environ, {change_log.CHANGE_LOG_ENV_VAR: self.log_path}
        )
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)

        self.client = MagicMock()
        self.client.get_type.side_effect = self.real.get_type
        self.client.enums = self.real.enums
        self.services = {
            name: MagicMock()
            for name in (
                "GoogleAdsService",
                "CampaignCriterionService",
                "AdGroupCriterionService",
                "CampaignBudgetService",
                "RecommendationService",
                "CampaignSharedSetService",
                "CampaignAssetService",
                "AdGroupAssetService",
                "CustomerAssetService",
                "CampaignService",
                "AdGroupService",
                "AdGroupAdService",
                "KeywordPlanIdeaService",
                "GeoTargetConstantService",
            )
        }
        self.client.get_service.side_effect = lambda name, **kw: self.services[
            name
        ]
        p = patch(
            "ads_mcp.utils.get_googleads_client", return_value=self.client
        )
        p.start()
        self.addCleanup(p.stop)

    def queries(self, *results):
        """Each GAQL query returns the next list of rows."""
        self.services["GoogleAdsService"].search_stream.side_effect = [
            _batch(r) for r in results
        ]

    def log(self):
        if not os.path.exists(self.log_path):
            return []
        with open(self.log_path, encoding="utf-8") as fh:
            return [json.loads(l) for l in fh if l.strip()]


class NegativeKeywordsTest(_Base):

    def _campaign_rows(self, existing=()):
        return (
            [NS(campaign=NS(name="Rinoplastia"))],
            [
                NS(
                    campaign_criterion=NS(
                        keyword=NS(text=t, match_type=_enum(m))
                    )
                )
                for t, m in existing
            ],
        )

    def test_propose_campaign_skips_existing_and_changes_nothing(self):
        self.queries(*self._campaign_rows([("Gratuito", "EXACT")]))
        svc = self.services["CampaignCriterionService"]

        out = json.loads(
            keywords.add_negative_keywords(
                customer_id="123-456-7890",
                level="CAMPAIGN",
                target_id="111",
                keywords=["gratuito", "  curso   online ", "Curso online"],
                match_type="EXACT",
            )
        )

        self.assertEqual(out["status"], "PROPOSED")
        self.assertEqual(out["already_exist"], ["gratuito"])
        self.assertIn('"curso online"', out["summary"])
        self.assertEqual(len(out["change_items"]), 1)
        self.assertEqual(
            out["change_items"][0]["original_value_readable"], "(não existe)"
        )
        request = svc.mutate_campaign_criteria.call_args.kwargs["request"]
        self.assertTrue(request.validate_only)
        self.assertEqual(len(request.operations), 1)
        crit = request.operations[0].create
        self.assertTrue(crit.negative)
        self.assertEqual(crit.keyword.text, "curso online")
        self.assertEqual(crit.keyword.match_type.name, "EXACT")
        self.assertEqual(crit.campaign, f"customers/{CID}/campaigns/111")
        self.assertEqual(self.log(), [])

    def test_commit_needs_checksum_and_logs_each_negative(self):
        self.queries(*self._campaign_rows(), *self._campaign_rows())
        svc = self.services["CampaignCriterionService"]
        args = dict(
            customer_id=CID,
            level="CAMPAIGN",
            target_id="111",
            keywords=["gratuito", "sus"],
            match_type="PHRASE",
        )
        checksum = json.loads(keywords.add_negative_keywords(**args))[
            "checksum"
        ]
        svc.mutate_campaign_criteria.reset_mock()
        svc.mutate_campaign_criteria.return_value = _resp(
            f"customers/{CID}/campaignCriteria/111~1",
            f"customers/{CID}/campaignCriteria/111~2",
        )

        msg = keywords.add_negative_keywords(
            **args, validate_only=False, checksum=checksum
        )

        self.assertIn("Adicionadas 2 negativas PHRASE", msg)
        request = svc.mutate_campaign_criteria.call_args.kwargs["request"]
        self.assertFalse(request.validate_only)
        entries = self.log()
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["conta"], CID)
        self.assertEqual(entries[0]["antes"], "(não existia)")
        self.assertEqual(
            entries[1]["depois"],
            {"negativa": "sus", "correspondencia": "PHRASE"},
        )

    def test_commit_without_checksum_changes_nothing(self):
        self.queries(*self._campaign_rows())
        with self.assertRaises(ToolError):
            keywords.add_negative_keywords(
                customer_id=CID,
                level="CAMPAIGN",
                target_id="111",
                keywords=["gratuito"],
                match_type="BROAD",
                validate_only=False,
            )
        self.services[
            "CampaignCriterionService"
        ].mutate_campaign_criteria.assert_not_called()
        self.assertEqual(self.log(), [])

    def test_all_existing_is_an_error(self):
        self.queries(*self._campaign_rows([("gratuito", "BROAD")]))
        with self.assertRaisesRegex(ToolError, "Nada a acrescentar"):
            keywords.add_negative_keywords(
                customer_id=CID,
                level="CAMPAIGN",
                target_id="111",
                keywords=["Gratuito"],
                match_type="BROAD",
            )

    def test_same_text_other_match_type_is_not_a_duplicate(self):
        self.queries(*self._campaign_rows([("gratuito", "BROAD")]))
        out = json.loads(
            keywords.add_negative_keywords(
                customer_id=CID,
                level="CAMPAIGN",
                target_id="111",
                keywords=["gratuito"],
                match_type="EXACT",
            )
        )
        self.assertEqual(out["already_exist"], [])

    def test_ad_group_level(self):
        self.queries(
            [NS(ad_group=NS(name="Nariz"), campaign=NS(name="Rinoplastia"))],
            [],
        )
        keywords.add_negative_keywords(
            customer_id=CID,
            level="AD_GROUP",
            target_id="222",
            keywords=["preço"],
            match_type="EXACT",
        )
        svc = self.services["AdGroupCriterionService"]
        request = svc.mutate_ad_group_criteria.call_args.kwargs["request"]
        crit = request.operations[0].create
        self.assertEqual(crit.ad_group, f"customers/{CID}/adGroups/222")
        self.assertTrue(crit.negative)
        self.services[
            "CampaignCriterionService"
        ].mutate_campaign_criteria.assert_not_called()

    def test_unknown_campaign(self):
        self.queries([])
        with self.assertRaisesRegex(ToolError, "not found"):
            keywords.add_negative_keywords(
                customer_id=CID,
                level="CAMPAIGN",
                target_id="999",
                keywords=["x"],
                match_type="EXACT",
            )


class KeywordStatusTest(_Base):

    def _row(self, key, status, negative=False, ctype="KEYWORD"):
        return NS(
            ad_group_criterion=NS(
                resource_name=f"customers/{CID}/adGroupCriteria/{key}",
                keyword=NS(text=f"kw {key}", match_type=_enum("PHRASE")),
                status=_enum(status),
                negative=negative,
                type=_enum(ctype),
            ),
            ad_group=NS(name="Grupo"),
            campaign=NS(name="Campanha"),
        )

    def test_propose_pause_shows_before_after_and_skips_paused(self):
        self.queries(
            [self._row("1~10", "ENABLED"), self._row("1~11", "PAUSED")]
        )
        out = json.loads(
            keywords.set_keyword_status(
                customer_id=CID, keywords=["1~10", "1~11"], status="PAUSED"
            )
        )
        self.assertEqual(out["already_in_status"], ["1~11"])
        self.assertEqual(len(out["change_items"]), 1)
        item = out["change_items"][0]
        self.assertEqual(item["original_value_readable"], "ENABLED")
        self.assertEqual(item["value_readable"], "PAUSED")
        request = self.services[
            "AdGroupCriterionService"
        ].mutate_ad_group_criteria.call_args.kwargs["request"]
        self.assertTrue(request.validate_only)
        op = request.operations[0]
        self.assertEqual(op.update.status.name, "PAUSED")
        self.assertEqual(list(op.update_mask.paths), ["status"])
        self.assertEqual(self.log(), [])

    def test_commit_logs_before_and_after(self):
        self.queries(
            [self._row("1~10", "PAUSED")], [self._row("1~10", "PAUSED")]
        )
        svc = self.services["AdGroupCriterionService"]
        checksum = json.loads(
            keywords.set_keyword_status(
                customer_id=CID, keywords=["1~10"], status="ENABLED"
            )
        )["checksum"]
        svc.mutate_ad_group_criteria.return_value = _resp(
            f"customers/{CID}/adGroupCriteria/1~10"
        )
        msg = keywords.set_keyword_status(
            customer_id=CID,
            keywords=["1~10"],
            status="ENABLED",
            validate_only=False,
            checksum=checksum,
        )
        self.assertIn("Reativadas 1", msg)
        entry = self.log()[0]
        self.assertEqual(entry["antes"], {"status": "PAUSED"})
        self.assertEqual(entry["depois"], {"status": "ENABLED"})

    def test_status_changed_since_proposal_applies_nothing(self):
        # Proposed with both ENABLED; before the confirmation someone paused
        # 1~12 in Google Ads, so the confirmation must apply nothing.
        self.queries(
            [self._row("1~10", "ENABLED"), self._row("1~12", "ENABLED")],
            [self._row("1~10", "ENABLED"), self._row("1~12", "PAUSED")],
        )
        svc = self.services["AdGroupCriterionService"]
        checksum = json.loads(
            keywords.set_keyword_status(
                customer_id=CID, keywords=["1~10", "1~12"], status="PAUSED"
            )
        )["checksum"]
        svc.mutate_ad_group_criteria.reset_mock()
        with self.assertRaisesRegex(ToolError, "checksum"):
            keywords.set_keyword_status(
                customer_id=CID,
                keywords=["1~10", "1~12"],
                status="PAUSED",
                validate_only=False,
                checksum=checksum,
            )
        svc.mutate_ad_group_criteria.assert_not_called()
        self.assertEqual(self.log(), [])

    def test_negative_or_bad_format_refused(self):
        self.queries([self._row("1~10", "ENABLED", negative=True)])
        with self.assertRaisesRegex(ToolError, "not a positive keyword"):
            keywords.set_keyword_status(
                customer_id=CID, keywords=["1~10"], status="PAUSED"
            )
        with self.assertRaisesRegex(ToolError, "format"):
            keywords.set_keyword_status(
                customer_id=CID, keywords=["10"], status="PAUSED"
            )

    def test_missing_keyword(self):
        self.queries([])
        with self.assertRaisesRegex(ToolError, "not found.*1~10"):
            keywords.set_keyword_status(
                customer_id=CID, keywords=["1~10"], status="PAUSED"
            )


class BudgetTest(_Base):

    def _row(self, micros=50_000_000, shared=False, refs=1):
        return [
            NS(
                campaign=NS(name="Rinoplastia"),
                campaign_budget=NS(
                    resource_name=f"customers/{CID}/campaignBudgets/77",
                    amount_micros=micros,
                    explicitly_shared=shared,
                    reference_count=refs,
                    period=_enum("DAILY"),
                ),
                customer=NS(currency_code="BRL"),
            )
        ]

    def test_propose_only_returns_current_and_new(self):
        self.queries(self._row())
        out = json.loads(
            budgets.propose_campaign_daily_budget(
                customer_id=CID, campaign_id="111", new_daily_amount=65
            )
        )
        self.assertEqual(out["status"], "PROPOSED")
        self.assertEqual(out["current_daily_amount"], "50.00")
        self.assertEqual(out["new_daily_amount"], "65.00")
        self.assertEqual(out["change_percent"], "+30.0%")
        self.assertIn("nada foi alterado", out["summary"])
        request = self.services[
            "CampaignBudgetService"
        ].mutate_campaign_budgets.call_args.kwargs["request"]
        self.assertTrue(request.validate_only)
        self.assertEqual(request.operations[0].update.amount_micros, 65_000_000)
        self.assertEqual(self.log(), [])

    def test_apply_without_confirm_apply_does_nothing(self):
        self.queries(self._row())
        checksum = json.loads(
            budgets.propose_campaign_daily_budget(
                customer_id=CID, campaign_id="111", new_daily_amount=65
            )
        )["checksum"]
        svc = self.services["CampaignBudgetService"]
        svc.mutate_campaign_budgets.reset_mock()
        with self.assertRaisesRegex(ToolError, "confirm_apply=True"):
            budgets.propose_campaign_daily_budget(
                customer_id=CID,
                campaign_id="111",
                new_daily_amount=65,
                validate_only=False,
                checksum=checksum,
            )
        svc.mutate_campaign_budgets.assert_not_called()
        self.assertEqual(self.log(), [])

    def test_apply_with_confirmation_logs_before_after(self):
        self.queries(self._row(), self._row())
        svc = self.services["CampaignBudgetService"]
        checksum = json.loads(
            budgets.propose_campaign_daily_budget(
                customer_id=CID, campaign_id="111", new_daily_amount=40.5
            )
        )["checksum"]
        svc.mutate_campaign_budgets.return_value = _resp(
            f"customers/{CID}/campaignBudgets/77"
        )
        msg = budgets.propose_campaign_daily_budget(
            customer_id=CID,
            campaign_id="111",
            new_daily_amount=40.5,
            validate_only=False,
            checksum=checksum,
            confirm_apply=True,
        )
        self.assertIn("BRL 50.00 → BRL 40.50", msg)
        request = svc.mutate_campaign_budgets.call_args.kwargs["request"]
        self.assertFalse(request.validate_only)
        entry = self.log()[0]
        self.assertEqual(
            entry["antes"], {"valor_diario": "50.00", "moeda": "BRL"}
        )
        self.assertEqual(
            entry["depois"], {"valor_diario": "40.50", "moeda": "BRL"}
        )

    def test_budget_changed_since_proposal_applies_nothing(self):
        self.queries(self._row(50_000_000), self._row(55_000_000))
        svc = self.services["CampaignBudgetService"]
        checksum = json.loads(
            budgets.propose_campaign_daily_budget(
                customer_id=CID, campaign_id="111", new_daily_amount=65
            )
        )["checksum"]
        svc.mutate_campaign_budgets.reset_mock()
        with self.assertRaisesRegex(ToolError, "checksum"):
            budgets.propose_campaign_daily_budget(
                customer_id=CID,
                campaign_id="111",
                new_daily_amount=65,
                validate_only=False,
                checksum=checksum,
                confirm_apply=True,
            )
        svc.mutate_campaign_budgets.assert_not_called()

    def test_shared_budget_refused(self):
        self.queries(self._row(shared=True, refs=3))
        with self.assertRaisesRegex(ToolError, "shared"):
            budgets.propose_campaign_daily_budget(
                customer_id=CID, campaign_id="111", new_daily_amount=65
            )

    def test_invalid_amounts(self):
        for bad in (0, -5, "abc"):
            with self.assertRaises(ToolError):
                budgets.propose_campaign_daily_budget(
                    customer_id=CID, campaign_id="111", new_daily_amount=bad
                )

    def test_same_amount_is_an_error(self):
        self.queries(self._row(50_000_000))
        with self.assertRaisesRegex(ToolError, "Nada a mudar"):
            budgets.propose_campaign_daily_budget(
                customer_id=CID, campaign_id="111", new_daily_amount=50
            )


class ChangeLogTest(_Base):

    def test_record_read_filter_and_brt(self):
        change_log.record_change(
            tool="t",
            customer_id="1",
            item="a",
            before="x",
            after="y",
            result="r",
            now=datetime(2026, 12, 3, 13, 0, tzinfo=timezone.utc),
        )
        change_log.record_change(
            tool="t",
            customer_id="2",
            item="b",
            before=None,
            after=None,
            result="r",
        )
        entries = change_log.read_changes()
        self.assertEqual([e["item"] for e in entries], ["b", "a"])
        first = change_log.read_changes(customer_id="1")[0]
        self.assertEqual(first["data_brt"], "03/12/2026 10:00:00")
        self.assertEqual(first["data_utc"], "2026-12-03T13:00:00+00:00")
        listed = changes.list_recent_changes(customer_id="2", limit=5)
        self.assertEqual([e["item"] for e in listed], ["b"])

    def test_write_failure_does_not_raise(self):
        with patch.dict(
            os.environ,
            {change_log.CHANGE_LOG_ENV_VAR: "/proc/nao/pode/x.jsonl"},
        ):
            entry = change_log.record_change(
                tool="t",
                customer_id="1",
                item="a",
                before=None,
                after=None,
                result="r",
            )
        self.assertEqual(entry["conta"], "1")

    def test_empty_log(self):
        self.assertEqual(change_log.read_changes(), [])


if __name__ == "__main__":
    unittest.main()


# --- Ferramentas novas (07/12/2026) -------------------------------------------


def _rec(rid, rtype="KEYWORD", campaign="customers/1234567890/campaigns/9", dismissed=False):
    return NS(
        recommendation=NS(
            resource_name=f"customers/{CID}/recommendations/{rid}",
            type_=_enum(rtype),
            campaign=campaign,
            dismissed=dismissed,
        )
    )


def _camp_name(rn="customers/1234567890/campaigns/9", name="Robótica"):
    return NS(campaign=NS(resource_name=rn, name=name))


class DismissRecommendationsTest(_Base):

    def test_propose_reads_only_and_skips_dismissed(self):
        # 1ª leitura: ativas; 2ª: as que faltaram, entre as dispensadas; 3ª: nomes.
        self.queries([_rec("a")], [_rec("b", dismissed=True)], [_camp_name()])
        svc = self.services["RecommendationService"]

        out = json.loads(
            recommendations.dismiss_recommendations(
                customer_id=CID,
                recommendations=["a", f"customers/{CID}/recommendations/b"],
            )
        )

        self.assertEqual(out["status"], "PROPOSED")
        self.assertEqual(len(out["change_items"]), 1)
        item = out["change_items"][0]
        self.assertEqual(item["original_value_readable"], "ativa")
        self.assertEqual(item["value_readable"], "dispensada")
        self.assertIn('campanha "Robótica"', item["primary_key_readable"])
        self.assertEqual(len(out["already_dismissed"]), 1)
        self.assertIn("nada foi dispensado", out["summary"])
        svc.dismiss_recommendation.assert_not_called()
        self.assertEqual(self.log(), [])

    def test_allowed_types_refuses_other_types(self):
        self.queries([_rec("a", "KEYWORD"), _rec("b", "CAMPAIGN_BUDGET")])
        with self.assertRaisesRegex(ToolError, "CAMPAIGN_BUDGET"):
            recommendations.dismiss_recommendations(
                customer_id=CID, recommendations=["a", "b"], allowed_types=["KEYWORD"]
            )
        self.services["RecommendationService"].dismiss_recommendation.assert_not_called()

    def test_other_account_and_unknown_type_refused(self):
        with self.assertRaisesRegex(ToolError, "another account"):
            recommendations.dismiss_recommendations(
                customer_id=CID, recommendations=["customers/999/recommendations/x"]
            )
        with self.assertRaisesRegex(ToolError, "unknown recommendation type"):
            recommendations.dismiss_recommendations(
                customer_id=CID, recommendations=["a"], allowed_types=["NAO_EXISTE"]
            )

    def test_apply_dismisses_and_logs(self):
        self.queries([_rec("a")], [_camp_name()], [_rec("a")], [_camp_name()])
        checksum = json.loads(
            recommendations.dismiss_recommendations(customer_id=CID, recommendations=["a"])
        )["checksum"]
        svc = self.services["RecommendationService"]
        svc.dismiss_recommendation.return_value = _resp(
            f"customers/{CID}/recommendations/a"
        )

        msg = recommendations.dismiss_recommendations(
            customer_id=CID, recommendations=["a"], validate_only=False, checksum=checksum
        )

        self.assertIn("Dispensadas 1", msg)
        request = svc.dismiss_recommendation.call_args.kwargs["request"]
        self.assertEqual(
            request.operations[0].resource_name, f"customers/{CID}/recommendations/a"
        )
        entry = self.log()[0]
        self.assertEqual(entry["ferramenta"], "dismiss_recommendations")
        self.assertEqual(entry["antes"], {"situacao": "ativa"})
        self.assertEqual(entry["depois"], {"situacao": "dispensada"})

    def test_checksum_breaks_if_state_changed(self):
        # Proposta com a e b ativas; na confirmação b já foi dispensada em outro lugar.
        self.queries(
            [_rec("a"), _rec("b")], [_camp_name()],
            [_rec("a")], [_rec("b", dismissed=True)], [_camp_name()],
        )
        checksum = json.loads(
            recommendations.dismiss_recommendations(
                customer_id=CID, recommendations=["a", "b"]
            )
        )["checksum"]
        with self.assertRaisesRegex(ToolError, "checksum"):
            recommendations.dismiss_recommendations(
                customer_id=CID, recommendations=["a", "b"],
                validate_only=False, checksum=checksum,
            )
        self.services["RecommendationService"].dismiss_recommendation.assert_not_called()
        self.assertEqual(self.log(), [])


def _set(sid=55, name="DK | Negativas padrão", stype="NEGATIVE_KEYWORDS", status="ENABLED"):
    return NS(
        shared_set=NS(id=sid, name=name, type_=_enum(stype), status=_enum(status))
    )


def _shared_crit(text, match="PHRASE"):
    return NS(shared_criterion=NS(keyword=NS(text=text, match_type=_enum(match))))


def _mutate_resp(*pairs):
    out = []
    for kind, name in pairs:
        r = NS(
            shared_set_result=NS(resource_name=""),
            shared_criterion_result=NS(resource_name=""),
        )
        getattr(r, f"{kind}_result").resource_name = name
        out.append(r)
    return NS(mutate_operation_responses=out)


class UpsertNegativeListTest(_Base):

    def test_new_list_is_created_with_terms_in_one_request(self):
        self.queries([])  # nenhuma lista com esse nome
        out = json.loads(
            shared_sets.upsert_negative_keyword_list(
                customer_id=CID, list_name=" DK |  Negativas padrão ",
                keywords=["grátis", "vagas"],
            )
        )
        self.assertFalse(out["list_exists"])
        self.assertEqual(len(out["change_items"]), 3)
        self.assertEqual(out["change_items"][0]["entity_readable"],
                         "Lista de palavras-chave negativas")
        request = self.services["GoogleAdsService"].mutate.call_args.kwargs["request"]
        self.assertTrue(request.validate_only)
        ops = request.mutate_operations
        self.assertEqual(ops[0].shared_set_operation.create.name, "DK | Negativas padrão")
        self.assertEqual(ops[0].shared_set_operation.create.resource_name,
                         f"customers/{CID}/sharedSets/-1")
        self.assertEqual(ops[1].shared_criterion_operation.create.shared_set,
                         f"customers/{CID}/sharedSets/-1")
        self.assertEqual(
            ops[1].shared_criterion_operation.create.keyword.match_type,
            self.real.enums.KeywordMatchTypeEnum.PHRASE,
        )
        self.assertEqual(self.log(), [])

    def test_existing_list_skips_terms_and_never_creates_set(self):
        self.queries([_set()], [_shared_crit("Grátis"), _shared_crit("vagas", "EXACT")])
        out = json.loads(
            shared_sets.upsert_negative_keyword_list(
                customer_id=CID, list_name="DK | Negativas padrão",
                keywords=["grátis", "vagas"],
            )
        )
        self.assertTrue(out["list_exists"])
        self.assertEqual(out["already_exist"], ["grátis"])
        ops = self.services["GoogleAdsService"].mutate.call_args.kwargs["request"].mutate_operations
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].shared_criterion_operation.create.keyword.text, "vagas")
        self.assertEqual(ops[0].shared_criterion_operation.create.shared_set,
                         f"customers/{CID}/sharedSets/55")

    def test_wrong_type_refused(self):
        self.queries([_set(stype="NEGATIVE_PLACEMENTS")])
        with self.assertRaisesRegex(ToolError, "NEGATIVE_PLACEMENTS"):
            shared_sets.upsert_negative_keyword_list(
                customer_id=CID, list_name="DK | Negativas padrão", keywords=["x"]
            )

    def test_apply_logs_list_and_terms(self):
        self.queries([], [])
        args = dict(customer_id=CID, list_name="DK | Negativas padrão", keywords=["grátis"])
        checksum = json.loads(shared_sets.upsert_negative_keyword_list(**args))["checksum"]
        self.services["GoogleAdsService"].mutate.return_value = _mutate_resp(
            ("shared_set", f"customers/{CID}/sharedSets/88"),
            ("shared_criterion", f"customers/{CID}/sharedCriteria/88~1"),
        )
        msg = shared_sets.upsert_negative_keyword_list(
            **args, validate_only=False, checksum=checksum
        )
        self.assertIn("Criada a lista e adicionadas 1", msg)
        log = self.log()
        self.assertEqual(len(log), 2)
        self.assertEqual(log[0]["depois"], {"lista": "DK | Negativas padrão",
                                            "tipo": "NEGATIVE_KEYWORDS"})
        self.assertIn("(88)", log[1]["item"])

    def test_checksum_breaks_if_list_created_in_between(self):
        self.queries([], [_set()], [])
        args = dict(customer_id=CID, list_name="DK | Negativas padrão", keywords=["grátis"])
        checksum = json.loads(shared_sets.upsert_negative_keyword_list(**args))["checksum"]
        with self.assertRaisesRegex(ToolError, "checksum"):
            shared_sets.upsert_negative_keyword_list(
                **args, validate_only=False, checksum=checksum
            )
        self.assertEqual(self.log(), [])


def _campaign(cid_, name="Robótica", status="ENABLED"):
    return NS(campaign=NS(id=int(cid_), name=name, status=_enum(status)))


class AttachToCampaignsTest(_Base):

    def test_by_name_skips_campaigns_that_have_it(self):
        self.queries(
            [_set()],  # nome
            [_campaign("1"), _campaign("2", "Desenho")],
            [NS(campaign=NS(id=1))],  # 1 já tem a lista
        )
        out = json.loads(
            shared_sets.attach_to_campaigns(
                customer_id=CID, shared_set="DK | Negativas padrão", campaign_ids=["1", 2]
            )
        )
        self.assertEqual(len(out["change_items"]), 1)
        self.assertIn("Desenho", out["change_items"][0]["primary_key_readable"])
        self.assertEqual(len(out["already_attached"]), 1)
        request = self.services[
            "CampaignSharedSetService"
        ].mutate_campaign_shared_sets.call_args.kwargs["request"]
        self.assertTrue(request.validate_only)
        self.assertEqual(request.operations[0].create.campaign, f"customers/{CID}/campaigns/2")
        self.assertEqual(request.operations[0].create.shared_set, f"customers/{CID}/sharedSets/55")

    def test_refuses_removed_campaign_and_wrong_type(self):
        self.queries([_set()], [_campaign("1", status="REMOVED")])
        with self.assertRaisesRegex(ToolError, "Removed campaigns"):
            shared_sets.attach_to_campaigns(customer_id=CID, shared_set="55", campaign_ids=["1"])
        self.queries([_set(stype="NEGATIVE_PLACEMENTS")])
        with self.assertRaisesRegex(ToolError, "not NEGATIVE_KEYWORDS"):
            shared_sets.attach_to_campaigns(customer_id=CID, shared_set="55", campaign_ids=["1"])
        self.services["CampaignSharedSetService"].mutate_campaign_shared_sets.assert_not_called()

    def test_apply_logs(self):
        rows = ([_set()], [_campaign("2", "Desenho")], [])
        self.queries(*rows, *rows)
        args = dict(customer_id=CID, shared_set="55", campaign_ids=["2"])
        checksum = json.loads(shared_sets.attach_to_campaigns(**args))["checksum"]
        svc = self.services["CampaignSharedSetService"]
        svc.mutate_campaign_shared_sets.return_value = _resp(
            f"customers/{CID}/campaignSharedSets/2~55"
        )
        msg = shared_sets.attach_to_campaigns(**args, validate_only=False, checksum=checksum)
        self.assertIn("aplicada em 1", msg)
        entry = self.log()[0]
        self.assertEqual(entry["antes"], "(sem a lista)")
        self.assertEqual(entry["depois"]["lista_id"], "55")


def _ad_group_row():
    return NS(
        ad_group=NS(id=7, name="Desenho Digital", status=_enum("ENABLED")),
        campaign=NS(id=9, name="Robótica", status=_enum("ENABLED")),
    )


def _agc(text, match="PHRASE", negative=False, status="ENABLED"):
    return NS(
        ad_group_criterion=NS(
            keyword=NS(text=text, match_type=_enum(match)),
            status=_enum(status),
            negative=negative,
        )
    )


def _cc(text, match):
    return NS(campaign_criterion=NS(keyword=NS(text=text, match_type=_enum(match))))


class AddKeywordsTest(_Base):

    def _rows(self):
        return (
            [_ad_group_row()],
            [_agc("curso de desenho", status="PAUSED"), _agc("de graça", "BROAD", negative=True)],
            [_cc("gratuito", "PHRASE"), _cc("curso", "EXACT")],
            [NS(shared_set=NS(id=55, name="DK | Negativas padrão"))],
            [NS(shared_set=NS(name="DK | Negativas padrão"),
                shared_criterion=NS(keyword=NS(text="online", match_type=_enum("BROAD"))))],
        )

    def test_propose_skips_existing_and_warns_without_blocking(self):
        self.queries(*self._rows())
        out = json.loads(
            keywords.add_keywords(
                customer_id=CID, ad_group_id="7",
                keywords=["Curso de desenho", "curso gratuito de desenho",
                          "aula de desenho online", "curso", "desenho para crianças",
                          "aula de graça"],
            )
        )
        self.assertEqual(out["already_exist"], ["Curso de desenho (PAUSED)"])
        self.assertEqual(len(out["change_items"]), 5)
        w = " | ".join(out["negative_warnings"])
        self.assertIn('"curso gratuito de desenho" esbarra na negativa PHRASE "gratuito" (campanha)', w)
        self.assertIn('"aula de desenho online" esbarra na negativa BROAD "online" (lista "DK | Negativas padrão")', w)
        self.assertIn('"curso" esbarra na negativa EXACT "curso" (campanha)', w)
        self.assertIn('"aula de graça" esbarra na negativa BROAD "de graça" (grupo)', w)
        self.assertNotIn("desenho para crianças", w)
        self.assertIn("Atenção: 4 aviso(s)", out["summary"])
        request = self.services[
            "AdGroupCriterionService"
        ].mutate_ad_group_criteria.call_args.kwargs["request"]
        self.assertTrue(request.validate_only)
        crit = request.operations[0].create
        self.assertEqual(crit.ad_group, f"customers/{CID}/adGroups/7")
        self.assertEqual(crit.status, self.real.enums.AdGroupCriterionStatusEnum.ENABLED)
        self.assertEqual(crit.keyword.match_type, self.real.enums.KeywordMatchTypeEnum.PHRASE)
        self.assertFalse(crit.negative)

    def test_apply_logs_each_keyword(self):
        self.queries(*self._rows(), *self._rows())
        args = dict(customer_id=CID, ad_group_id="7", keywords=["desenho para crianças"])
        checksum = json.loads(keywords.add_keywords(**args))["checksum"]
        svc = self.services["AdGroupCriterionService"]
        svc.mutate_ad_group_criteria.return_value = _resp(f"customers/{CID}/adGroupCriteria/7~99")
        msg = keywords.add_keywords(**args, validate_only=False, checksum=checksum)
        self.assertIn("Adicionadas 1", msg)
        entry = self.log()[0]
        self.assertEqual(entry["ferramenta"], "add_keywords")
        self.assertEqual(entry["depois"]["status"], "ENABLED")

    def test_checksum_breaks_if_keyword_added_in_between(self):
        rows = self._rows()
        later = (rows[0], rows[1] + [_agc("aula de pintura")], *rows[2:])
        self.queries(*rows, *later)
        args = dict(customer_id=CID, ad_group_id="7",
                    keywords=["aula de pintura", "aula de escultura"])
        checksum = json.loads(keywords.add_keywords(**args))["checksum"]
        svc = self.services["AdGroupCriterionService"]
        svc.mutate_ad_group_criteria.reset_mock()
        with self.assertRaisesRegex(ToolError, "checksum"):
            keywords.add_keywords(**args, validate_only=False, checksum=checksum)
        svc.mutate_ad_group_criteria.assert_not_called()
        self.assertEqual(self.log(), [])

    def test_blocking_negative_rules(self):
        b = keywords._blocking_negative
        self.assertTrue(b("aula de desenho online", "desenho online", "PHRASE"))
        self.assertFalse(b("aula online de desenho", "desenho online", "PHRASE"))
        self.assertTrue(b("aula online de desenho", "desenho online", "BROAD"))
        self.assertFalse(b("aula de desenho", "desenho", "EXACT"))
        self.assertTrue(b("Desenho", "desenho", "EXACT"))
        self.assertFalse(b("mecânica", "mecanica", "PHRASE"))


# --- Pacote 2 (07/12/2026): extensões, status e lances ---------------------


def _asset(aid, atype="SITELINK", text="Contato"):
    return NS(asset=NS(
        id=int(aid), type_=_enum(atype), name="",
        sitelink_asset=NS(link_text=text if atype == "SITELINK" else ""),
        callout_asset=NS(callout_text=text if atype == "CALLOUT" else ""),
        structured_snippet_asset=NS(header=""), call_asset=NS(phone_number=""),
        text_asset=NS(text=text if atype == "TEXT" else ""),
    ))


def _camp_link(camp, aid, ft="SITELINK", status="ENABLED"):
    return NS(campaign=NS(id=int(camp)), asset=NS(id=int(aid)),
              campaign_asset=NS(field_type=_enum(ft), status=_enum(status)))


class AssetLinksTest(_Base):

    def test_enable_creates_missing_reenables_paused_skips_enabled(self):
        self.queries(
            [_asset(1), _asset(2), _asset(3, "CALLOUT", "Aula grátis")],
            [_campaign("9")],
            [_camp_link(9, 1), _camp_link(9, 2, status="PAUSED")],
        )
        out = json.loads(asset_links.set_asset_links(
            customer_id=CID, level="CAMPAIGN", asset_ids=[1, 2, 3], target_ids=["9"]))
        self.assertEqual(len(out["already_in_status"]), 1)
        self.assertIn("ligar 1 extensão(ões) nova(s) e reativar 1", out["summary"])
        befores = [i["original_value_readable"] for i in out["change_items"]]
        self.assertEqual(befores, ["PAUSED", "(não ligada)"])
        request = self.services["CampaignAssetService"].mutate_campaign_assets.call_args.kwargs["request"]
        self.assertTrue(request.validate_only)
        upd, new = request.operations
        self.assertEqual(upd.update.resource_name, f"customers/{CID}/campaignAssets/9~2~SITELINK")
        self.assertEqual(list(upd.update_mask.paths), ["status"])
        self.assertEqual(new.create.campaign, f"customers/{CID}/campaigns/9")
        self.assertEqual(new.create.field_type, self.real.enums.AssetFieldTypeEnum.CALLOUT)
        self.assertEqual(self.log(), [])

    def test_pause_skips_not_linked_and_never_removes(self):
        self.queries([_asset(1), _asset(2)], [_campaign("9")], [_camp_link(9, 1)])
        out = json.loads(asset_links.set_asset_links(
            customer_id=CID, level="CAMPAIGN", asset_ids=[1, 2], target_ids=["9"], status="PAUSED"))
        self.assertEqual(len(out["not_linked"]), 1)
        request = self.services["CampaignAssetService"].mutate_campaign_assets.call_args.kwargs["request"]
        self.assertEqual(len(request.operations), 1)
        self.assertEqual(request.operations[0].update.status,
                         self.real.enums.AssetLinkStatusEnum.PAUSED)
        self.assertFalse(request.operations[0].remove)

    def test_image_needs_field_type_and_removed_campaign_refused(self):
        self.queries([_asset(5, "IMAGE")])
        with self.assertRaisesRegex(ToolError, "needs 'field_type'"):
            asset_links.set_asset_links(customer_id=CID, level="CAMPAIGN", asset_ids=[5], target_ids=["9"])
        self.queries([_asset(1)], [_campaign("9", status="REMOVED")])
        with self.assertRaisesRegex(ToolError, "was removed"):
            asset_links.set_asset_links(customer_id=CID, level="CAMPAIGN", asset_ids=[1], target_ids=["9"])

    def test_apply_logs_and_checksum_breaks_if_link_changed(self):
        rows = ([_asset(1)], [_campaign("9")], [])
        self.queries(*rows, *rows, [_asset(1)], [_campaign("9")], [_camp_link(9, 1, status="PAUSED")])
        args = dict(customer_id=CID, level="CAMPAIGN", asset_ids=[1], target_ids=["9"])
        checksum = json.loads(asset_links.set_asset_links(**args))["checksum"]
        svc = self.services["CampaignAssetService"]
        svc.mutate_campaign_assets.return_value = _resp(f"customers/{CID}/campaignAssets/9~1~SITELINK")
        asset_links.set_asset_links(**args, validate_only=False, checksum=checksum)
        self.assertEqual(self.log()[0]["antes"], {"ligacao": "(não ligada)"})
        self.assertEqual(self.log()[0]["depois"], {"ligacao": "ENABLED"})
        # Alguém ligou e pausou no meio: o mesmo checksum não vale mais.
        with self.assertRaisesRegex(ToolError, "checksum"):
            asset_links.set_asset_links(**args, validate_only=False, checksum=checksum)
        self.assertEqual(len(self.log()), 1)


class SetStatusTest(_Base):

    def test_pause_campaign_skips_paused_and_logs(self):
        rows = [_campaign("1", "A"), _campaign("2", "B", status="PAUSED")]
        self.queries(rows, rows)
        args = dict(customer_id=CID, level="CAMPAIGN", ids=["1", "2"], status="PAUSED")
        out = json.loads(campaigns.set_status(**args))
        self.assertEqual(len(out["change_items"]), 1)
        self.assertEqual(out["change_items"][0]["original_value_readable"], "ENABLED")
        self.assertIn("interrompe todos os anúncios", out["summary"])
        svc = self.services["CampaignService"]
        req = svc.mutate_campaigns.call_args.kwargs["request"]
        self.assertTrue(req.validate_only)
        self.assertEqual(req.operations[0].update.resource_name, f"customers/{CID}/campaigns/1")
        self.assertEqual(list(req.operations[0].update_mask.paths), ["status"])
        svc.mutate_campaigns.return_value = _resp(f"customers/{CID}/campaigns/1")
        campaigns.set_status(**args, validate_only=False, checksum=out["checksum"])
        self.assertEqual(self.log()[0]["depois"], {"status": "PAUSED"})

    def test_ad_uses_pair_ids_and_refuses_removed(self):
        ad = lambda st: [NS(
            ad_group_ad=NS(status=_enum(st), ad=NS(id=55, type_=_enum("RESPONSIVE_SEARCH_AD"),
                           responsive_search_ad=NS(headlines=[NS(text="Aula grátis")]))),
            ad_group=NS(id=7, name="Robótica"), campaign=NS(name="NOV26"))]
        self.queries(ad("PAUSED"))
        out = json.loads(campaigns.set_status(customer_id=CID, level="AD", ids=["7~55"], status="ENABLED"))
        self.assertIn('"Aula grátis"', out["change_items"][0]["primary_key_readable"])
        req = self.services["AdGroupAdService"].mutate_ad_group_ads.call_args.kwargs["request"]
        self.assertEqual(req.operations[0].update.resource_name, f"customers/{CID}/adGroupAds/7~55")
        self.queries(ad("REMOVED"))
        with self.assertRaisesRegex(ToolError, "was removed"):
            campaigns.set_status(customer_id=CID, level="AD", ids=["7~55"], status="ENABLED")
        with self.assertRaisesRegex(ToolError, "format"):
            campaigns.set_status(customer_id=CID, level="AD", ids=["55"], status="ENABLED")

    def test_checksum_breaks_if_status_changed(self):
        # Proposta: pausar 1 e 2 (ativas). Na confirmação a 2 já foi pausada à mão.
        self.queries(
            [_campaign("1", "A"), _campaign("2", "B")],
            [_campaign("1", "A"), _campaign("2", "B", status="PAUSED")],
        )
        args = dict(customer_id=CID, level="CAMPAIGN", ids=["1", "2"], status="PAUSED")
        checksum = json.loads(campaigns.set_status(**args))["checksum"]
        svc = self.services["CampaignService"]
        svc.mutate_campaigns.reset_mock()
        with self.assertRaisesRegex(ToolError, "checksum"):
            campaigns.set_status(**args, validate_only=False, checksum=checksum)
        svc.mutate_campaigns.assert_not_called()
        self.assertEqual(self.log(), [])


def _ag_bid(agid=7, micros=1_500_000, strategy="MANUAL_CPC"):
    return NS(ad_group=NS(id=agid, name="Robótica", status=_enum("ENABLED"), cpc_bid_micros=micros),
              campaign=NS(name="NOV26", bidding_strategy_type=_enum(strategy)),
              customer=NS(currency_code="BRL"))


def _kw_bid(own=0, effective=1_500_000):
    return NS(
        ad_group_criterion=NS(
            resource_name=f"customers/{CID}/adGroupCriteria/7~99",
            keyword=NS(text="aula de robótica", match_type=_enum("PHRASE")),
            status=_enum("ENABLED"), negative=False, type_=_enum("KEYWORD"),
            cpc_bid_micros=own, effective_cpc_bid_micros=effective),
        ad_group=NS(id=7, name="Robótica"),
        campaign=NS(name="NOV26", bidding_strategy_type=_enum("MANUAL_CPC")),
        customer=NS(currency_code="BRL"))


class CpcBidsTest(_Base):

    def test_propose_ad_group_cpc(self):
        self.queries([_ag_bid()])
        out = json.loads(bids.propose_cpc_bids(customer_id=CID, level="AD_GROUP", ids=["7"], new_cpc=2))
        self.assertIn("nada foi alterado", out["summary"])
        self.assertIn("+33.3%", out["summary"])
        item = out["change_items"][0]
        self.assertEqual((item["original_value_readable"], item["value_readable"]), ("1.50", "2.00"))
        req = self.services["AdGroupService"].mutate_ad_groups.call_args.kwargs["request"]
        self.assertTrue(req.validate_only)
        self.assertEqual(req.operations[0].update.cpc_bid_micros, 2_000_000)
        self.assertEqual(self.log(), [])

    def test_keyword_without_own_bid_shows_inherited(self):
        self.queries([_kw_bid()])
        out = json.loads(bids.propose_cpc_bids(customer_id=CID, level="KEYWORD", ids=["7~99"], new_cpc=1.8))
        self.assertEqual(out["change_items"][0]["original_value_readable"], "1.50 (herdado do grupo)")

    def test_refuses_automated_strategy(self):
        self.queries([_ag_bid(strategy="TARGET_SPEND")])
        with self.assertRaisesRegex(ToolError, "Maximizar cliques"):
            bids.propose_cpc_bids(customer_id=CID, level="AD_GROUP", ids=["7"], new_cpc=2)
        self.services["AdGroupService"].mutate_ad_groups.assert_not_called()

    def test_apply_needs_confirm_apply_before_any_call(self):
        with self.assertRaisesRegex(ToolError, "confirm_apply=True"):
            bids.propose_cpc_bids(customer_id=CID, level="AD_GROUP", ids=["7"], new_cpc=2,
                                  validate_only=False, checksum="x")
        self.services["GoogleAdsService"].search_stream.assert_not_called()

    def test_apply_with_confirmation_logs(self):
        self.queries([_ag_bid()], [_ag_bid()])
        args = dict(customer_id=CID, level="AD_GROUP", ids=["7"], new_cpc=2)
        checksum = json.loads(bids.propose_cpc_bids(**args))["checksum"]
        svc = self.services["AdGroupService"]
        svc.mutate_ad_groups.return_value = _resp(f"customers/{CID}/adGroups/7")
        bids.propose_cpc_bids(**args, validate_only=False, checksum=checksum, confirm_apply=True)
        entry = self.log()[0]
        self.assertEqual(entry["antes"], {"cpc": "1.50", "moeda": "BRL"})
        self.assertEqual(entry["depois"], {"cpc": "2.00", "moeda": "BRL"})

    def test_checksum_breaks_if_bid_changed(self):
        self.queries([_ag_bid()], [_ag_bid(micros=1_700_000)])
        args = dict(customer_id=CID, level="AD_GROUP", ids=["7"], new_cpc=2)
        checksum = json.loads(bids.propose_cpc_bids(**args))["checksum"]
        with self.assertRaisesRegex(ToolError, "checksum"):
            bids.propose_cpc_bids(**args, validate_only=False, checksum=checksum, confirm_apply=True)
        self.assertEqual(self.log(), [])


def _camp_bid(strategy="TARGET_SPEND", ceiling=0, mc_cpa=0, portfolio=""):
    return [NS(
        campaign=NS(id=9, name="NOV26", status=_enum("ENABLED"),
                    bidding_strategy_type=_enum(strategy), bidding_strategy=portfolio,
                    maximize_conversions=NS(target_cpa_micros=mc_cpa),
                    target_cpa=NS(target_cpa_micros=0),
                    target_spend=NS(cpc_bid_ceiling_micros=ceiling)),
        customer=NS(currency_code="BRL"))]


class CampaignBidTargetTest(_Base):

    def test_max_cpc_limit_on_maximize_clicks(self):
        self.queries(_camp_bid(ceiling=3_000_000))
        out = json.loads(bids.propose_campaign_bid_target(
            customer_id=CID, campaign_id=9, target="MAX_CPC_LIMIT", new_amount=2.5))
        self.assertEqual(out["current_amount"], "3.00")
        self.assertEqual(out["change_percent"], "-16.7%")
        req = self.services["CampaignService"].mutate_campaigns.call_args.kwargs["request"]
        op = req.operations[0]
        self.assertEqual(op.update.target_spend.cpc_bid_ceiling_micros, 2_500_000)
        self.assertEqual(list(op.update_mask.paths), ["target_spend.cpc_bid_ceiling_micros"])

    def test_target_cpa_without_target_today_warns(self):
        self.queries(_camp_bid(strategy="MAXIMIZE_CONVERSIONS"))
        out = json.loads(bids.propose_campaign_bid_target(
            customer_id=CID, campaign_id=9, target="TARGET_CPA", new_amount=40))
        self.assertEqual(out["current_amount"], "(sem valor)")
        self.assertIn("muda como o Google dá lances", out["summary"])
        op = self.services["CampaignService"].mutate_campaigns.call_args.kwargs["request"].operations[0]
        self.assertEqual(list(op.update_mask.paths), ["maximize_conversions.target_cpa_micros"])

    def test_refuses_mismatch_and_portfolio(self):
        self.queries(_camp_bid(strategy="TARGET_SPEND"))
        with self.assertRaisesRegex(ToolError, "use target MAX_CPC_LIMIT"):
            bids.propose_campaign_bid_target(customer_id=CID, campaign_id=9, target="TARGET_CPA", new_amount=40)
        self.queries(_camp_bid(portfolio="customers/1/biddingStrategies/3"))
        with self.assertRaisesRegex(ToolError, "portfolio"):
            bids.propose_campaign_bid_target(customer_id=CID, campaign_id=9, target="MAX_CPC_LIMIT", new_amount=2)
        self.services["CampaignService"].mutate_campaigns.assert_not_called()

    def test_apply_only_with_confirm_and_logs(self):
        self.queries(_camp_bid(ceiling=3_000_000), _camp_bid(ceiling=3_000_000))
        args = dict(customer_id=CID, campaign_id=9, target="MAX_CPC_LIMIT", new_amount=2.5)
        checksum = json.loads(bids.propose_campaign_bid_target(**args))["checksum"]
        with self.assertRaisesRegex(ToolError, "confirm_apply=True"):
            bids.propose_campaign_bid_target(**args, validate_only=False, checksum=checksum)
        svc = self.services["CampaignService"]
        svc.mutate_campaigns.return_value = _resp(f"customers/{CID}/campaigns/9")
        bids.propose_campaign_bid_target(**args, validate_only=False, checksum=checksum, confirm_apply=True)
        entry = self.log()[0]
        self.assertEqual(entry["antes"], {"valor": "3.00", "moeda": "BRL"})
        self.assertEqual(entry["depois"], {"valor": "2.50", "moeda": "BRL"})


# --- Pacote 3 (07/12/2026): aplicar recomendação, planejador, anúncio, segmentação, login ---


def _rec_kw(rid, rtype="KEYWORD", text="robótica educacional", dismissed=False):
    return NS(recommendation=NS(
        resource_name=f"customers/{CID}/recommendations/{rid}", type_=_enum(rtype),
        campaign="customers/1234567890/campaigns/9", dismissed=dismissed,
        keyword_recommendation=NS(keyword=NS(text=text, match_type=_enum("PHRASE")))))


class ApplyRecommendationsTest(_Base):

    def test_refuses_money_and_opt_in_types_before_reading(self):
        for t in ("CAMPAIGN_BUDGET", "SEARCH_PARTNERS_OPT_IN", "TARGET_CPA_OPT_IN", "USE_BROAD_MATCH_KEYWORD"):
            with self.assertRaisesRegex(ToolError, "does not apply"):
                recommendations.apply_recommendations(customer_id=CID, recommendations=["a"], allowed_types=[t])
        with self.assertRaisesRegex(ToolError, "required"):
            recommendations.apply_recommendations(customer_id=CID, recommendations=["a"], allowed_types=[])
        self.services["GoogleAdsService"].search_stream.assert_not_called()

    def test_propose_reads_only_and_shows_keyword(self):
        self.queries([_rec_kw("a")], [_camp_name()])
        out = json.loads(recommendations.apply_recommendations(
            customer_id=CID, recommendations=["a"], allowed_types=["KEYWORD"]))
        self.assertIn('"robótica educacional" [PHRASE]', out["change_items"][0]["primary_key_readable"])
        self.assertIn("nada foi aplicado", out["summary"])
        self.services["RecommendationService"].apply_recommendation.assert_not_called()

    def test_type_outside_allowed_refused(self):
        self.queries([_rec_kw("a"), _rec_kw("b", "SITELINK_ASSET")])
        with self.assertRaisesRegex(ToolError, "SITELINK_ASSET"):
            recommendations.apply_recommendations(
                customer_id=CID, recommendations=["a", "b"], allowed_types=["KEYWORD"])

    def test_apply_logs(self):
        self.queries([_rec_kw("a")], [_camp_name()], [_rec_kw("a")], [_camp_name()])
        args = dict(customer_id=CID, recommendations=["a"], allowed_types=["KEYWORD"])
        checksum = json.loads(recommendations.apply_recommendations(**args))["checksum"]
        svc = self.services["RecommendationService"]
        svc.apply_recommendation.return_value = _resp(f"customers/{CID}/recommendations/a")
        recommendations.apply_recommendations(**args, validate_only=False, checksum=checksum)
        req = svc.apply_recommendation.call_args.kwargs["request"]
        self.assertEqual(req.operations[0].resource_name, f"customers/{CID}/recommendations/a")
        self.assertEqual(self.log()[0]["depois"], {"situacao": "aplicada"})


def _idea(text, searches, low=1_000_000, high=3_000_000):
    return NS(text=text, keyword_idea_metrics=NS(
        avg_monthly_searches=searches, competition=_enum("MEDIUM"),
        low_top_of_page_bid_micros=low, high_top_of_page_bid_micros=high))


class KeywordPlannerTest(_Base):

    def _geo(self):
        geo = NS(resource_name="geoTargetConstants/1001773", id=1001773,
                 canonical_name="Uberlandia,State of Minas Gerais,Brazil",
                 target_type=_enum("City"), status=_enum("ENABLED"))
        self.services["GeoTargetConstantService"].suggest_geo_target_constants.return_value = NS(
            geo_target_constant_suggestions=[NS(search_term="Uberlândia", geo_target_constant=geo)])

    def test_ideas_sorted_with_city_and_currency(self):
        self._geo()
        self.queries([NS(customer=NS(currency_code="BRL"))])
        self.services["KeywordPlanIdeaService"].generate_keyword_ideas.return_value = [
            _idea("robótica infantil", 90), _idea("curso de robótica", 480)]
        out = keyword_planner.generate_keyword_ideas(
            customer_id=CID, keywords=["robótica"], locations=["Uberlândia"])
        self.assertEqual([i["palavra"] for i in out["ideias"]], ["curso de robótica", "robótica infantil"])
        self.assertEqual(out["ideias"][0]["lance_topo_max"], "3.00")
        req = self.services["KeywordPlanIdeaService"].generate_keyword_ideas.call_args.kwargs["request"]
        self.assertEqual(list(req.geo_target_constants), ["geoTargetConstants/1001773"])
        self.assertEqual(req.language, "languageConstants/1014")
        self.assertEqual(list(req.keyword_seed.keywords), ["robótica"])

    def test_access_level_error_is_explained(self):
        from google.ads.googleads.errors import GoogleAdsException
        self.queries([NS(customer=NS(currency_code="BRL"))])
        exc = GoogleAdsException(None, None, MagicMock(), "req")
        self.services["KeywordPlanIdeaService"].generate_keyword_ideas.side_effect = exc
        with patch("ads_mcp.utils.format_google_ads_error",
                   return_value="DEVELOPER_TOKEN_NOT_APPROVED: The developer token is not approved."):
            with self.assertRaisesRegex(ToolError, "nível Básico"):
                keyword_planner.generate_keyword_ideas(customer_id=CID, keywords=["robótica"])

    def test_needs_a_seed(self):
        with self.assertRaisesRegex(ToolError, "keywords"):
            keyword_planner.generate_keyword_ideas(customer_id=CID)


def _ag_row():
    return [NS(ad_group=NS(id=7, name="Robótica", status=_enum("ENABLED")),
               campaign=NS(name="NOV26", status=_enum("ENABLED")))]


def _rsa(ad_id, heads, descs, url="https://techers.com.br", status="ENABLED"):
    return NS(ad_group_ad=NS(status=_enum(status), ad=NS(
        id=ad_id, final_urls=[url],
        responsive_search_ad=NS(headlines=[NS(text=h) for h in heads],
                                descriptions=[NS(text=d) for d in descs]))))


H = ["Aula Experimental Grátis", "Robótica Para Crianças", "Techers Uberlândia"]
D = ["Agende a aula experimental do seu filho.", "Robótica e programação com método próprio."]


class ResponsiveSearchAdTest(_Base):

    def test_propose_builds_ad_and_validates(self):
        self.queries(_ag_row(), [])
        out = json.loads(ads.create_responsive_search_ad(
            customer_id=CID, ad_group_id=7, headlines=H, descriptions=D,
            final_url="https://techers.com.br", path1="robotica"))
        self.assertIn("3 títulos", out["summary"])
        self.assertIn("Menos de 8 títulos", out["summary"])
        req = self.services["AdGroupAdService"].mutate_ad_group_ads.call_args.kwargs["request"]
        self.assertTrue(req.validate_only)
        aga = req.operations[0].create
        self.assertEqual(aga.ad_group, f"customers/{CID}/adGroups/7")
        self.assertEqual([h.text for h in aga.ad.responsive_search_ad.headlines], H)
        self.assertEqual(aga.ad.responsive_search_ad.path1, "robotica")
        self.assertEqual(self.log(), [])

    def test_limits_and_duplicates(self):
        with self.assertRaisesRegex(ToolError, "max 30"):
            ads.create_responsive_search_ad(customer_id=CID, ad_group_id=7,
                headlines=H + ["x" * 31], descriptions=D, final_url="https://a.b")
        with self.assertRaisesRegex(ToolError, "3 to 15 headline"):
            ads.create_responsive_search_ad(customer_id=CID, ad_group_id=7,
                headlines=H[:2], descriptions=D, final_url="https://a.b")
        self.queries(_ag_row(), [_rsa(55, [h.upper() for h in H], D, url="https://techers.com.br/")])
        with self.assertRaisesRegex(ToolError, "já existe"):
            ads.create_responsive_search_ad(customer_id=CID, ad_group_id=7,
                headlines=H, descriptions=D, final_url="https://techers.com.br")

    def test_warns_when_group_has_three_enabled_and_logs_on_apply(self):
        others = [_rsa(i, [f"T{i}a", f"T{i}b", f"T{i}c"], D) for i in (1, 2, 3)]
        self.queries(_ag_row(), others, _ag_row(), others)
        args = dict(customer_id=CID, ad_group_id=7, headlines=H, descriptions=D,
                    final_url="https://techers.com.br")
        out = json.loads(ads.create_responsive_search_ad(**args))
        self.assertIn("já tem 3 anúncios responsivos ativos", out["summary"])
        svc = self.services["AdGroupAdService"]
        svc.mutate_ad_group_ads.return_value = _resp(f"customers/{CID}/adGroupAds/7~99")
        ads.create_responsive_search_ad(**args, validate_only=False, checksum=out["checksum"])
        self.assertEqual(self.log()[0]["depois"]["titulos"], H)


def _camp_t(strategy="TARGET_SPEND", presence="PRESENCE_OR_INTEREST"):
    return [NS(campaign=NS(id=9, name="NOV26", status=_enum("ENABLED"),
                           bidding_strategy_type=_enum(strategy),
                           geo_target_type_setting=NS(positive_geo_target_type=_enum(presence))))]


def _sched(cid_, day, sh, sm, eh, em, mod=None):
    return NS(campaign_criterion=NS(criterion_id=cid_, bid_modifier=mod, ad_schedule=NS(
        day_of_week=_enum(day), start_hour=sh, start_minute=_enum(sm), end_hour=eh, end_minute=_enum(em))))


class AdScheduleTest(_Base):

    def test_first_schedule_warns_and_expands_weekdays(self):
        self.queries(_camp_t(), [])
        out = json.loads(targeting.add_ad_schedule(
            customer_id=CID, campaign_id=9, periods=[{"day": "WEEKDAYS", "start": "08:00", "end": "18:30"}]))
        self.assertEqual(len(out["change_items"]), 5)
        self.assertIn("só vai rodar nos períodos listados", out["summary"])
        req = self.services["CampaignCriterionService"].mutate_campaign_criteria.call_args.kwargs["request"]
        s = req.operations[0].create.ad_schedule
        self.assertEqual(s.day_of_week, self.real.enums.DayOfWeekEnum.MONDAY)
        self.assertEqual(s.end_minute, self.real.enums.MinuteOfHourEnum.THIRTY)

    def test_existing_identical_skipped_overlap_refused_and_adjust_updates(self):
        existing = [_sched(301, "MONDAY", 8, "ZERO", 18, "ZERO")]
        self.queries(_camp_t(), existing)
        with self.assertRaisesRegex(ToolError, "overlaps the existing"):
            targeting.add_ad_schedule(customer_id=CID, campaign_id=9,
                periods=[{"day": "MONDAY", "start": "12:00", "end": "20:00"}])
        self.queries(_camp_t(strategy="MANUAL_CPC"), existing)
        out = json.loads(targeting.add_ad_schedule(customer_id=CID, campaign_id=9,
            periods=[{"day": "MONDAY", "start": "08:00", "end": "18:00"},
                     {"day": "TUESDAY", "start": "08:00", "end": "18:00"}],
            bid_adjustment_percent=20))
        req = self.services["CampaignCriterionService"].mutate_campaign_criteria.call_args.kwargs["request"]
        upd = req.operations[0]
        self.assertEqual(upd.update.resource_name, f"customers/{CID}/campaignCriteria/9~301")
        self.assertAlmostEqual(upd.update.bid_modifier, 1.2)
        self.assertNotIn("só vai rodar", out["summary"])

    def test_smart_bidding_warning_and_invalid_minutes(self):
        self.queries(_camp_t(), [_sched(301, "MONDAY", 8, "ZERO", 18, "ZERO")])
        out = json.loads(targeting.add_ad_schedule(customer_id=CID, campaign_id=9,
            periods=[{"day": "SUNDAY", "start": "00:00", "end": "24:00"}], bid_adjustment_percent=30))
        self.assertIn("ignora ajustes de lance", out["summary"])
        with self.assertRaisesRegex(ToolError, "invalid"):
            targeting.add_ad_schedule(customer_id=CID, campaign_id=9,
                periods=[{"day": "MONDAY", "start": "08:10", "end": "18:00"}])


def _loc(geo, negative=False):
    return NS(campaign_criterion=NS(type_=_enum("LOCATION"), negative=negative,
              location=NS(geo_target_constant=geo),
              proximity=NS(radius=0, address=NS(street_address="", city_name=""))))


class LocationsTest(_Base):

    GEO = {"Uberlândia": 100, "Araguari": 200}

    def setUp(self):
        super().setUp()
        p = patch("ads_mcp.tools.targeting.resolve_locations",
                  side_effect=lambda c, cid, names: [(f"geoTargetConstants/{self.GEO[n]}", n) for n in names])
        p.start()
        self.addCleanup(p.stop)

    def test_targets_exclusions_radius_and_presence_in_one_request(self):
        self.queries(_camp_t(), [_loc("geoTargetConstants/100")])
        out = json.loads(targeting.add_locations(
            customer_id=CID, campaign_id=9, locations=["Uberlândia"], exclude=["Araguari"],
            radius=[{"address": "Av. Rondon Pacheco, 1000", "city": "Uberlândia", "state": "mg", "km": 10}],
            presence_only=True))
        self.assertEqual(out["already_exist"], ["Uberlândia"])
        req = self.services["GoogleAdsService"].mutate.call_args.kwargs["request"]
        self.assertTrue(req.validate_only)
        ops = req.mutate_operations
        self.assertEqual(len(ops), 3)
        self.assertTrue(ops[0].campaign_criterion_operation.create.negative)
        prox = ops[1].campaign_criterion_operation.create.proximity
        self.assertEqual((prox.address.city_name, prox.address.province_code, prox.radius), ("Uberlândia", "MG", 10))
        self.assertEqual(ops[2].campaign_operation.update.geo_target_type_setting.positive_geo_target_type,
                         self.real.enums.PositiveGeoTargetTypeEnum.PRESENCE)
        self.assertEqual(self.log(), [])

    def test_conflict_refused_and_first_location_warns(self):
        self.queries(_camp_t(), [_loc("geoTargetConstants/100", negative=True)])
        with self.assertRaisesRegex(ToolError, "already excluded"):
            targeting.add_locations(customer_id=CID, campaign_id=9, locations=["Uberlândia"])
        self.queries(_camp_t(presence="PRESENCE"), [])
        out = json.loads(targeting.add_locations(customer_id=CID, campaign_id=9, locations=["Uberlândia"]))
        self.assertIn("só aparece nos locais listados", out["summary"])


def _dev(cid_, dev, mod=None):
    return NS(campaign_criterion=NS(criterion_id=cid_, bid_modifier=mod, device=NS(type_=_enum(dev))))


class DeviceAdjustmentsTest(_Base):

    def test_update_existing_create_missing_skip_same(self):
        self.queries(_camp_t(strategy="MANUAL_CPC"), [_dev(30000, "MOBILE"), _dev(30001, "DESKTOP", 0.8)])
        out = json.loads(targeting.set_device_bid_adjustments(
            customer_id=CID, campaign_id=9, mobile=20, desktop=-20, tablet=-100))
        self.assertEqual(out["already_in_value"], ["computador (-20%)"])
        req = self.services["CampaignCriterionService"].mutate_campaign_criteria.call_args.kwargs["request"]
        upd, new = req.operations
        self.assertEqual(upd.update.resource_name, f"customers/{CID}/campaignCriteria/9~30000")
        self.assertAlmostEqual(upd.update.bid_modifier, 1.2)
        self.assertEqual(new.create.device.type_, self.real.enums.DeviceEnum.TABLET)
        self.assertEqual(new.create.bid_modifier, 0)
        self.assertNotIn("ignora", out["summary"])

    def test_float32_value_counts_as_same(self):
        crit = self.real.get_type("CampaignCriterion")
        crit.device.type_ = self.real.enums.DeviceEnum.MOBILE
        crit.criterion_id = 30001
        crit.bid_modifier = 1.2  # volta da API como 1.2000000477
        self.queries(_camp_t(strategy="MANUAL_CPC"), [NS(campaign_criterion=crit)])
        with self.assertRaisesRegex(ToolError, "Nada a mudar"):
            targeting.set_device_bid_adjustments(customer_id=CID, campaign_id=9, mobile=20)

    def test_range_and_smart_warning(self):
        with self.assertRaisesRegex(ToolError, "-100"):
            targeting.set_device_bid_adjustments(customer_id=CID, campaign_id=9, mobile=-95)
        self.queries(_camp_t(), [])
        out = json.loads(targeting.set_device_bid_adjustments(customer_id=CID, campaign_id=9, mobile=30))
        self.assertIn("ignora ajustes de lance", out["summary"])


class AllowedEmailsTest(unittest.TestCase):

    def test_rules(self):
        self.assertTrue(access.is_allowed("x@y.com", []))
        entries = ["lucas@x.com", "@dokter.com.br"]
        self.assertTrue(access.is_allowed("Lucas@X.com", entries))
        self.assertTrue(access.is_allowed("ana@dokter.com.br", entries))
        self.assertFalse(access.is_allowed("ana@outro.com", entries))
        self.assertFalse(access.is_allowed(None, entries))

    def test_middleware_blocks_and_allows(self):
        import asyncio
        mw = access.AllowedEmailsMiddleware()

        async def nxt(ctx):
            return "ok"

        with patch.dict(os.environ, {access.ALLOWED_EMAILS_ENV_VAR: "lucas@x.com"}):
            with patch("ads_mcp.access._current_email", return_value="outro@y.com"):
                with self.assertRaisesRegex(ToolError, "Acesso negado"):
                    asyncio.run(mw.on_call_tool(None, nxt))
            with patch("ads_mcp.access._current_email", return_value="lucas@x.com"):
                self.assertEqual(asyncio.run(mw.on_call_tool(None, nxt)), "ok")
        with patch.dict(os.environ, {access.ALLOWED_EMAILS_ENV_VAR: ""}):
            self.assertEqual(asyncio.run(mw.on_call_tool(None, nxt)), "ok")


class ForecastTest(_Base):

    def test_builds_request_and_returns_totals(self):
        self.queries([NS(customer=NS(currency_code="BRL"))])
        svc = self.services["KeywordPlanIdeaService"]
        svc.generate_keyword_forecast_metrics.return_value = NS(campaign_forecast_metrics=NS(
            clicks=300.0, cost_micros=1_500_000_000, average_cpc_micros=5_000_000,
            conversions=0.0, average_cpa_micros=0))
        out = keyword_planner.forecast_campaign(
            customer_id=CID, keywords=["rinoplastia", "Rinoplastia "], daily_budget=50, max_cpc=6)
        req = svc.generate_keyword_forecast_metrics.call_args.kwargs["request"]
        mc = req.campaign.bidding_strategy.maximize_clicks_bidding_strategy
        self.assertEqual((mc.daily_target_spend_micros, mc.max_cpc_bid_ceiling_micros), (50_000_000, 6_000_000))
        self.assertEqual(len(req.campaign.ad_groups[0].keywords), 1)
        self.assertEqual(req.currency_code, "BRL")
        self.assertEqual(out["cliques_por_dia"], 10.0)
        self.assertEqual(out["custo"], "1500.00")
        self.assertIsNone(out["cpa_medio"])

    def test_strategy_rules(self):
        with self.assertRaisesRegex(ToolError, "MANUAL_CPC needs"):
            keyword_planner.forecast_campaign(customer_id=CID, keywords=["a"], daily_budget=50,
                                              bidding_strategy="MANUAL_CPC")
        with self.assertRaisesRegex(ToolError, "does not take"):
            keyword_planner.forecast_campaign(customer_id=CID, keywords=["a"], daily_budget=50,
                                              bidding_strategy="MAXIMIZE_CONVERSIONS", max_cpc=3)
        with self.assertRaisesRegex(ToolError, "between 7 and 365"):
            keyword_planner.forecast_campaign(customer_id=CID, keywords=["a"], daily_budget=50, days=3)
        self.services["KeywordPlanIdeaService"].generate_keyword_forecast_metrics.assert_not_called()


class SuggestAdGroupsTest(_Base):

    def test_groups_by_suggested_ad_group(self):
        self.queries([NS(ad_group=NS(id=7, name="Robótica"), campaign=NS(name="NOV26")),
                      NS(ad_group=NS(id=8, name="Desenho"), campaign=NS(name="NOV26"))])
        self.services["KeywordPlanIdeaService"].generate_ad_group_themes.return_value = NS(
            ad_group_keyword_suggestions=[
                NS(keyword_text="robô infantil", suggested_keyword_text="robô infantil",
                   suggested_ad_group=f"customers/{CID}/adGroups/7"),
                NS(keyword_text="pizza", suggested_keyword_text="", suggested_ad_group="")],
            unusable_ad_groups=[])
        out = keyword_planner.suggest_ad_groups(customer_id=CID, keywords=["robô infantil", "pizza"],
                                                ad_group_ids=[7, 8])
        self.assertEqual(list(out["sugestoes"].values()), [["robô infantil"]])
        self.assertEqual(out["sem_grupo"], ["pizza"])

    def test_unknown_group_refused(self):
        self.queries([])
        with self.assertRaisesRegex(ToolError, "not found"):
            keyword_planner.suggest_ad_groups(customer_id=CID, keywords=["a"], ad_group_ids=[7])


# --- Pacote 5 (07/12/2026): campanha completa e remoções ---

GROUP = {"name": "Robótica", "keywords": ["curso de robótica", "robótica infantil"],
         "headlines": H, "descriptions": D, "final_url": "https://techers.com.br", "path1": "robotica"}


class CreateCampaignTest(_Base):

    def setUp(self):
        super().setUp()
        p = patch("ads_mcp.tools.campaign_create.resolve_locations",
                  return_value=[("geoTargetConstants/1001773", "Uberlândia")])
        p.start()
        self.addCleanup(p.stop)

    def _reads(self, existing=(), budgets=(), conversions=None):
        out = ([NS(campaign=NS(id=1))] if existing else [],
               [NS(campaign_budget=NS(name=b)) for b in budgets],
               [NS(customer=NS(currency_code="BRL"))])
        return out + ((list(conversions),) if conversions is not None else ())

    def test_proposes_paused_campaign_in_one_request(self):
        self.queries(*self._reads(budgets=["Orçamento — Teste"]))
        out = json.loads(campaign_create.create_search_campaign(
            customer_id=CID, name="Teste", daily_budget=30, locations=["Uberlândia"],
            ad_groups=[GROUP], max_cpc=4, negative_keywords=["gratuito", "robótica"]))
        req = self.services["GoogleAdsService"].mutate.call_args.kwargs["request"]
        self.assertTrue(req.validate_only)
        ops = req.mutate_operations
        budget, camp = ops[0].campaign_budget_operation.create, ops[1].campaign_operation.create
        self.assertEqual(budget.name, "Orçamento — Teste (2)")
        self.assertEqual(budget.amount_micros, 30_000_000)
        self.assertEqual(camp.status, self.real.enums.CampaignStatusEnum.PAUSED)
        self.assertFalse(camp.network_settings.target_content_network)
        self.assertEqual(camp.target_spend.cpc_bid_ceiling_micros, 4_000_000)
        self.assertEqual(camp.geo_target_type_setting.positive_geo_target_type,
                         self.real.enums.PositiveGeoTargetTypeEnum.PRESENCE)
        kinds = [o._pb.WhichOneof("operation") for o in ops]
        self.assertEqual(kinds.count("ad_group_criterion_operation"), 2)
        self.assertEqual(kinds.count("ad_group_ad_operation"), 1)
        self.assertIn("PAUSADA", out["summary"])
        self.assertIn("bloqueiam curso de robótica, robótica infantil", out["summary"])
        self.assertEqual(self.log(), [])

    def test_needs_confirm_and_logs(self):
        args = dict(customer_id=CID, name="Teste", daily_budget=30, locations=["Uberlândia"], ad_groups=[GROUP])
        self.queries(*self._reads(), *self._reads())
        checksum = json.loads(campaign_create.create_search_campaign(**args))["checksum"]
        with self.assertRaisesRegex(ToolError, "confirm_apply=True"):
            campaign_create.create_search_campaign(**args, validate_only=False, checksum=checksum)
        resp = MagicMock()
        resp.mutate_operation_responses = [MagicMock(), NS(campaign_result=NS(resource_name=f"customers/{CID}/campaigns/555"))]
        self.services["GoogleAdsService"].mutate.return_value = resp
        out = campaign_create.create_search_campaign(**args, validate_only=False, checksum=checksum, confirm_apply=True)
        self.assertIn("PAUSADA (555)", out)
        self.assertEqual(self.log()[0]["depois"]["grupos"][0]["nome"], "Robótica")

    def test_refusals(self):
        self.queries(*self._reads(existing=True))
        with self.assertRaisesRegex(ToolError, "already exists"):
            campaign_create.create_search_campaign(customer_id=CID, name="Teste", daily_budget=30,
                                                   locations=["Uberlândia"], ad_groups=[GROUP])
        with self.assertRaisesRegex(ToolError, "locations"):
            campaign_create.create_search_campaign(customer_id=CID, name="T", daily_budget=30,
                                                   locations=[], ad_groups=[GROUP])
        with self.assertRaisesRegex(ToolError, "MANUAL_CPC needs"):
            campaign_create.create_search_campaign(customer_id=CID, name="T", daily_budget=30,
                                                   locations=["X"], ad_groups=[GROUP], bidding_strategy="MANUAL_CPC")

    def test_conversions_warning(self):
        self.queries(*self._reads(conversions=[]))
        out = json.loads(campaign_create.create_search_campaign(
            customer_id=CID, name="T", daily_budget=30, locations=["X"], ad_groups=[GROUP],
            bidding_strategy="MAXIMIZE_CONVERSIONS", target_cpa=40))
        self.assertIn("nenhuma ação de conversão", out["summary"])


def _agk(ag, crit, text, negative=False, status="ENABLED"):
    return NS(ad_group=NS(id=ag, name="Robótica"), campaign=NS(name="NOV26"), ad_group_criterion=NS(
        criterion_id=crit, negative=negative, status=_enum(status),
        keyword=NS(text=text, match_type=_enum("PHRASE")), cpc_bid_micros=0))


class RemoveKeywordsTest(_Base):

    def test_needs_confirm_before_reading(self):
        with self.assertRaisesRegex(ToolError, "confirm_apply=True"):
            removals.remove_ad_group_keywords(customer_id=CID, keywords=["7~1"], validate_only=False, checksum="x")
        self.services["GoogleAdsService"].search_stream.assert_not_called()

    def test_propose_and_warn_last_keyword(self):
        self.queries([_agk(7, 1, "robótica"), _agk(7, 2, "grátis", negative=True)])
        out = json.loads(removals.remove_ad_group_keywords(customer_id=CID, keywords=["7~1"]))
        req = self.services["AdGroupCriterionService"].mutate_ad_group_criteria.call_args.kwargs["request"]
        self.assertEqual(req.operations[0].remove, f"customers/{CID}/adGroupCriteria/7~1")
        self.assertIn("fica sem nenhuma palavra-chave ativa", out["summary"])
        self.assertIn("não tem desfazer", out["summary"])

    def test_missing_refused_and_apply_logs(self):
        self.queries([_agk(7, 1, "robótica")])
        with self.assertRaisesRegex(ToolError, "already removed"):
            removals.remove_ad_group_keywords(customer_id=CID, keywords=["7~9"])
        rows = [_agk(7, 1, "robótica"), _agk(7, 3, "curso")]
        self.queries(rows, rows)
        args = dict(customer_id=CID, keywords=["7~1"])
        checksum = json.loads(removals.remove_ad_group_keywords(**args))["checksum"]
        self.services["AdGroupCriterionService"].mutate_ad_group_criteria.return_value = _resp("r")
        removals.remove_ad_group_keywords(**args, validate_only=False, checksum=checksum, confirm_apply=True)
        self.assertEqual(self.log()[0]["antes"]["palavra"], "robótica")


def _ccr(crit, kind, negative=False, geo="", day=None):
    return NS(campaign=NS(name="NOV26"), campaign_criterion=NS(
        criterion_id=crit, type_=_enum(kind), negative=negative, bid_modifier=None,
        keyword=NS(text="sesi", match_type=_enum("PHRASE")),
        location=NS(geo_target_constant=geo),
        proximity=NS(radius=5.0, address=NS(street_address="Av. X", city_name="Uberlândia")),
        ad_schedule=NS(day_of_week=_enum(day or "MONDAY"), start_hour=8, start_minute=_enum("ZERO"),
                       end_hour=18, end_minute=_enum("THIRTY"))))


class RemoveCampaignCriteriaTest(_Base):

    def test_last_location_and_schedule_warnings(self):
        self.queries([_ccr(10, "LOCATION", geo="geoTargetConstants/1001590"), _ccr(11, "AD_SCHEDULE"),
                      _ccr(12, "KEYWORD", negative=True)],
                     [NS(geo_target_constant=NS(id=1001590, canonical_name="Uberlandia,Brazil"))])
        out = json.loads(removals.remove_campaign_criteria(customer_id=CID, campaign_id=9, criterion_ids=[10, 11, 12]))
        self.assertIn("aparecer em todos os lugares", out["summary"])
        self.assertIn("rodar o tempo todo", out["summary"])
        self.assertIn("Uberlandia,Brazil", out["summary"])
        self.assertIn("seg 08:00–18:30", out["summary"])

    def test_device_and_positive_keyword_refused(self):
        self.queries([_ccr(30000, "DEVICE")])
        with self.assertRaisesRegex(ToolError, "set_device_bid_adjustments"):
            removals.remove_campaign_criteria(customer_id=CID, campaign_id=9, criterion_ids=[30000])
        self.queries([_ccr(5, "KEYWORD", negative=False)])
        with self.assertRaisesRegex(ToolError, "positive keyword"):
            removals.remove_campaign_criteria(customer_id=CID, campaign_id=9, criterion_ids=[5])


def _sc(cid_, text, match="PHRASE"):
    return NS(shared_criterion=NS(criterion_id=cid_, keyword=NS(text=text, match_type=_enum(match))))


class RemoveFromListTest(_Base):

    def test_terms_and_detach_in_one_request(self):
        self.queries([_set(55, "Negativas", "NEGATIVE_KEYWORDS")],
                     [_sc(1, "gratuito"), _sc(2, "emprego")],
                     [NS(campaign=NS(id=9, name="NOV26"), campaign_shared_set=NS(status=_enum("ENABLED")))])
        out = json.loads(removals.remove_from_negative_list(
            customer_id=CID, shared_set=55, keywords=["Gratuito"], detach_campaign_ids=[9]))
        ops = self.services["GoogleAdsService"].mutate.call_args.kwargs["request"].mutate_operations
        self.assertEqual(ops[0].shared_criterion_operation.remove, f"customers/{CID}/sharedCriteria/55~1")
        self.assertEqual(ops[1].campaign_shared_set_operation.remove, f"customers/{CID}/campaignSharedSets/9~55")
        self.assertIn("A lista continua existindo", out["summary"])

    def test_term_not_in_list(self):
        self.queries([_set(55, "Negativas", "NEGATIVE_KEYWORDS")], [_sc(1, "gratuito")])
        with self.assertRaisesRegex(ToolError, "not in"):
            removals.remove_from_negative_list(customer_id=CID, shared_set=55, keywords=["sesi"])


class RemoveAssetLinksTest(_Base):

    def test_removes_every_field_type_and_lists_not_linked(self):
        self.queries([_asset(71, "SITELINK", "Aula grátis"), _asset(72, "CALLOUT", "+2500 alunos")],
                     [NS(campaign=NS(id=9, name="NOV26"), asset=NS(id=71),
                         campaign_asset=NS(field_type=_enum("SITELINK"), status=_enum("ENABLED")))])
        out = json.loads(removals.remove_asset_links(
            customer_id=CID, level="CAMPAIGN", asset_ids=[71, 72], target_ids=[9]))
        req = self.services["CampaignAssetService"].mutate_campaign_assets.call_args.kwargs["request"]
        self.assertEqual([o.remove for o in req.operations], [f"customers/{CID}/campaignAssets/9~71~SITELINK"])
        self.assertEqual(len(out["not_linked"]), 1)
        self.assertIn("continuam na conta", out["summary"])


# --- Correções do teste real de 07/12/2026 (planilha "Teste conector Google Ads — TECHERS") ---


class RealTestFixesTest(_Base):

    def _gaql(self):
        return [c.kwargs["query"] for c in self.services["GoogleAdsService"].search_stream.call_args_list]

    def test_4a_recommendation_query_selects_whole_keyword_recommendation(self):
        # A API v26 recusou "recommendation.keyword_recommendation.keyword.text" (Unrecognized fields).
        self.queries([_rec_kw("a", "SITELINK_ASSET")], [_camp_name()])
        recommendations.apply_recommendations(customer_id=CID, recommendations=["a"], allowed_types=["SITELINK_ASSET"])
        q = self._gaql()[0]
        self.assertIn("recommendation.keyword_recommendation FROM", q)
        self.assertNotIn("keyword_recommendation.keyword", q)

    def test_3b_location_removal_declares_eu_political_ads(self):
        # O Google recusou remover local de campanha sem a declaração de anúncio político da UE.
        loc = _ccr(10, "LOCATION", geo="geoTargetConstants/1001590")
        loc.campaign.contains_eu_political_advertising = _enum("UNSPECIFIED")
        other = _ccr(11, "PROXIMITY")
        self.queries([loc, other], [NS(geo_target_constant=NS(id=1001590, canonical_name="Uberlandia"))])
        out = json.loads(removals.remove_campaign_criteria(customer_id=CID, campaign_id=9, criterion_ids=[10]))
        ops = self.services["GoogleAdsService"].mutate.call_args.kwargs["request"].mutate_operations
        self.assertEqual(ops[0].campaign_criterion_operation.remove, f"customers/{CID}/campaignCriteria/9~10")
        upd = ops[1].campaign_operation
        self.assertEqual(upd.update.contains_eu_political_advertising,
                         self.real.enums.EuPoliticalAdvertisingStatusEnum.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING)
        self.assertEqual(list(upd.update_mask.paths), ["contains_eu_political_advertising"])
        self.assertIn("NÃO contém anúncio político", out["summary"])

    def test_3b_negative_removal_does_not_declare(self):
        neg = _ccr(12, "KEYWORD", negative=True)
        neg.campaign.contains_eu_political_advertising = _enum("UNSPECIFIED")
        self.queries([neg])
        removals.remove_campaign_criteria(customer_id=CID, campaign_id=9, criterion_ids=[12])
        ops = self.services["GoogleAdsService"].mutate.call_args.kwargs["request"].mutate_operations
        self.assertEqual(len(ops), 1)

    def test_3b_add_location_declares_eu_political_ads(self):
        row = _camp_t(presence="PRESENCE")
        row[0].campaign.contains_eu_political_advertising = _enum("UNSPECIFIED")
        self.queries(row, [])
        with patch("ads_mcp.tools.targeting.resolve_locations", return_value=[("geoTargetConstants/200", "Araguari")]):
            targeting.add_locations(customer_id=CID, campaign_id=9, locations=["Araguari"])
        ops = self.services["GoogleAdsService"].mutate.call_args.kwargs["request"].mutate_operations
        self.assertEqual(list(ops[-1].campaign_operation.update_mask.paths), ["contains_eu_political_advertising"])

    def test_3b_api_refusal_explained_in_portuguese(self):
        self.queries([_ccr(12, "KEYWORD", negative=True)])
        self.services["GoogleAdsService"].mutate.side_effect = ToolError(
            "Google Ads API Error: This operation is only allowed after you confirm if this "
            "campaign has European Union political ads.")
        with patch("ads_mcp.propose_and_confirm.propose_and_confirm",
                   side_effect=ToolError("Failed: ... European Union political ads.")):
            with self.assertRaisesRegex(ToolError, "não declarou se tem anúncio político"):
                removals.remove_campaign_criteria(customer_id=CID, campaign_id=9, criterion_ids=[12])

    def test_1d_every_keyword_comes_back(self):
        # O Google respondeu vazio e as duas palavras sumiram da resposta.
        self.queries([NS(ad_group=NS(id=7, name="Robótica"), campaign=NS(name="NOV26"))])
        self.services["KeywordPlanIdeaService"].generate_ad_group_themes.return_value = NS(
            ad_group_keyword_suggestions=[], unusable_ad_groups=[])
        out = keyword_planner.suggest_ad_groups(customer_id=CID, keywords=["aula de robótica", "curso de desenho"],
                                                ad_group_ids=[7])
        self.assertEqual(out["sem_grupo"], ["aula de robótica", "curso de desenho"])
        self.assertIn("não sugeriu grupo", out["aviso"])

    def test_1c_zero_forecast_is_explained(self):
        self.queries([NS(customer=NS(currency_code="BRL"))])
        self.services["KeywordPlanIdeaService"].generate_keyword_forecast_metrics.return_value = NS(
            campaign_forecast_metrics=NS(clicks=0.0, cost_micros=0, average_cpc_micros=0,
                                         conversions=0.0, average_cpa_micros=0))
        out = keyword_planner.forecast_campaign(customer_id=CID, keywords=["robótica"], daily_budget=30)
        self.assertIn("não tem volume suficiente", out["aviso"])

    def test_1a_missing_bid_is_none(self):
        self.queries([NS(customer=NS(currency_code="BRL"))])
        self.services["KeywordPlanIdeaService"].generate_keyword_ideas.return_value = [_idea("x", 10, 0, 0)]
        out = keyword_planner.generate_keyword_ideas(customer_id=CID, keywords=["x"])
        self.assertIsNone(out["ideias"][0]["lance_topo_max"])

    def test_4d_nothing_to_change_in_portuguese(self):
        self.queries(_camp_t(presence="PRESENCE"), [_loc("geoTargetConstants/100")])
        with patch("ads_mcp.tools.targeting.resolve_locations", return_value=[("geoTargetConstants/100", "Uberlândia")]):
            with self.assertRaisesRegex(ToolError, "Nada a mudar"):
                targeting.add_locations(customer_id=CID, campaign_id=9, locations=["Uberlândia"], presence_only=True)

    def test_4e_strategy_named_in_portuguese(self):
        self.queries(_camp_t(), [])
        out = json.loads(targeting.set_device_bid_adjustments(customer_id=CID, campaign_id=9, mobile=20))
        self.assertIn("usa Maximizar cliques", out["summary"])
