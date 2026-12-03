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
from ads_mcp.tools import budgets, changes, keywords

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
        with self.assertRaisesRegex(ToolError, "Nothing to add"):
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
        with self.assertRaisesRegex(ToolError, "Nothing to change"):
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
