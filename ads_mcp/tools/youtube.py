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

"""Dokter fork: read-only YouTube Data API v3 tools (public data).

Uses an API key (``YOUTUBE_API_KEY``), not the user's OAuth login, so adding
these tools does not change the connector's OAuth scopes and nobody has to log
in again. Only public data is available: search, video and channel details,
statistics and comments. Private analytics, captions and uploads to one's own
channel would need the ``youtube.readonly`` / ``yt-analytics.readonly`` OAuth
scopes.

Quota: the default project quota is 10,000 units a day. ``search.list`` costs
100 units; every other call here costs 1 unit per page.
"""

from datetime import datetime, timedelta, timezone
import json
import os
import re
import statistics
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

youtube_mcp = FastMCP("youtube")

API_KEY_ENV_VAR = "YOUTUBE_API_KEY"
_API_BASE = "https://www.googleapis.com/youtube/v3"
_TIMEOUT_SECONDS = 20
_SEARCH_COST = 100
# YouTube Shorts can be up to 3 minutes long; the API does not flag Shorts.
_SHORT_MAX_SECONDS = 180

_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)

_ERROR_MESSAGES = {
    "quotaExceeded": (
        "Cota diária da API do YouTube esgotada (10.000 unidades por dia; cada "
        "busca gasta 100). Ela volta à meia-noite do horário do Pacífico "
        "(4h ou 5h em Brasília)."
    ),
    "dailyLimitExceeded": (
        "Cota diária da API do YouTube esgotada. Ela volta à meia-noite do "
        "horário do Pacífico."
    ),
    "rateLimitExceeded": (
        "O YouTube limitou a taxa de chamadas. Tente de novo em alguns segundos."
    ),
    "keyInvalid": f"A chave {API_KEY_ENV_VAR} é inválida.",
    "API_KEY_INVALID": f"A chave {API_KEY_ENV_VAR} é inválida.",
    "accessNotConfigured": (
        "A YouTube Data API v3 não está ativada no projeto do Google Cloud da "
        f"chave {API_KEY_ENV_VAR}."
    ),
    "SERVICE_DISABLED": (
        "A YouTube Data API v3 não está ativada no projeto do Google Cloud da "
        f"chave {API_KEY_ENV_VAR}."
    ),
    "API_KEY_SERVICE_BLOCKED": (
        f"A chave {API_KEY_ENV_VAR} tem restrição de API que não inclui a "
        "YouTube Data API v3."
    ),
    "ipRefererBlocked": (
        f"A chave {API_KEY_ENV_VAR} tem restrição de IP ou site que bloqueia "
        "este servidor."
    ),
    "commentsDisabled": "Os comentários deste vídeo estão desativados.",
    "videoNotFound": "Vídeo não encontrado (removido, privado ou ID errado).",
    "channelNotFound": "Canal não encontrado.",
    "playlistNotFound": "Lista de envios do canal não encontrada.",
}


# --------------------------------------------------------------------------
# HTTP


def _api_key() -> str:
    key = os.environ.get(API_KEY_ENV_VAR, "").strip()
    if not key:
        raise ToolError(
            "YouTube não configurado neste conector: falta a variável "
            f"{API_KEY_ENV_VAR} (chave de API do Google Cloud com a YouTube "
            "Data API v3 ativada)."
        )
    return key


def _error_from_http(ex: urllib.error.HTTPError) -> ToolError:
    try:
        body = json.loads(ex.read().decode("utf-8"))
    except Exception:  # pylint: disable=broad-except
        body = {}
    error = body.get("error") or {}
    reasons = [e.get("reason", "") for e in error.get("errors") or []]
    reasons += [
        d.get("reason", "")
        for d in error.get("details") or []
        if isinstance(d, dict)
    ]
    for reason in reasons:
        if reason in _ERROR_MESSAGES:
            return ToolError(_ERROR_MESSAGES[reason])
    message = error.get("message") or str(ex)
    return ToolError(f"Erro da API do YouTube (HTTP {ex.code}): {message}")


def _fetch_json(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    """GETs ``{_API_BASE}/{endpoint}`` with the API key and returns the JSON."""
    query = {k: v for k, v in params.items() if v is not None and v != ""}
    query["key"] = _api_key()
    url = f"{_API_BASE}/{endpoint}?{urllib.parse.urlencode(query)}"
    request = urllib.request.Request(
        url, headers={"Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(
            request, timeout=_TIMEOUT_SECONDS
        ) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as ex:
        raise _error_from_http(ex) from ex
    except urllib.error.URLError as ex:
        raise ToolError(
            f"Falha de rede ao chamar o YouTube: {ex.reason}"
        ) from ex


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# Parsing

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_HANDLE_RE = re.compile(r"^@?[A-Za-z0-9._\-À-ɏ]{3,100}$")
_DURATION_RE = re.compile(
    r"^P(?:(?P<d>\d+)D)?(?:T(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+)S)?)?$"
)


def parse_video_id(value: str) -> str:
    """Accepts a video ID or any common YouTube video URL."""
    text = (value or "").strip()
    if _VIDEO_ID_RE.match(text):
        return text
    if "://" not in text and ("youtu" in text or "/" in text):
        text = "https://" + text
    parsed = urllib.parse.urlparse(text)
    host = (parsed.hostname or "").lower()
    candidate = ""
    if host.endswith("youtu.be"):
        candidate = parsed.path.strip("/").split("/")[0]
    elif "youtube" in host:
        qs = urllib.parse.parse_qs(parsed.query)
        if qs.get("v"):
            candidate = qs["v"][0]
        else:
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
                candidate = parts[1]
    if _VIDEO_ID_RE.match(candidate):
        return candidate
    raise ToolError(f"Não reconheci um vídeo do YouTube em '{value}'.")


def parse_duration(iso: str | None) -> int | None:
    """Converts an ISO 8601 duration (PT1H2M3S) to seconds."""
    if not iso:
        return None
    match = _DURATION_RE.match(iso)
    if not match:
        return None
    parts = {k: int(v) if v else 0 for k, v in match.groupdict().items()}
    return parts["d"] * 86400 + parts["h"] * 3600 + parts["m"] * 60 + parts["s"]


def _format_duration(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _channel_lookup_params(value: str) -> dict[str, str]:
    """Returns the channels.list filter for a channel ID, @handle or URL."""
    text = (value or "").strip()
    if _CHANNEL_ID_RE.match(text):
        return {"id": text}
    if "youtube.com" in text or "youtu.be" in text:
        if "://" not in text:
            text = "https://" + text
        parts = [p for p in urllib.parse.urlparse(text).path.split("/") if p]
        if parts:
            first = urllib.parse.unquote(parts[0])
            if first == "channel" and len(parts) > 1:
                if _CHANNEL_ID_RE.match(parts[1]):
                    return {"id": parts[1]}
            elif first == "user" and len(parts) > 1:
                return {"forUsername": parts[1]}
            elif first.startswith("@"):
                return {"forHandle": first}
            elif first == "c" and len(parts) > 1:
                # Legacy custom URLs (/c/name) usually match the handle.
                return {"forHandle": "@" + parts[1]}
        raise ToolError(
            f"Não reconheci um canal do YouTube em '{value}'. Use o ID (UC...), "
            "o @handle ou youtube_search_channels."
        )
    if _HANDLE_RE.match(text):
        return {"forHandle": text if text.startswith("@") else "@" + text}
    raise ToolError(
        f"Não reconheci um canal em '{value}'. Use o ID (UC...), o @handle, a "
        "URL do canal ou youtube_search_channels para procurar pelo nome."
    )


# --------------------------------------------------------------------------
# Formatting


def _video_record(item: dict[str, Any], full: bool = False) -> dict[str, Any]:
    snippet = item.get("snippet") or {}
    stats = item.get("statistics") or {}
    details = item.get("contentDetails") or {}
    video_id = item.get("id")
    seconds = parse_duration(details.get("duration"))
    views = _int(stats.get("viewCount"))
    likes = _int(stats.get("likeCount"))
    comments = _int(stats.get("commentCount"))
    published = _parse_time(snippet.get("publishedAt"))

    record: dict[str, Any] = {
        "video_id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "title": snippet.get("title"),
        "channel_title": snippet.get("channelTitle"),
        "channel_id": snippet.get("channelId"),
        "published_at": snippet.get("publishedAt"),
        "duration": _format_duration(seconds),
        "duration_seconds": seconds,
        "likely_short": seconds is not None and seconds <= _SHORT_MAX_SECONDS,
        "views": views,
        "likes": likes,
        "comments": comments,
    }
    if views:
        record["engagement_rate_pct"] = round(
            100 * ((likes or 0) + (comments or 0)) / views, 2
        )
        if published:
            days = max((_now() - published).total_seconds() / 86400, 1)
            record["views_per_day"] = round(views / days, 1)
    if snippet.get("liveBroadcastContent") not in (None, "none"):
        record["live"] = snippet.get("liveBroadcastContent")
    if full:
        thumbs = snippet.get("thumbnails") or {}
        best = next(
            (
                thumbs[k]["url"]
                for k in ("maxres", "standard", "high", "medium", "default")
                if k in thumbs
            ),
            None,
        )
        record.update(
            {
                "description": snippet.get("description"),
                "tags": snippet.get("tags") or [],
                "category_id": snippet.get("categoryId"),
                "language": snippet.get("defaultAudioLanguage")
                or snippet.get("defaultLanguage"),
                "has_captions": details.get("caption") == "true",
                "definition": details.get("definition"),
                "thumbnail_url": best,
            }
        )
    return record


def _channel_record(item: dict[str, Any]) -> dict[str, Any]:
    snippet = item.get("snippet") or {}
    stats = item.get("statistics") or {}
    handle = snippet.get("customUrl")
    channel_id = item.get("id")
    return {
        "channel_id": channel_id,
        "title": snippet.get("title"),
        "handle": handle,
        "url": (
            f"https://www.youtube.com/{handle}"
            if handle
            else f"https://www.youtube.com/channel/{channel_id}"
        ),
        "description": snippet.get("description"),
        "country": snippet.get("country"),
        "created_at": snippet.get("publishedAt"),
        "subscribers": (
            None
            if stats.get("hiddenSubscriberCount")
            else _int(stats.get("subscriberCount"))
        ),
        "total_views": _int(stats.get("viewCount")),
        "video_count": _int(stats.get("videoCount")),
    }


# --------------------------------------------------------------------------
# API helpers


def _videos_by_ids(ids: list[str], full: bool = False) -> list[dict[str, Any]]:
    """videos.list in batches of 50, in the order given (1 unit per batch)."""
    found: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), 50):
        batch = ids[start : start + 50]
        data = _fetch_json(
            "videos",
            {
                "part": "snippet,statistics,contentDetails",
                "id": ",".join(batch),
                "maxResults": 50,
            },
        )
        for item in data.get("items") or []:
            found[item["id"]] = _video_record(item, full=full)
    return [found[i] for i in ids if i in found]


def _get_channel_item(channel: str) -> dict[str, Any]:
    params = _channel_lookup_params(channel)
    data = _fetch_json(
        "channels",
        {"part": "snippet,statistics,contentDetails", **params},
    )
    items = data.get("items") or []
    if not items:
        raise ToolError(
            f"Canal '{channel}' não encontrado. Confira o @handle ou use "
            "youtube_search_channels para procurar pelo nome."
        )
    return items[0]


def _clamp(value: int, low: int, high: int) -> int:
    return min(max(int(value), low), high)


# --------------------------------------------------------------------------
# Tools


@youtube_mcp.tool(annotations=_READ_ONLY)
def search_videos(
    query: str,
    max_results: int = 10,
    order: str = "relevance",
    published_within_days: int | None = None,
    duration: str = "any",
    channel: str | None = None,
    region_code: str = "BR",
    language: str = "pt",
) -> dict[str, Any]:
    """Searches public YouTube videos and returns them with views, likes and comments.

    Costs 101 quota units (the project has 10,000 a day): prefer
    youtube_list_channel_videos when the channel is already known (a few units).

    Each video has title, channel, publish date, duration, `likely_short` (the API
    does not flag Shorts; up to 3 minutes counts as likely), views, likes,
    comments, `engagement_rate_pct` ((likes + comments) / views) and
    `views_per_day` since publishing.

    Args:
        query: Search terms, e.g. "harmonização facial antes e depois".
        max_results: How many videos (1–50, default 10).
        order: relevance (default), date, viewCount or rating.
        published_within_days: Only videos published in the last N days.
        duration: any (default), short (< 4 min), medium (4–20 min) or long (> 20 min).
        channel: Optional channel (ID UC..., @handle or URL) to search within.
        region_code: Country for results (ISO 3166-1, default BR).
        language: Preferred language for relevance (ISO 639-1, default pt).
    """
    if not (query or "").strip():
        raise ToolError("Informe o termo de busca em 'query'.")
    order_map = {
        "relevance": "relevance",
        "date": "date",
        "viewcount": "viewCount",
        "views": "viewCount",
        "rating": "rating",
    }
    api_order = order_map.get(str(order).lower().replace("_", ""))
    if not api_order:
        raise ToolError(
            "'order' deve ser relevance, date, viewCount ou rating."
        )
    duration = str(duration or "any").lower()
    if duration not in ("any", "short", "medium", "long"):
        raise ToolError("'duration' deve ser any, short, medium ou long.")

    params: dict[str, Any] = {
        "part": "snippet",
        "type": "video",
        "q": query.strip(),
        "maxResults": _clamp(max_results, 1, 50),
        "order": api_order,
        "regionCode": (region_code or "").upper() or None,
        "relevanceLanguage": language or None,
        "videoDuration": duration,
    }
    units = _SEARCH_COST
    if published_within_days:
        after = _now() - timedelta(days=_clamp(published_within_days, 1, 36500))
        params["publishedAfter"] = after.strftime("%Y-%m-%dT%H:%M:%SZ")
    if channel:
        params["channelId"] = _get_channel_item(channel)["id"]
        units += 1

    data = _fetch_json("search", params)
    ids = [
        (item.get("id") or {}).get("videoId")
        for item in data.get("items") or []
    ]
    ids = [i for i in ids if i]
    videos = _videos_by_ids(ids) if ids else []
    if ids:
        units += 1
    return {
        "query": query.strip(),
        "order": api_order,
        "total_results_estimate": (data.get("pageInfo") or {}).get(
            "totalResults"
        ),
        "videos": videos,
        "quota_units_used": units,
    }


@youtube_mcp.tool(annotations=_READ_ONLY)
def get_videos(videos: list[str]) -> list[dict[str, Any]]:
    """Returns full details of YouTube videos: statistics, description, tags and more.

    Besides the numbers (views, likes, comments, engagement, views per day,
    duration), it brings the description, tags, category, language, whether the
    video has captions and the thumbnail URL. 1 quota unit per 50 videos.
    Videos that are private or removed are left out.

    Args:
        videos: Video IDs or URLs (watch, youtu.be, shorts, embed, live); up to 200.
    """
    if not videos:
        raise ToolError("Informe ao menos um vídeo em 'videos'.")
    if len(videos) > 200:
        raise ToolError("No máximo 200 vídeos por chamada.")
    ids = list(dict.fromkeys(parse_video_id(v) for v in videos))
    return _videos_by_ids(ids, full=True)


@youtube_mcp.tool(annotations=_READ_ONLY)
def search_channels(
    query: str,
    max_results: int = 5,
    region_code: str = "BR",
) -> list[dict[str, Any]]:
    """Searches YouTube channels by name or topic and returns their statistics.

    Costs 101 quota units. When the @handle is known, use youtube_get_channel
    instead (1 unit). Each channel has ID, title, @handle, URL, description,
    country, creation date, subscribers (None when hidden), total views and
    video count.

    Args:
        query: Name or topic, e.g. "Dr. Fulano cirurgião plástico".
        max_results: How many channels (1–25, default 5).
        region_code: Country for results (ISO 3166-1, default BR).
    """
    if not (query or "").strip():
        raise ToolError("Informe o nome ou tema em 'query'.")
    data = _fetch_json(
        "search",
        {
            "part": "snippet",
            "type": "channel",
            "q": query.strip(),
            "maxResults": _clamp(max_results, 1, 25),
            "regionCode": (region_code or "").upper() or None,
        },
    )
    ids = [
        (item.get("id") or {}).get("channelId")
        for item in data.get("items") or []
    ]
    ids = [i for i in ids if i]
    if not ids:
        return []
    channels = _fetch_json(
        "channels", {"part": "snippet,statistics", "id": ",".join(ids)}
    )
    by_id = {c["id"]: _channel_record(c) for c in channels.get("items") or []}
    return [by_id[i] for i in ids if i in by_id]


@youtube_mcp.tool(annotations=_READ_ONLY)
def get_channel(channel: str) -> dict[str, Any]:
    """Returns a YouTube channel's public details and statistics (1 quota unit).

    ID, title, @handle, URL, description, country, creation date, subscribers
    (None when the channel hides it; YouTube rounds it to 3 significant digits),
    total views and video count.

    Args:
        channel: Channel ID (UC...), @handle, or channel URL
            (youtube.com/@handle, /channel/UC..., /user/name, /c/name).
    """
    return _channel_record(_get_channel_item(channel))


@youtube_mcp.tool(annotations=_READ_ONLY)
def list_channel_videos(
    channel: str,
    max_results: int = 25,
    scan: int = 50,
    sort_by: str = "date",
    video_format: str = "all",
) -> dict[str, Any]:
    """Lists a channel's videos with statistics and how each compares to the channel.

    Reads the channel's latest `scan` uploads (1 quota unit per 50, plus 1 per 50
    for statistics; much cheaper than search), filters and sorts them, and
    returns the first `max_results`. Each video has
    `views_vs_channel_median`: its views divided by the median views of the
    scanned videos of the same format, which points out the channel's outliers
    (above 2 = did much better than usual).

    The API has no "all-time most viewed" listing: sort_by=views sorts only the
    scanned window. Raise `scan` (up to 500) to look further back.

    Args:
        channel: Channel ID (UC...), @handle or channel URL.
        max_results: How many videos to return (1–200, default 25).
        scan: How many of the latest uploads to read (1–500, default 50).
        sort_by: date (newest first, default), views, views_per_day, engagement
            or outlier (views_vs_channel_median).
        video_format: all (default), shorts (≤ 3 min) or long (> 3 min).
    """
    sort_keys = {
        "date": "published_at",
        "views": "views",
        "views_per_day": "views_per_day",
        "engagement": "engagement_rate_pct",
        "outlier": "views_vs_channel_median",
    }
    sort_by = str(sort_by or "date").lower()
    if sort_by not in sort_keys:
        raise ToolError(
            "'sort_by' deve ser date, views, views_per_day, engagement ou outlier."
        )
    video_format = str(video_format or "all").lower()
    if video_format not in ("all", "shorts", "long"):
        raise ToolError("'video_format' deve ser all, shorts ou long.")
    max_results = _clamp(max_results, 1, 200)
    scan = max(_clamp(scan, 1, 500), max_results)
    scan = min(scan, 500)

    channel_item = _get_channel_item(channel)
    units = 1
    uploads = (
        (channel_item.get("contentDetails") or {}).get("relatedPlaylists") or {}
    ).get("uploads")
    if not uploads:
        raise ToolError("Este canal não tem lista de envios pública.")

    ids: list[str] = []
    page_token = None
    while len(ids) < scan:
        data = _fetch_json(
            "playlistItems",
            {
                "part": "contentDetails",
                "playlistId": uploads,
                "maxResults": 50,
                "pageToken": page_token,
            },
        )
        units += 1
        for item in data.get("items") or []:
            vid = (item.get("contentDetails") or {}).get("videoId")
            if vid:
                ids.append(vid)
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    ids = list(dict.fromkeys(ids))[:scan]
    units += -(-len(ids) // 50)
    videos = _videos_by_ids(ids)

    # Medians per format, so Shorts are not compared with long videos.
    for is_short in (True, False):
        group = [v for v in videos if v["likely_short"] is is_short]
        views = [v["views"] for v in group if v["views"] is not None]
        median = statistics.median(views) if views else 0
        for v in group:
            v["views_vs_channel_median"] = (
                round(v["views"] / median, 2)
                if median and v["views"] is not None
                else None
            )

    if video_format == "shorts":
        videos = [v for v in videos if v["likely_short"]]
    elif video_format == "long":
        videos = [v for v in videos if not v["likely_short"]]

    key = sort_keys[sort_by]
    videos.sort(
        key=lambda v: (v.get(key) is not None, v.get(key) or 0), reverse=True
    )

    all_views = [v["views"] for v in videos if v["views"] is not None]
    return {
        "channel": _channel_record(channel_item),
        "scanned_videos": len(ids),
        "matching_videos": len(videos),
        "median_views": statistics.median(all_views) if all_views else None,
        "sort_by": sort_by,
        "videos": videos[:max_results],
        "quota_units_used": units,
    }


@youtube_mcp.tool(annotations=_READ_ONLY)
def get_comments(
    video: str,
    max_results: int = 50,
    order: str = "relevance",
    search_terms: str | None = None,
    include_replies: bool = False,
) -> dict[str, Any]:
    """Reads the public comments of a YouTube video (1 quota unit per 100).

    Each comment has author, text, likes, date and reply count. Useful to find
    the audience's questions, objections and words for new content.

    Args:
        video: Video ID or URL.
        max_results: How many top-level comments (1–500, default 50).
        order: relevance (default, most relevant first) or time (newest first).
        search_terms: Only comments containing these words.
        include_replies: Also bring the replies YouTube returns with each comment
            (up to 5 per comment).
    """
    video_id = parse_video_id(video)
    order = str(order or "relevance").lower()
    if order not in ("relevance", "time"):
        raise ToolError("'order' deve ser relevance ou time.")
    max_results = _clamp(max_results, 1, 500)

    comments: list[dict[str, Any]] = []
    page_token = None
    units = 0
    while len(comments) < max_results:
        data = _fetch_json(
            "commentThreads",
            {
                "part": "snippet,replies" if include_replies else "snippet",
                "videoId": video_id,
                "maxResults": min(100, max_results - len(comments)),
                "order": order,
                "searchTerms": search_terms,
                "textFormat": "plainText",
                "pageToken": page_token,
            },
        )
        units += 1
        for thread in data.get("items") or []:
            snippet = thread.get("snippet") or {}
            top = (snippet.get("topLevelComment") or {}).get("snippet") or {}
            entry: dict[str, Any] = {
                "author": top.get("authorDisplayName"),
                "text": top.get("textOriginal") or top.get("textDisplay"),
                "likes": _int(top.get("likeCount")),
                "published_at": top.get("publishedAt"),
                "reply_count": _int(snippet.get("totalReplyCount")),
            }
            if include_replies:
                entry["replies"] = [
                    {
                        "author": (r.get("snippet") or {}).get(
                            "authorDisplayName"
                        ),
                        "text": (r.get("snippet") or {}).get("textOriginal")
                        or (r.get("snippet") or {}).get("textDisplay"),
                        "likes": _int(
                            (r.get("snippet") or {}).get("likeCount")
                        ),
                        "published_at": (r.get("snippet") or {}).get(
                            "publishedAt"
                        ),
                    }
                    for r in (thread.get("replies") or {}).get("comments") or []
                ]
            comments.append(entry)
        page_token = data.get("nextPageToken")
        if not page_token:
            break

    return {
        "video_id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "order": order,
        "comments": comments[:max_results],
        "quota_units_used": units,
    }
