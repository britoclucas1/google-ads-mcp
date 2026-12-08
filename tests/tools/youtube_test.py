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

"""Tests for the Dokter fork's read-only YouTube tools (no network)."""

from datetime import datetime, timezone
import io
import json
import os
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse

from fastmcp.exceptions import ToolError

from ads_mcp.tools import youtube as yt

NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)
CHANNEL_ID = "UC" + "a" * 22


def _video(vid, views, seconds, published="2026-11-28T00:00:00Z", likes=10):
    return {
        "id": vid,
        "snippet": {
            "title": f"Vídeo {vid}",
            "channelTitle": "Canal",
            "channelId": CHANNEL_ID,
            "publishedAt": published,
            "description": "desc",
            "tags": ["a"],
            "liveBroadcastContent": "none",
        },
        "statistics": {
            "viewCount": str(views),
            "likeCount": str(likes),
            "commentCount": "0",
        },
        "contentDetails": {"duration": f"PT{seconds}S", "caption": "true"},
    }


def _channel():
    return {
        "id": CHANNEL_ID,
        "snippet": {"title": "Canal", "customUrl": "@canal"},
        "statistics": {
            "subscriberCount": "1000",
            "viewCount": "50000",
            "videoCount": "4",
            "hiddenSubscriberCount": False,
        },
        "contentDetails": {"relatedPlaylists": {"uploads": "UU" + "a" * 22}},
    }


class _Base(unittest.TestCase):

    def setUp(self):
        env = patch.dict(os.environ, {yt.API_KEY_ENV_VAR: "fake-key"})
        env.start()
        self.addCleanup(env.stop)
        now = patch.object(yt, "_now", return_value=NOW)
        now.start()
        self.addCleanup(now.stop)
        self.calls = []
        self.videos = {}
        fetch = patch.object(yt, "_fetch_json", side_effect=self._fake)
        fetch.start()
        self.addCleanup(fetch.stop)

    def _fake(self, endpoint, params):
        self.calls.append((endpoint, params))
        handler = getattr(self, "handle_" + endpoint)
        return handler(params)

    def handle_videos(self, params):
        return {
            "items": [
                self.videos[i]
                for i in params["id"].split(",")
                if i in self.videos
            ]
        }

    def handle_channels(self, params):
        return {"items": [_channel()]}


class ParsingTest(unittest.TestCase):

    def test_video_id_from_urls(self):
        vid = "dQw4w9WgXcQ"
        for value in (
            vid,
            f"https://www.youtube.com/watch?v={vid}&t=10s",
            f"youtu.be/{vid}?si=x",
            f"https://youtube.com/shorts/{vid}",
            f"https://m.youtube.com/embed/{vid}",
            f"https://www.youtube.com/live/{vid}",
        ):
            self.assertEqual(yt.parse_video_id(value), vid, value)
        with self.assertRaises(ToolError):
            yt.parse_video_id("https://example.com/watch?v=abc")

    def test_duration(self):
        self.assertEqual(yt.parse_duration("PT1H2M3S"), 3723)
        self.assertEqual(yt.parse_duration("PT45S"), 45)
        self.assertEqual(yt.parse_duration("P1DT1S"), 86401)
        self.assertIsNone(yt.parse_duration("bad"))
        self.assertEqual(yt._format_duration(3723), "1:02:03")
        self.assertEqual(yt._format_duration(65), "1:05")

    def test_channel_lookup(self):
        p = yt._channel_lookup_params
        self.assertEqual(p(CHANNEL_ID), {"id": CHANNEL_ID})
        self.assertEqual(p("@drfulano"), {"forHandle": "@drfulano"})
        self.assertEqual(p("drfulano"), {"forHandle": "@drfulano"})
        self.assertEqual(
            p("https://www.youtube.com/@drfulano/videos"),
            {"forHandle": "@drfulano"},
        )
        self.assertEqual(
            p(f"youtube.com/channel/{CHANNEL_ID}"), {"id": CHANNEL_ID}
        )
        self.assertEqual(
            p("https://www.youtube.com/user/velho"), {"forUsername": "velho"}
        )
        with self.assertRaises(ToolError):
            p("Dr. Fulano de Tal")


class HttpTest(unittest.TestCase):

    def test_missing_key_is_explained(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ToolError, "YOUTUBE_API_KEY"):
                yt._fetch_json("videos", {"id": "x"})

    def _http_error(self, reason, code=403):
        body = json.dumps(
            {"error": {"message": "m", "errors": [{"reason": reason}]}}
        ).encode()
        return urllib.error.HTTPError("url", code, "err", {}, io.BytesIO(body))

    def test_quota_error_in_portuguese(self):
        with (
            patch.dict(os.environ, {yt.API_KEY_ENV_VAR: "k"}),
            patch(
                "urllib.request.urlopen",
                side_effect=self._http_error("quotaExceeded"),
            ),
        ):
            with self.assertRaisesRegex(ToolError, "Cota diária"):
                yt._fetch_json("search", {"q": "x"})

    def test_unknown_error_keeps_message(self):
        with (
            patch.dict(os.environ, {yt.API_KEY_ENV_VAR: "k"}),
            patch(
                "urllib.request.urlopen",
                side_effect=self._http_error("weird", code=400),
            ),
        ):
            with self.assertRaisesRegex(ToolError, r"HTTP 400\): m"):
                yt._fetch_json("search", {"q": "x"})

    def test_key_and_none_params(self):
        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with (
            patch.dict(os.environ, {yt.API_KEY_ENV_VAR: "k"}),
            patch(
                "urllib.request.urlopen", return_value=_Resp(b'{"items": []}')
            ) as urlopen,
        ):
            yt._fetch_json("videos", {"id": "a", "pageToken": None})
        url = urlopen.call_args[0][0].full_url
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(query, {"id": ["a"], "key": ["k"]})


class SearchVideosTest(_Base):

    def handle_search(self, params):
        return {
            "pageInfo": {"totalResults": 1000},
            "items": [
                {"id": {"videoId": "AAAAAAAAAAA"}},
                {"id": {"videoId": "BBBBBBBBBBB"}},
            ],
        }

    def test_search_brings_statistics_in_search_order(self):
        self.videos = {
            "AAAAAAAAAAA": _video("AAAAAAAAAAA", 1000, 30),
            "BBBBBBBBBBB": _video("BBBBBBBBBBB", 5000, 600),
        }
        out = yt.search_videos(
            "rinoplastia", order="views", published_within_days=30
        )
        search_params = self.calls[0][1]
        self.assertEqual(search_params["order"], "viewCount")
        self.assertEqual(
            search_params["publishedAfter"], "2026-11-08T00:00:00Z"
        )
        self.assertEqual(search_params["regionCode"], "BR")
        self.assertEqual(
            [v["video_id"] for v in out["videos"]],
            ["AAAAAAAAAAA", "BBBBBBBBBBB"],
        )
        first = out["videos"][0]
        self.assertTrue(first["likely_short"])
        self.assertEqual(first["engagement_rate_pct"], 1.0)
        self.assertEqual(first["views_per_day"], 100.0)
        self.assertFalse(out["videos"][1]["likely_short"])
        self.assertEqual(out["quota_units_used"], 101)

    def test_bad_order_refused_without_calls(self):
        with self.assertRaises(ToolError):
            yt.search_videos("x", order="popular")
        self.assertEqual(self.calls, [])


class GetVideosTest(_Base):

    def test_full_details_and_dedupe(self):
        vid = "AAAAAAAAAAA"
        self.videos = {vid: _video(vid, 10, 30)}
        out = yt.get_videos([vid, f"https://youtu.be/{vid}", "BBBBBBBBBBB"])
        self.assertEqual(len(out), 1)
        self.assertEqual(self.calls[0][1]["id"], f"{vid},BBBBBBBBBBB")
        self.assertTrue(out[0]["has_captions"])
        self.assertEqual(out[0]["tags"], ["a"])


class ChannelTest(_Base):

    def test_get_channel(self):
        out = yt.get_channel("@canal")
        self.assertEqual(self.calls[0][1]["forHandle"], "@canal")
        self.assertEqual(out["subscribers"], 1000)
        self.assertEqual(out["url"], "https://www.youtube.com/@canal")

    def handle_playlistItems(self, params):
        ids = ["S1SSSSSSSSS", "S2SSSSSSSSS", "L1LLLLLLLLL", "L2LLLLLLLLL"]
        return {"items": [{"contentDetails": {"videoId": i}} for i in ids]}

    def test_list_channel_videos_outliers_by_format(self):
        self.videos = {
            "S1SSSSSSSSS": _video("S1SSSSSSSSS", 100, 30),
            "S2SSSSSSSSS": _video("S2SSSSSSSSS", 300, 40),
            "L1LLLLLLLLL": _video("L1LLLLLLLLL", 1000, 900),
            "L2LLLLLLLLL": _video("L2LLLLLLLLL", 3000, 1200),
        }
        out = yt.list_channel_videos("@canal", sort_by="outlier")
        ratios = {
            v["video_id"]: v["views_vs_channel_median"] for v in out["videos"]
        }
        # Shorts compared with Shorts (median 200), long with long (median 2000).
        self.assertEqual(ratios["S1SSSSSSSSS"], 0.5)
        self.assertEqual(ratios["S2SSSSSSSSS"], 1.5)
        self.assertEqual(ratios["L2LLLLLLLLL"], 1.5)
        self.assertEqual(out["scanned_videos"], 4)
        self.assertEqual(out["quota_units_used"], 3)

        shorts = yt.list_channel_videos(
            "@canal", sort_by="views", video_format="shorts"
        )
        self.assertEqual(
            [v["video_id"] for v in shorts["videos"]],
            ["S2SSSSSSSSS", "S1SSSSSSSSS"],
        )


class CommentsTest(_Base):

    def handle_commentThreads(self, params):
        page = params.get("pageToken")
        item = {
            "snippet": {
                "totalReplyCount": 1,
                "topLevelComment": {
                    "snippet": {
                        "authorDisplayName": "Ana",
                        "textOriginal": f"Dói? {page}",
                        "likeCount": 3,
                        "publishedAt": "2026-12-01T00:00:00Z",
                    }
                },
            },
            "replies": {
                "comments": [
                    {
                        "snippet": {
                            "authorDisplayName": "Dr",
                            "textOriginal": "Não",
                        }
                    }
                ]
            },
        }
        return {
            "items": [item],
            "nextPageToken": None if page else "p2",
        }

    def test_paginates_and_replies(self):
        out = yt.get_comments(
            "https://youtu.be/AAAAAAAAAAA", max_results=5, include_replies=True
        )
        self.assertEqual(len(out["comments"]), 2)
        self.assertEqual(out["quota_units_used"], 2)
        self.assertEqual(out["comments"][0]["replies"][0]["text"], "Não")
        self.assertEqual(self.calls[0][1]["part"], "snippet,replies")


class RegistrationTest(unittest.TestCase):

    def test_namespace_enabled_by_default_config(self):
        from ads_mcp.config import ToolsConfig

        self.assertTrue(ToolsConfig.load().is_namespace_enabled("youtube"))


if __name__ == "__main__":
    unittest.main()
