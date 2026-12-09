# -*- coding: utf-8 -*-
"""
FastAPI バックエンドエントリポイント

フロントエンドからの自然文質問と位置情報を受け取り、
LLM とジオコーディングを使って建物を特定し、案内回答を返す。
"""

import difflib
import json
import math
import os
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Optional
from urllib.parse import urlparse

import requests
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

sys.path.insert(0, os.path.dirname(__file__))

from feature_tags import collect_search_tags, is_high_building
from llm_qa import (
    AUDIO_DIR,
    answer_question,
    ask_llm,
    blob_storage_enabled,
    get_audio_from_blob,
    get_llm_info,
    text_to_speech,
)
from searchsynonyms_mapfeatures_v2 import analyze_and_search
from transcribe import TranscriptionError, transcribe_bytes

# ==============================================================================
# 外部 API 共通設定
# ==============================================================================

# OSM (Nominatim / Overpass) は連絡先付き User-Agent を要求する。
# example.com を含む UA は 403/406 で拒否されるため、実アドレスを既定にする。
HTTP_USER_AGENT = os.getenv(
    "OSM_USER_AGENT",
    "gps-buildings-info/0.1 (yamayama.sc.1514@gmail.com)",
)
OSM_HEADERS = {"User-Agent": HTTP_USER_AGENT, "Accept": "application/json"}

app = FastAPI(title="屋外ナビアシスタント API", version="0.1.5")

# CORS: 開発中はフロントエンド開発サーバーからのリクエストを許可
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def log_llm_config():
    """選択中の LLM 設定を起動ログに出す（API キーは出さない）。"""
    info = get_llm_info()
    print(
        "[LLM] provider={provider} model={model} base_url={base_url} "
        "web_search={web_search}".format(**info),
        file=sys.stderr,
    )

    requested = (os.getenv("LLM_PROVIDER") or "auto").strip().lower()
    if requested in ("openai", "gemini") and info["provider"] != requested:
        print(
            f"[LLM warning] LLM_PROVIDER={requested} ですが、"
            "必要な API キーが設定されていません",
            file=sys.stderr,
        )


# ==============================================================================
# リクエスト・レスポンスモデル
# ==============================================================================

class AnalyzeRequest(BaseModel):
    text: str = Field(..., description="解析する自然文")
    method: str = Field("difflib", description="類似度手法 (difflib / word2vec)")
    top_k: int = Field(10, description="返す上位件数")


class AskRequest(BaseModel):
    question: str = Field(..., description="ユーザーの質問文")
    latitude: Optional[float] = Field(None, description="現在地の緯度")
    longitude: Optional[float] = Field(None, description="現在地の経度")
    facing: Optional[str] = Field(None, description="向いている方角")
    generate_audio: bool = Field(False, description="回答音声を生成するか")
    skip_llm: bool = Field(
        False,
        description="LLM 呼び出しを省略し、特定結果から回答文を組み立てる（判定テスト用）",
    )


def build_answer_without_llm(geolocate_result: dict) -> dict:
    """
    LLM を呼ばずに回答文を組み立てる。

    ランドマーク判定テストは found_target で採点するため、再実行時に
    LLM の API 料金をかけないためのモードで使う。回答文は特定結果を
    そのまま述べるだけにし、生成 AI の文章は使わない。
    """
    ambiguity = (geolocate_result or {}).get("ambiguity") or {}
    if ambiguity.get("is_ambiguous"):
        names = [
            candidate.get("name")
            for candidate in ambiguity.get("candidates") or []
            if candidate.get("name")
        ]
        if names:
            return {
                "answer": "候補は " + "、".join(names[:3]) + " です。",
                "audio_path": None,
            }

    found_target = (geolocate_result or {}).get("found_target") or {}
    name = found_target.get("name")
    if name:
        return {"answer": f"{name} です。", "audio_path": None}
    return {"answer": "対象を特定できませんでした。", "audio_path": None}


class AnalyzeResponse(BaseModel):
    input_text: str
    analysis: dict
    method: str
    top_results: list


def _is_remote_audio(audio_path: str) -> bool:
    """Vercel Blob などの絶対 URL かどうか。"""
    return audio_path.startswith(("http://", "https://"))


def _to_audio_url(audio_path: Optional[str]) -> Optional[str]:
    """
    音声の出力先を、フロントエンドから再生できる URL に変換する。

    Vercel Blob 保存時は、private ストアでも再生できるよう
    バックエンドの `/api/audio/{filename}` 経由の URL を返す。
    ローカル保存時も同じパスを使う。
    """
    if not audio_path:
        return None
    if _is_remote_audio(audio_path):
        if not blob_storage_enabled():
            return audio_path
        filename = os.path.basename(urlparse(audio_path).path)
        return f"/api/audio/{filename}"
    return f"/api/audio/{os.path.basename(audio_path)}"


class AskResponse(BaseModel):
    question: str
    answer: str
    audio_path: Optional[str]
    analysis: dict
    found_target: Optional[dict]
    ambiguity: Optional[dict] = None
    search_tags: list = Field(default_factory=list)
    top_results: list = Field(default_factory=list)
    overpass: Optional[dict] = None


class LlmInfoResponse(BaseModel):
    provider: Optional[str]
    model: Optional[str]
    base_url: Optional[str]
    web_search: bool


# ==============================================================================
# ジオコーディング・建物検索補助関数
# ==============================================================================

EARTH_RADIUS_M = 6371000

# Nominatim の全国検索（bounded=0）で、現在地からこれ以上離れた候補は採用しない
NOMINATIM_MAX_DISTANCE_M = 50000


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """2点間の距離（メートル）を返す。"""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return EARTH_RADIUS_M * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def calculate_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """点1から点2への方角（度数、北=0, 東=90）を返す。"""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)
    x = math.sin(dlambda) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    bearing = math.degrees(math.atan2(x, y))
    return (bearing + 360) % 360


def vector_to_cardinal(bearing: float) -> str:
    """方角を8方位の日本語表現に変換する。"""
    directions = ["北", "北東", "東", "南東", "南", "南西", "西", "北西"]
    idx = round(bearing / 45) % 8
    return directions[idx]


def _closest_nominatim_result(results, lat, lon, max_distance_m):
    """Nominatim の結果から、現在地に最も近い 1 件を返す（遠すぎるものは除外）。"""
    best = None
    best_distance = None
    for item in results or []:
        try:
            item_lat = float(item.get("lat"))
            item_lon = float(item.get("lon"))
        except (TypeError, ValueError):
            continue
        distance = haversine(lat, lon, item_lat, item_lon)
        if distance > max_distance_m:
            continue
        if best_distance is None or distance < best_distance:
            best = item
            best_distance = distance
    return best


def nominatim_search(query: str, lat: Optional[float] = None, lon: Optional[float] = None) -> Optional[dict]:
    """
    Nominatim で施設・地名を検索する。

    現在地が与えられた場合は、まず viewbox 内（bounded=1）を検索し、
    0件なら viewbox 優先（bounded=0）で再試行する。
    bounded=0 は全国・海外の結果も返すため、現在地から遠すぎる候補は捨てて
    周辺の Overpass 検索に委ねる。
    """
    url = "https://nominatim.openstreetmap.org/search"
    base_params = {
        "q": query,
        "format": "json",
        "limit": "5",
        "addressdetails": "1",
        "accept-language": "ja",
    }

    attempts = [(None, None)]
    if lat is not None and lon is not None:
        delta = 0.05
        viewbox = f"{lon - delta},{lat + delta},{lon + delta},{lat - delta}"
        # 1回目: 近傍に限定 / 2回目: 近傍を優先しつつ全国も許容
        attempts = [("1", viewbox), ("0", viewbox)]

    for index, (bounded, viewbox) in enumerate(attempts):
        params = dict(base_params)
        if viewbox:
            params["viewbox"] = viewbox
            params["bounded"] = bounded
        if index > 0:
            # Nominatim の利用規約（1 req/秒）に合わせて待機する
            time.sleep(1.0)

        try:
            resp = requests.get(url, params=params, headers=OSM_HEADERS, timeout=10)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"[Nominatim error] bounded={bounded} {e}", file=sys.stderr)
            continue

        if not data:
            continue

        if lat is not None and lon is not None:
            result = _closest_nominatim_result(
                data, lat, lon, NOMINATIM_MAX_DISTANCE_M
            )
            if result is not None:
                return result
            continue

        return data[0]

    return None


# ==============================================================================
# Overpass API による周辺 POI 検索・候補ランキング
# ==============================================================================

def _env_list(name: str, default: str) -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


OVERPASS_ENDPOINTS = _env_list(
    "OVERPASS_ENDPOINTS",
    "https://overpass-api.de/api/interpreter,"
    "https://overpass.kumi.systems/api/interpreter",
) or ["https://overpass-api.de/api/interpreter"]
# 後方互換（既存コード・テストからの参照用）
OVERPASS_URL = OVERPASS_ENDPOINTS[0]
OVERPASS_RADIUS_M = 500
# 公開 Overpass は負荷時にキュー待ちが長い。実測（2026-12-08、半径500m・
# 最大4タグ、overpass-api.de）では処理されたクエリが 40〜53 秒かかった。
# 25 秒では必ず打ち切られるため、最大値に余裕をみて 90 秒を既定にする。
# ローカル Overpass を使う場合は環境変数で短くしてよい。
OVERPASS_TIMEOUT_SEC = int(os.getenv("OVERPASS_TIMEOUT_SEC", "90"))
# Overpass QL 側の timeout は HTTP より少し短くして、サーバ側で打ち切らせる
OVERPASS_QUERY_TIMEOUT = max(5, OVERPASS_TIMEOUT_SEC - 5)
# 同一地点・同一タグの結果を短時間キャッシュする（秒）
OVERPASS_CACHE_TTL_SEC = float(os.getenv("OVERPASS_CACHE_TTL_SEC", "60"))

# Vercel などのサーバーレス環境では公開 Overpass が 502 / read timeout に
# なりやすい（実測: overpass-api.de 502、kumi.systems 25秒タイムアウト）。
# その場合の代替データ源として OSM の map API（bbox 内の生データ）を使う。
OSM_API_URL = os.getenv("OSM_API_URL", "https://api.openstreetmap.org").rstrip("/")
OSM_API_TIMEOUT_SEC = int(os.getenv("OSM_API_TIMEOUT_SEC", "20"))
OSM_API_FALLBACK = os.getenv("OSM_API_FALLBACK", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
# Vercel 上では公開 Overpass より OSM API の方が到達性が高いため、
# 自動的に OSM API を先に試す。ローカルでは従来どおり Overpass を使う。
OSM_API_FIRST = os.getenv(
    "OSM_API_FIRST", "1" if os.getenv("VERCEL") else "0"
).strip().lower() in ("1", "true", "yes", "on")

_OVERPASS_CACHE: dict = {}
_OVERPASS_PREFERRED_ENDPOINT = 0

# 候補の osm_class として優先的に使う OSM キー
OSM_CLASS_KEYS = (
    "amenity", "shop", "tourism", "building", "man_made", "leisure",
    "office", "historic", "highway", "railway",
)

# 8方位（北から時計回り）
CARDINAL_ORDER = ["north", "northeast", "east", "southeast",
                  "south", "southwest", "west", "northwest"]

# Nominatim に投げても一般的すぎて誤爆するクラス語。
# これらは Overpass のタグ検索に任せる。
GENERIC_FEATURE_KEYWORDS = {
    "建物", "施設", "駅", "ホテル", "旅館", "博物館", "美術館", "記念館",
    "神社", "寺院", "教会", "城", "塔", "空港", "公園", "国立公園", "山", "橋",
    "競技場", "ドーム", "スタジアム", "球場", "アリーナ", "体育館", "武道館",
    "スポーツ施設", "観光名所", "観光地", "観光スポット", "カフェ",
    "レストラン", "コンビニ", "病院", "学校", "大学", "店", "お店",
    "商業施設", "宗教施設", "図書館", "公共施設",
}

# クラス語だけの質問に対する専用の検索タグ。
# mapfeatures.csv の類似度検索では「建物」が historic=building、
# 「商業施設」が landuse=commercial のような対象外タグになりやすいため、
# クラスごとに Overpass へ渡すタグを明示する。
GENERIC_BUILDING_SEARCH_TAGS = ["building=yes"]
GENERIC_RETAIL_SEARCH_TAGS = [
    "building=retail",
    "shop=mall",
    "building=commercial",
    "building=yes",
]
GENERIC_WORSHIP_SEARCH_TAGS = [
    "amenity=place_of_worship",
    "building=shrine",
    "building=temple",
    "building=church",
]
# 学校は `amenity=school` の POI が無い地点でも `building=school` が付く。
# 建物ポリゴンを拾えるよう building を先に置く。
GENERIC_SCHOOL_SEARCH_TAGS = ["building=school", "amenity=school"]
GENERIC_UNIVERSITY_SEARCH_TAGS = ["amenity=university", "building=university"]
GENERIC_HOSPITAL_SEARCH_TAGS = ["amenity=hospital", "building=hospital"]
GENERIC_LIBRARY_SEARCH_TAGS = ["amenity=library", "building=library"]
# `building=public` は日本の公共建築で使われる。
GENERIC_PUBLIC_SEARCH_TAGS = ["building=public", "amenity=community_centre"]
# 山は peak と volcano の両方がある（浅間山は natural=peak、桜島は volcano）。
GENERIC_MOUNTAIN_SEARCH_TAGS = ["natural=peak", "natural=volcano"]
# 国立公園は relation の boundary=national_park で登録されることが多い。
# leisure=park だけでは国立公園が拾えない。
GENERIC_PARK_SEARCH_TAGS = ["leisure=park", "boundary=national_park"]
# 現在地を包含するエリアを is_in で探すときのタグ。
# around 検索の外周距離では巨大な公園を拾えないため、包含検索だけ
# boundary=protected_area も対象にする（富士箱根伊豆国立公園など）。
CONTAINMENT_SEARCH_TAGS = {
    "公園": [
        "boundary=national_park",
        "boundary=protected_area",
        "leisure=park",
        "leisure=nature_reserve",
    ],
    "国立公園": [
        "boundary=national_park",
        "boundary=protected_area",
        "leisure=park",
        "leisure=nature_reserve",
    ],
}
# 橋は man_made=bridge が本体。bridge=yes は道路wayにも付くため使わない。
GENERIC_BRIDGE_SEARCH_TAGS = ["man_made=bridge"]
# 城は historic=castle が本体。五稜郭のような要塞は historic=fort を名乗る。
GENERIC_CASTLE_SEARCH_TAGS = ["historic=castle", "historic=fort", "building=castle", "tourism=attraction"]
# 塔は building=tower のほか、通信用の communications_tower も含める。
GENERIC_TOWER_SEARCH_TAGS = [
    "man_made=tower",
    "building=tower",
    "historic=tower",
    "man_made=communications_tower",
]
GENERIC_MUSEUM_SEARCH_TAGS = ["tourism=museum", "building=museum", "tourism=attraction"]
# ドーム・競技場は building=stadium で描かれることが多い
# （例: サンドーム福井）。leisure=stadium だけでは 0 件になる。
GENERIC_STADIUM_SEARCH_TAGS = [
    "leisure=stadium",
    "building=stadium",
    "leisure=sports_centre",
    "building=sports_centre",
    "leisure=sports_hall",
    "building=sports_hall",
]
GENERIC_ATTRACTION_SEARCH_TAGS = ["tourism=attraction", "tourism=theme_park"]
# 観光名所は「最も近い attraction」が正解であることが多い。
# 著名候補を優先すると、近くの対象より遠くのテーマパークを選んでしまうため、
# これらのクラス語では知名度フィルタを掛けない（実測: 千葉周作修行之地、
# アーチェリー、心斎橋筋商店街が遠方の Wikidata 付き候補に負けた）。
NOTABILITY_FILTER_EXCLUDED_KEYWORDS = {"観光名所", "観光地", "観光スポット"}
GENERIC_MONUMENT_SEARCH_TAGS = ["historic=monument", "historic=memorial"]
GENERIC_AIRPORT_SEARCH_TAGS = ["aeroway=aerodrome"]
GENERIC_HOTEL_SEARCH_TAGS = ["tourism=hotel", "building=hotel"]

GENERIC_SEARCH_PROFILES = {
    "建物": GENERIC_BUILDING_SEARCH_TAGS,
    "商業施設": GENERIC_RETAIL_SEARCH_TAGS,
    "宗教施設": GENERIC_WORSHIP_SEARCH_TAGS,
    "神社": GENERIC_WORSHIP_SEARCH_TAGS,
    "寺院": GENERIC_WORSHIP_SEARCH_TAGS,
    "教会": GENERIC_WORSHIP_SEARCH_TAGS,
    "学校": GENERIC_SCHOOL_SEARCH_TAGS,
    "大学": GENERIC_UNIVERSITY_SEARCH_TAGS,
    "病院": GENERIC_HOSPITAL_SEARCH_TAGS,
    "図書館": GENERIC_LIBRARY_SEARCH_TAGS,
    "公共施設": GENERIC_PUBLIC_SEARCH_TAGS,
    "山": GENERIC_MOUNTAIN_SEARCH_TAGS,
    "公園": GENERIC_PARK_SEARCH_TAGS,
    "国立公園": GENERIC_PARK_SEARCH_TAGS,
    "橋": GENERIC_BRIDGE_SEARCH_TAGS,
    "城": GENERIC_CASTLE_SEARCH_TAGS,
    "塔": GENERIC_TOWER_SEARCH_TAGS,
    "博物館": GENERIC_MUSEUM_SEARCH_TAGS,
    "美術館": GENERIC_MUSEUM_SEARCH_TAGS,
    "競技場": GENERIC_STADIUM_SEARCH_TAGS,
    "ドーム": GENERIC_STADIUM_SEARCH_TAGS,
    "スタジアム": GENERIC_STADIUM_SEARCH_TAGS,
    "球場": GENERIC_STADIUM_SEARCH_TAGS,
    "アリーナ": GENERIC_STADIUM_SEARCH_TAGS,
    "体育館": GENERIC_STADIUM_SEARCH_TAGS,
    "武道館": GENERIC_STADIUM_SEARCH_TAGS,
    "スポーツ施設": GENERIC_STADIUM_SEARCH_TAGS,
    "観光名所": GENERIC_ATTRACTION_SEARCH_TAGS,
    "観光地": GENERIC_ATTRACTION_SEARCH_TAGS,
    "観光スポット": GENERIC_ATTRACTION_SEARCH_TAGS,
    "記念碑": GENERIC_MONUMENT_SEARCH_TAGS,
    "空港": GENERIC_AIRPORT_SEARCH_TAGS,
    "ホテル": GENERIC_HOTEL_SEARCH_TAGS,
}

# 「建物」は searchsynonyms の JA_STOPWORDS で feature_keywords から落ちる。
# その場合は質問文にクラス語が含まれているかで補完する。
GENERIC_SEARCH_FALLBACKS = (
    ("商業施設", GENERIC_RETAIL_SEARCH_TAGS),
    ("宗教施設", GENERIC_WORSHIP_SEARCH_TAGS),
    ("神社", GENERIC_WORSHIP_SEARCH_TAGS),
    ("寺院", GENERIC_WORSHIP_SEARCH_TAGS),
    ("教会", GENERIC_WORSHIP_SEARCH_TAGS),
    ("図書館", GENERIC_LIBRARY_SEARCH_TAGS),
    ("公共施設", GENERIC_PUBLIC_SEARCH_TAGS),
    ("学校", GENERIC_SCHOOL_SEARCH_TAGS),
    ("大学", GENERIC_UNIVERSITY_SEARCH_TAGS),
    ("病院", GENERIC_HOSPITAL_SEARCH_TAGS),
    ("国立公園", GENERIC_PARK_SEARCH_TAGS),
    ("公園", GENERIC_PARK_SEARCH_TAGS),
    ("山", GENERIC_MOUNTAIN_SEARCH_TAGS),
    ("橋", GENERIC_BRIDGE_SEARCH_TAGS),
    ("城", GENERIC_CASTLE_SEARCH_TAGS),
    ("塔", GENERIC_TOWER_SEARCH_TAGS),
    ("美術館", GENERIC_MUSEUM_SEARCH_TAGS),
    ("博物館", GENERIC_MUSEUM_SEARCH_TAGS),
    ("競技場", GENERIC_STADIUM_SEARCH_TAGS),
    ("ドーム", GENERIC_STADIUM_SEARCH_TAGS),
    ("スタジアム", GENERIC_STADIUM_SEARCH_TAGS),
    ("球場", GENERIC_STADIUM_SEARCH_TAGS),
    ("アリーナ", GENERIC_STADIUM_SEARCH_TAGS),
    ("体育館", GENERIC_STADIUM_SEARCH_TAGS),
    ("武道館", GENERIC_STADIUM_SEARCH_TAGS),
    ("スポーツ施設", GENERIC_STADIUM_SEARCH_TAGS),
    ("観光スポット", GENERIC_ATTRACTION_SEARCH_TAGS),
    ("観光名所", GENERIC_ATTRACTION_SEARCH_TAGS),
    ("観光地", GENERIC_ATTRACTION_SEARCH_TAGS),
    ("記念碑", GENERIC_MONUMENT_SEARCH_TAGS),
    ("空港", GENERIC_AIRPORT_SEARCH_TAGS),
    ("ホテル", GENERIC_HOTEL_SEARCH_TAGS),
    ("建物", GENERIC_BUILDING_SEARCH_TAGS),
)

# 駅の検索タグは railway=station を最優先にする。
# 近くに tram_stop があると、距離だけで tram_stop が上位になるため。
STATION_TAG_PRIORITY = [
    "railway=station",
    "public_transport=station",
    "railway=halt",
    "railway=tram_stop",
]

# facing（進行方向）→ 方位角。英語キーと日本語表記の両方を受け付ける。
FACING_BEARINGS = {
    "north": 0, "northeast": 45, "east": 90, "southeast": 135,
    "south": 180, "southwest": 225, "west": 270, "northwest": 315,
    "北": 0, "北東": 45, "東": 90, "南東": 135,
    "南": 180, "南西": 225, "西": 270, "北西": 315,
}

# 進行方向を基準にした相対方位（前方から時計回り）
RELATIVE_ORDER = [
    "front", "front_right", "right", "back_right",
    "back", "back_left", "left", "front_left",
]

_TAG_KEY_RE = re.compile(r"^[A-Za-z0-9_:]+$")
_TAG_VALUE_RE = re.compile(r"^[A-Za-z0-9_:.\-]+$")


def _overpass_tag_filter(tag: str) -> Optional[str]:
    """``amenity=cafe`` / ``building`` を Overpass QL のフィルタに変換する。"""
    if not isinstance(tag, str):
        return None
    tag = tag.strip()
    if not tag:
        return None

    if "=" in tag:
        key, value = (part.strip() for part in tag.split("=", 1))
        if not _TAG_KEY_RE.match(key) or not _TAG_VALUE_RE.match(value):
            return None
        return f'["{key}"="{value}"]'

    if not _TAG_KEY_RE.match(tag):
        return None
    return f'["{tag}"]'


def _osm_api_bbox(lat: float, lon: float, radius: int):
    """緯度経度と半径(m)から OSM map API 用の bbox を作る。"""
    lat_delta = radius / 111320.0
    lon_delta = radius / (111320.0 * max(0.2, math.cos(math.radians(lat))))
    return (
        lon - lon_delta,
        lat - lat_delta,
        lon + lon_delta,
        lat + lat_delta,
    )


def _element_center(element: dict):
    """Overpass 形式の要素（node/way/relation）から代表座標を取り出す。"""
    if element.get("lat") is not None and element.get("lon") is not None:
        return float(element["lat"]), float(element["lon"])
    center = element.get("center") or {}
    if center.get("lat") is not None and center.get("lon") is not None:
        return float(center["lat"]), float(center["lon"])
    return None


def _parse_osm_map_elements(xml_text: str, search_tags) -> list:
    """OSM map API の XML を Overpass 風の要素リストへ変換する。

    Overpass の ``out center tags`` と同じ形（node は lat/lon、way/relation は
    center）に揃える。way の中心は構成ノードの平均座標で近似する。
    """
    root = ET.fromstring(xml_text)
    node_coords = {}
    way_refs = {}

    for element in root.findall("node"):
        node_id = element.get("id")
        try:
            node_coords[node_id] = (
                float(element.get("lat")),
                float(element.get("lon")),
            )
        except (TypeError, ValueError):
            continue

    for element in root.findall("way"):
        way_id = element.get("id")
        refs = [nd.get("ref") for nd in element.findall("nd") if nd.get("ref")]
        if way_id and refs:
            way_refs[way_id] = refs

    def center_from_refs(refs):
        coords = [node_coords[ref] for ref in refs if ref in node_coords]
        if not coords:
            return None
        return (
            sum(coord[0] for coord in coords) / len(coords),
            sum(coord[1] for coord in coords) / len(coords),
        )

    def tags_of(element):
        return {
            tag.get("k"): tag.get("v")
            for tag in element.findall("tag")
            if tag.get("k")
        }

    elements = []
    for element in root:
        tags = tags_of(element)
        if not _element_matches_tags(tags, search_tags):
            continue
        try:
            element_id = int(element.get("id"))
        except (TypeError, ValueError):
            continue

        if element.tag == "node":
            try:
                lat = float(element.get("lat"))
                lon = float(element.get("lon"))
            except (TypeError, ValueError):
                continue
            elements.append(
                {"type": "node", "id": element_id, "lat": lat, "lon": lon, "tags": tags}
            )
        elif element.tag == "way":
            center = center_from_refs(way_refs.get(str(element.get("id")), []))
            if center is None:
                continue
            elements.append(
                {
                    "type": "way",
                    "id": element_id,
                    "center": {"lat": center[0], "lon": center[1]},
                    "tags": tags,
                }
            )
        elif element.tag == "relation":
            refs = []
            for member in element.findall("member"):
                member_type = member.get("type")
                member_ref = member.get("ref")
                if not member_ref:
                    continue
                if member_type == "node":
                    refs.append(member_ref)
                elif member_type == "way":
                    refs.extend(way_refs.get(member_ref, []))
            center = center_from_refs(refs)
            if center is None:
                continue
            elements.append(
                {
                    "type": "relation",
                    "id": element_id,
                    "center": {"lat": center[0], "lon": center[1]},
                    "tags": tags,
                }
            )
    return elements


def _fetch_osm_api_elements(
    lat: float, lon: float, radius: int, tags
) -> tuple[Optional[list], dict]:
    """OSM map API から bbox 内の要素を取得する。失敗時は ``None``。"""
    bbox = _osm_api_bbox(lat, lon, radius)
    url = f"{OSM_API_URL}/api/0.6/map"
    params = {"bbox": ",".join(f"{value:.7f}" for value in bbox)}
    attempt = {
        "endpoint": url,
        "status_code": None,
        "elapsed_ms": 0,
        "error": None,
        "source": "osm_api",
    }
    started = time.perf_counter()
    try:
        resp = requests.get(
            url,
            params=params,
            headers={**OSM_HEADERS, "Accept": "application/xml"},
            timeout=OSM_API_TIMEOUT_SEC,
        )
        attempt["status_code"] = getattr(resp, "status_code", None)
        resp.raise_for_status()
        elements = _parse_osm_map_elements(resp.text, tags)
        # bbox は矩形なので、半径外（四隅）の要素を落とす。
        filtered = []
        for element in elements:
            center = _element_center(element)
            if center is None:
                continue
            if haversine(lat, lon, center[0], center[1]) <= radius:
                filtered.append(element)
        attempt["element_count"] = len(filtered)
        return filtered, attempt
    except Exception as e:  # noqa: BLE001 - Overpass へフォールバックする
        attempt["error"] = str(e)
        print(f"[OSM API error] {e}", file=sys.stderr)
        return None, attempt
    finally:
        attempt["elapsed_ms"] = round(
            (time.perf_counter() - started) * 1000, 1
        )


def overpass_search_with_meta(
    lat: float,
    lon: float,
    tags,
    radius: int = OVERPASS_RADIUS_M,
    use_cache: bool = True,
    sticky: bool = True,
) -> tuple[list, dict]:
    """現在地周辺の POI を検索し、候補と診断情報を返す。

    診断情報には実際に使ったクエリ・エンドポイント・HTTP ステータス・
    経過時間・キャッシュヒットを含める（results.jsonl に残すため）。
    """
    global _OVERPASS_PREFERRED_ENDPOINT

    filters = []
    seen = set()
    for tag in tags or []:
        f = _overpass_tag_filter(tag)
        if f and f not in seen:
            seen.add(f)
            filters.append(f)

    meta = {
        "query": None,
        "tags": filters[:4],
        "endpoint": None,
        "status_code": None,
        "elapsed_ms": 0,
        "error": None,
        "cache_hit": False,
        "element_count": 0,
        "attempts": [],
        "source": "overpass",
    }
    if not filters:
        return [], meta

    # クエリが大きくなりすぎないよう最大 4 タグまで。
    # nwr で node/way/relation をまとめて検索し、クエリのパーツ数を削減する。
    parts = [
        f"nwr{f}(around:{int(radius)},{lat},{lon});"
        for f in filters[:4]
    ]
    query = (
        f"[out:json][timeout:{OVERPASS_QUERY_TIMEOUT}];"
        f"({''.join(parts)});out center tags;"
    )
    meta["query"] = query

    cache_key = (
        round(float(lat), 5),
        round(float(lon), 5),
        tuple(filters[:4]),
        int(radius),
    )
    now = time.monotonic()
    if use_cache:
        cached = _OVERPASS_CACHE.get(cache_key)
        if cached and cached[0] > now:
            _, elements, cached_meta = cached
            meta.update(cached_meta)
            meta["cache_hit"] = True
            meta["elapsed_ms"] = 0
            meta["query"] = query
            return _elements_to_candidates(elements, lat, lon), meta

    total_started = time.perf_counter()
    elements = None
    source = "overpass"

    # Vercel など Overpass が不安定な環境では OSM API を先に試す。
    if OSM_API_FALLBACK and OSM_API_FIRST:
        api_elements, api_attempt = _fetch_osm_api_elements(lat, lon, radius, tags)
        meta["attempts"].append(api_attempt)
        if api_elements is not None:
            elements = api_elements
            source = "osm_api"
            meta.update(
                endpoint=api_attempt["endpoint"],
                status_code=api_attempt["status_code"],
                error=None,
                element_count=len(api_elements),
            )

    if elements is None:
        order = list(range(len(OVERPASS_ENDPOINTS)))
        if sticky and 0 <= _OVERPASS_PREFERRED_ENDPOINT < len(OVERPASS_ENDPOINTS):
            preferred = _OVERPASS_PREFERRED_ENDPOINT
            order.remove(preferred)
            order.insert(0, preferred)

        for index in order:
            endpoint = OVERPASS_ENDPOINTS[index]
            attempt = {
                "endpoint": endpoint,
                "status_code": None,
                "elapsed_ms": 0,
                "error": None,
            }
            started = time.perf_counter()
            try:
                resp = requests.post(
                    endpoint,
                    data={"data": query},
                    headers=OSM_HEADERS,
                    timeout=OVERPASS_TIMEOUT_SEC,
                )
                attempt["status_code"] = getattr(resp, "status_code", None)
                resp.raise_for_status()
                elements = resp.json().get("elements", [])
                _OVERPASS_PREFERRED_ENDPOINT = index
                meta.update(
                    endpoint=endpoint,
                    status_code=attempt["status_code"],
                    error=None,
                    element_count=len(elements),
                )
                break
            except Exception as e:  # noqa: BLE001 - 次のエンドポイントへ切り替える
                attempt["error"] = str(e)
                meta.update(
                    endpoint=endpoint,
                    status_code=attempt["status_code"],
                    error=str(e),
                )
                print(
                    f"[Overpass error] endpoint={endpoint} "
                    f"status={attempt['status_code']} {e}",
                    file=sys.stderr,
                )
            finally:
                attempt["elapsed_ms"] = round(
                    (time.perf_counter() - started) * 1000, 1
                )
                meta["attempts"].append(attempt)

    if elements is None and OSM_API_FALLBACK and not OSM_API_FIRST:
        # 全 Overpass が失敗した場合の最後の手段として OSM API を使う。
        api_elements, api_attempt = _fetch_osm_api_elements(lat, lon, radius, tags)
        meta["attempts"].append(api_attempt)
        if api_elements is not None:
            elements = api_elements
            source = "osm_api"
            meta.update(
                endpoint=api_attempt["endpoint"],
                status_code=api_attempt["status_code"],
                error=None,
                element_count=len(api_elements),
            )

    meta["elapsed_ms"] = round((time.perf_counter() - total_started) * 1000, 1)
    meta["source"] = source

    if elements is None:
        return [], meta

    if use_cache and OVERPASS_CACHE_TTL_SEC > 0:
        cache_meta = {
            key: meta[key]
            for key in (
                "tags",
                "endpoint",
                "status_code",
                "elapsed_ms",
                "error",
                "element_count",
                "attempts",
                "source",
            )
        }
        _OVERPASS_CACHE[cache_key] = (
            time.monotonic() + OVERPASS_CACHE_TTL_SEC,
            elements,
            cache_meta,
        )

    return _elements_to_candidates(elements, lat, lon), meta


def _element_matches_tags(tags: dict, search_tags) -> bool:
    """要素のタグが検索タグ（``key=value`` または ``key``）のいずれかに一致するか。"""
    for tag in search_tags or []:
        if not isinstance(tag, str):
            continue
        if "=" in tag:
            key, value = tag.split("=", 1)
            if str(tags.get(key.strip(), "")) == value.strip():
                return True
        elif tag in tags:
            return True
    return False


def _containment_element_ref(element: dict) -> Optional[str]:
    """is_in が返す area/way/relation を詳細取得用の要素参照へ変換する。"""
    element_type = element.get("type")
    element_id = element.get("id")
    if element_id is None:
        return None
    try:
        element_id = int(element_id)
    except (TypeError, ValueError):
        return None
    if element_type == "area":
        # Overpass の area id は relation id + 3600000000。
        if element_id >= 3600000000:
            return f"rel({element_id - 3600000000})"
        return None
    if element_type in ("way", "relation"):
        return f"{element_type}({element_id})"
    return None


def _fetch_overpass_elements(query: str, meta: dict) -> Optional[list]:
    """Overpass へ 1 クエリ投げ、要素リストを返す（失敗時は None）。"""
    global _OVERPASS_PREFERRED_ENDPOINT

    order = list(range(len(OVERPASS_ENDPOINTS)))
    if 0 <= _OVERPASS_PREFERRED_ENDPOINT < len(OVERPASS_ENDPOINTS):
        preferred = _OVERPASS_PREFERRED_ENDPOINT
        order.remove(preferred)
        order.insert(0, preferred)

    total_started = time.perf_counter()
    for index in order:
        endpoint = OVERPASS_ENDPOINTS[index]
        attempt = {
            "endpoint": endpoint,
            "status_code": None,
            "elapsed_ms": 0,
            "error": None,
        }
        started = time.perf_counter()
        try:
            resp = requests.post(
                endpoint,
                data={"data": query},
                headers=OSM_HEADERS,
                timeout=OVERPASS_TIMEOUT_SEC,
            )
            attempt["status_code"] = getattr(resp, "status_code", None)
            resp.raise_for_status()
            elements = resp.json().get("elements", [])
            _OVERPASS_PREFERRED_ENDPOINT = index
            meta.update(
                endpoint=endpoint,
                status_code=attempt["status_code"],
                error=None,
                element_count=len(elements),
            )
            return elements
        except Exception as e:  # noqa: BLE001 - 次のエンドポイントへ切り替える
            attempt["error"] = str(e)
            meta.update(
                endpoint=endpoint,
                status_code=attempt["status_code"],
                error=str(e),
            )
            print(
                f"[Overpass error] endpoint={endpoint} "
                f"status={attempt['status_code']} {e}",
                file=sys.stderr,
            )
        finally:
            attempt["elapsed_ms"] = round(
                (time.perf_counter() - started) * 1000, 1
            )
            meta["attempts"].append(attempt)

    meta["elapsed_ms"] = round((time.perf_counter() - total_started) * 1000, 1)
    return None


def overpass_is_in_with_meta(lat: float, lon: float, tags) -> tuple[list, dict]:
    """現在地を包含するエリアを検索し、候補と診断情報を返す。

    ``around`` 検索はポリゴンの外周までの距離を見るため、国立公園のように
    現在地が内部深くにある巨大なエリアを拾えない。``is_in`` で包含エリアを
    特定し、その中心座標を取得して候補に変換する。
    """
    meta = {
        "query": None,
        "tags": list(tags or []),
        "endpoint": None,
        "status_code": None,
        "elapsed_ms": 0,
        "error": None,
        "cache_hit": False,
        "element_count": 0,
        "attempts": [],
        "method": "is_in",
    }
    if not tags:
        return [], meta

    is_in_query = (
        f"[out:json][timeout:{OVERPASS_QUERY_TIMEOUT}];"
        f"is_in({lat},{lon});out tags;"
    )
    meta["query"] = is_in_query
    elements = _fetch_overpass_elements(is_in_query, meta)
    if not elements:
        return [], meta

    matched = [
        element
        for element in elements
        if _element_matches_tags(element.get("tags") or {}, tags)
    ]
    refs = [
        ref
        for ref in (_containment_element_ref(element) for element in matched)
        if ref
    ]
    if not refs:
        return [], meta

    detail_query = (
        f"[out:json][timeout:{OVERPASS_QUERY_TIMEOUT}];"
        f"({''.join(ref + ';' for ref in refs)});out center tags;"
    )
    meta["query"] = detail_query
    detail_elements = _fetch_overpass_elements(detail_query, meta)
    if not detail_elements:
        return [], meta

    candidates = _elements_to_candidates(detail_elements, lat, lon)
    for candidate in candidates:
        candidate["contained"] = True
        # 現在地はエリアの内部にあるため、外周中心までの距離は「公園までの
        # 距離」としては 0 とみなす。中心までの実距離は診断用に残す。
        candidate["center_distance_meters"] = candidate.get("distance_meters")
        candidate["distance_meters"] = 0
        candidate["bearing"] = None
        candidate["vector_name"] = None
    return candidates, meta


def _elements_to_candidates(elements: list, lat: float, lon: float) -> list:
    candidates = []
    for element in elements:
        tags_dict = element.get("tags") or {}
        center = element.get("center") or {}
        el_lat = element.get("lat", center.get("lat"))
        el_lon = element.get("lon", center.get("lon"))
        if el_lat is None or el_lon is None:
            continue

        el_lat, el_lon = float(el_lat), float(el_lon)
        distance = round(haversine(lat, lon, el_lat, el_lon))
        bearing = round(calculate_bearing(lat, lon, el_lat, el_lon))

        osm_class = "不明"
        for key in OSM_CLASS_KEYS:
            if tags_dict.get(key):
                osm_class = key
                break
        osm_type = tags_dict.get(osm_class, element.get("type", "不明"))

        candidates.append({
            "name": tags_dict.get("name") or tags_dict.get("name:ja") or "名称不明の施設",
            "latitude": el_lat,
            "longitude": el_lon,
            "osm_class": osm_class,
            "osm_type": osm_type,
            "is_high_building": is_high_building(osm_class, osm_type),
            "distance_meters": distance,
            "bearing": bearing,
            "vector_name": vector_to_cardinal(bearing),
            "display_name": tags_dict.get("name") or "",
            "tags": tags_dict,
            "height": tags_dict.get("height"),
            "building_levels": tags_dict.get("building:levels"),
            "start_date": tags_dict.get("start_date") or tags_dict.get("year"),
        })

    return candidates


def overpass_search(
    lat: float,
    lon: float,
    tags,
    radius: int = OVERPASS_RADIUS_M,
) -> list:
    """後方互換用。候補だけを返す（テストではキャッシュ・スティッキーを使わない）。"""
    candidates, _ = overpass_search_with_meta(
        lat, lon, tags, radius=radius, use_cache=False, sticky=False
    )
    return candidates


def _parse_facing(facing: Optional[str]) -> Optional[float]:
    """facing 文字列を方位角に変換する。不明なら None。"""
    if not facing:
        return None
    return FACING_BEARINGS.get(facing.strip().lower())


def _direction_bin_distance(a: int, b: int) -> int:
    """8方位のビン番号の差（0〜4、循環）。"""
    diff = abs(a - b) % 8
    return min(diff, 8 - diff)


def _direction_match_score(bearing: float, analysis: dict, facing: Optional[str]) -> float:
    """
    質問中の方向表現と候補の方位が一致するかを 0.0〜1.0 で返す。

    - 方向指定がない: 0.5（中立）
    - 一致する: 1.0
    - 隣の方位（コンパスの誤差程度）: 0.5
    - 一致しない: 0.0
    - 相対方向だが facing が無く判定できない: 0.5

    端末のコンパスは数度〜十数度ずれるため、隣接ビンは 0.5 として
    候補を完全には切り捨てない（左前のドームが「左」に丸められて
    無名の別施設に負けるのを防ぐ）。
    """
    directions = analysis.get("directions") or []
    facing_bearing = _parse_facing(facing)

    if not directions:
        # 質問に方向表現が無くても、デバイスの facing をソフトな事前分布として使う。
        # 正面 1.0 → 真横 0.5 → 真後ろ 0.0。
        if facing_bearing is None:
            return 0.5
        delta = abs((bearing - facing_bearing + 180) % 360 - 180)
        return round(max(0.0, 1.0 - delta / 180.0), 3)

    candidate_cardinal_index = round(bearing / 45) % 8
    relative = (bearing - facing_bearing + 360) % 360 if facing_bearing is not None else None
    candidate_relative_index = round(relative / 45) % 8 if relative is not None else None

    evaluable = False
    best = 0.0
    for direction in directions:
        key = direction.get("key")
        category = direction.get("category")
        if category == "cardinal":
            evaluable = True
            if key not in CARDINAL_ORDER:
                continue
            requested_index = CARDINAL_ORDER.index(key)
            candidate_index = candidate_cardinal_index
        elif category == "relative" and candidate_relative_index is not None:
            evaluable = True
            if key not in RELATIVE_ORDER:
                continue
            requested_index = RELATIVE_ORDER.index(key)
            candidate_index = candidate_relative_index
        else:
            continue

        distance = _direction_bin_distance(requested_index, candidate_index)
        if distance == 0:
            best = max(best, 1.0)
        elif distance == 1:
            best = max(best, 0.5)

    if not evaluable:
        return 0.5
    return best


def _tag_match_score(candidate: dict, analysis: dict, search_tags=None) -> float:
    """候補のタグ・名称が解析結果のタグ候補/キーワードにどれだけ一致するか。

    `search_tags`（実際に Overpass へ渡したタグ）があればそれを優先する。
    `expanded_tags` だけを見ると、top_results 由来のタグで検索した場合に
    タグ一致が常に 0 になるため。
    """
    tags = candidate.get("tags") or {}
    tag_candidates = [
        t
        for t in (search_tags or analysis.get("expanded_tags") or [])
        if isinstance(t, str) and "=" in t
    ]

    tag_score = 0.0
    for rank, tag in enumerate(tag_candidates[:8]):
        key, value = tag.split("=", 1)
        if str(tags.get(key.strip(), "")) == value.strip():
            # 上位のタグほど高く評価する（1.0, 0.9, 0.8, ...）
            tag_score = max(tag_score, max(0.3, 1.0 - 0.1 * rank))

    name = candidate.get("name") or ""
    keywords = analysis.get("feature_keywords") or []
    name_score = 1.0 if any(kw and kw in name for kw in keywords) else 0.0

    return max(tag_score, name_score)


def rank_candidates(
    candidates: list,
    analysis: dict,
    facing: Optional[str] = None,
    radius: int = OVERPASS_RADIUS_M,
    search_tags=None,
) -> list:
    """
    候補を「タグ一致度・近さ・方位一致度」でランキングする。

    score = 0.40 * タグ一致 + 0.35 * 近さ + 0.25 * 方位一致
    """
    ranked = []
    for candidate in candidates:
        distance = candidate.get("distance_meters") or 0
        proximity = max(0.0, 1.0 - distance / radius)
        tag_score = _tag_match_score(candidate, analysis, search_tags=search_tags)
        direction_score = _direction_match_score(
            candidate.get("bearing") or 0.0, analysis, facing
        )

        enriched = dict(candidate)
        enriched["tag_score"] = round(tag_score, 3)
        enriched["direction_score"] = round(direction_score, 3)
        enriched["score"] = round(
            0.40 * tag_score + 0.35 * proximity + 0.25 * direction_score, 3
        )
        ranked.append(enriched)

    ranked.sort(key=lambda c: (c["score"], -c.get("distance_meters", 0)), reverse=True)
    return ranked


# ==============================================================================
# 段階別の計測ログ
# ==============================================================================

TIMINGS_LOG_DIR = os.getenv("TIMINGS_LOG_DIR") or os.path.join(
    os.path.dirname(__file__), "logs"
)


class StageTimer:
    """段階別の所要時間をミリ秒で記録する。"""

    def __init__(self):
        self.timings = {}
        self._t = time.perf_counter()

    def mark(self, name):
        """直前の mark からの経過時間を ``timings[name]`` に記録する。"""
        now = time.perf_counter()
        self.timings[name] = round((now - self._t) * 1000)
        self._t = now
        return self.timings[name]


def write_timings_log(record):
    """
    timings を JSONL ファイルに追記する。

    Vercel など読み取り専用ファイルシステムでは失敗するが、
    計測ログが原因でリクエストを落とさないよう警告だけ出す。
    """
    try:
        os.makedirs(TIMINGS_LOG_DIR, exist_ok=True)
        path = os.path.join(
            TIMINGS_LOG_DIR, f"timings-{datetime.now().strftime('%Y-%m-%d')}.jsonl"
        )
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[timings log warning] {e}", file=sys.stderr)


_DIRECTION_CHARS = set("前後左右斜め東西南北正面背面真手")


def _content_feature_keywords(feature_keywords, analysis: dict) -> list:
    """方向表現（左前・正面など）を除いたクラス語だけを返す。

    「左前のドームの大きさは」のように方向詞が feature_keywords に残ると、
    ``左前 ドーム`` で Nominatim を呼んでしまい、クラス語検索が働かない。
    「右手前」のように複数の方向詞が連結される場合にも対応する。
    """
    direction_terms = set()
    for direction in analysis.get("directions") or []:
        for key in ("matched", "name"):
            value = direction.get(key)
            if value:
                direction_terms.add(str(value))

    content = []
    for keyword in feature_keywords or []:
        value = str(keyword)
        stripped = value
        for term in sorted(direction_terms, key=len, reverse=True):
            stripped = stripped.replace(term, "")
        # 方向詞だけで構成される語（左前・右手前など）は除外し、
        # 固有名詞の一部に方向詞を含むだけの語（南館など）は残す。
        if stripped and any(ch not in _DIRECTION_CHARS for ch in stripped):
            content.append(value)
    return content


def _generic_profile_entry(feature_keywords, question: str):
    """クラス語に対応する (キーワード, 検索タグ) を返す。該当なしは (None, None)。"""
    keywords = [str(k) for k in (feature_keywords or [])]
    for keyword in keywords:
        if keyword in GENERIC_SEARCH_PROFILES:
            return keyword, list(GENERIC_SEARCH_PROFILES[keyword])

    # 解析結果にクラス語が残っていない場合だけ、質問文から補完する。
    # （「建物」は JA_STOPWORDS で feature_keywords から落ちるため）
    if keywords:
        return None, None
    for keyword, tags in GENERIC_SEARCH_FALLBACKS:
        if keyword in (question or ""):
            return keyword, list(tags)
    return None, None


def _generic_search_profile(feature_keywords, question: str):
    """クラス語だけの質問に対する検索タグを返す。該当しなければ None。"""
    return _generic_profile_entry(feature_keywords, question)[1]


def _prioritize_station_tags(search_tags):
    """駅の検索タグを railway=station 優先に並べ替える。"""
    if "railway=station" not in search_tags:
        return search_tags
    head = [tag for tag in STATION_TAG_PRIORITY if tag in search_tags]
    tail = [tag for tag in search_tags if tag not in head]
    return head + tail


# 「駅」質問で除外するバス系タグ。
# 宮崎駅バスセンターのように amenity=bus_station かつ public_transport=station を
# 持つ地物が、駅本体より近いために選ばれるのを防ぐ。
BUS_TRANSPORT_AMENITIES = {"bus_station"}
BUS_TRANSPORT_HIGHWAYS = {"bus_stop"}
BUS_TRANSPORT_KEYWORDS = ("バス停", "バスターミナル", "バス乗り場", "バス乗りば")


def _is_bus_transport(candidate: dict) -> bool:
    tags = candidate.get("tags") or {}
    return (
        tags.get("amenity") in BUS_TRANSPORT_AMENITIES
        or tags.get("highway") in BUS_TRANSPORT_HIGHWAYS
    )


def _wants_bus_transport(question: str) -> bool:
    return any(keyword in (question or "") for keyword in BUS_TRANSPORT_KEYWORDS)


def _drop_bus_transport_candidates(candidates: list, question: str = "") -> list:
    """「駅」質問からバス停・バスターミナルを除く。

    - 質問がバス停を明示している場合は何もしない。
    - railway の候補が1件も無い場合は、駅が見つからないよりバス停を出す方が
      ましなので、元のリストを返す。
    """
    if not candidates or _wants_bus_transport(question):
        return candidates
    if not any((c.get("tags") or {}).get("railway") for c in candidates):
        return candidates
    filtered = [c for c in candidates if not _is_bus_transport(c)]
    return filtered or candidates


def _has_notability(candidate: dict) -> bool:
    tags = candidate.get("tags") or {}
    return bool(tags.get("wikidata") or tags.get("wikipedia"))


def _has_name(candidate: dict) -> bool:
    tags = candidate.get("tags") or {}
    return bool(tags.get("name"))


def _prefer_notable_candidates(candidates: list) -> list:
    """汎用クラス語の検索で、無名・非著名な候補を後回しにする。

    「建物」「商業施設」「宗教施設」「城」「博物館」などのクラス語検索では、
    近くの無名建物や無名POIが距離順で上位を占めやすい。wikidata/wikipedia を
    持つ候補、次に name を持つ候補を優先し、どちらも無ければ全候補に戻す。
    """
    for predicate in (_has_notability, _has_name):
        filtered = [c for c in candidates if predicate(c)]
        if filtered:
            return filtered
    return candidates


# ==============================================================================
# 同クラス密集時の曖昧判定（P3）
# ==============================================================================

# 上位2候補が「同じクラス・近い距離・近いスコア」なら1つに断定しない。
# 閾値は既存100件の候補リストで校正した（詳細は
# docs/implementation_plan_landmark_accuracy_20261125.md §6.5）。
AMBIGUITY_DISTANCE_M = 120
AMBIGUITY_SCORE_DELTA = 0.06
AMBIGUITY_NAME_RATIO = 0.85
AMBIGUITY_MAX_CANDIDATES = 3
_AMBIGUITY_PUNCT = "（）()【】[]「」『』・,，.。!！?？-ー_/／ "


def _normalize_candidate_name(name: str) -> str:
    value = unicodedata.normalize("NFKC", name or "").lower()
    for ch in _AMBIGUITY_PUNCT:
        value = value.replace(ch, "")
    return value.lstrip("の")


def _is_same_name(a: str, b: str) -> bool:
    normalized_a = _normalize_candidate_name(a)
    normalized_b = _normalize_candidate_name(b)
    if not normalized_a or not normalized_b:
        return False
    if normalized_a == normalized_b:
        return True
    return (
        difflib.SequenceMatcher(None, normalized_a, normalized_b).ratio()
        >= AMBIGUITY_NAME_RATIO
    )


def _dedupe_named_candidates(candidates: list) -> list:
    """同名（表記ゆれ含む）の候補を1件にまとめる。

    OSM には同じ名称のノードとウェイが併存することがある。
    「秋葉古道」が2件並ぶと正解が3番目に隠れ、曖昧表示が意味を成さない。
    """
    deduped = []
    for candidate in candidates or []:
        name = candidate.get("name") or ""
        if name and any(
            _is_same_name(name, other.get("name") or "") for other in deduped
        ):
            continue
        deduped.append(candidate)
    return deduped


def detect_ambiguity(
    candidates: list,
    distance_m: int = AMBIGUITY_DISTANCE_M,
    score_delta: float = AMBIGUITY_SCORE_DELTA,
) -> dict:
    """上位候補が同クラスで近接・同スコアのとき、曖昧情報を返す。

    `found_target`（＝採点対象）は変えず、回答の断定を緩めるためだけに使う。
    戻り値は常に dict で、該当しなければ ``is_ambiguous=False``。
    """
    result = {
        "is_ambiguous": False,
        "distance_threshold_m": distance_m,
        "score_threshold": score_delta,
        "candidates": [],
    }
    named = [c for c in (candidates or []) if c.get("name")]
    unique = _dedupe_named_candidates(named)
    if len(unique) < 2:
        return result

    top = unique[0]
    top_class = (top.get("osm_class"), top.get("osm_type"))
    same_class = [
        c
        for c in unique[1:]
        if (c.get("osm_class"), c.get("osm_type")) == top_class
    ]
    if not same_class:
        return result

    top_distance = top.get("distance_meters") or 0
    top_score = top.get("score") or 0
    ambiguous = [top]
    for candidate in same_class:
        distance = candidate.get("distance_meters") or 0
        score = candidate.get("score") or 0
        if (
            abs(top_distance - distance) <= distance_m
            and abs(top_score - score) <= score_delta
        ):
            ambiguous.append(candidate)
            if len(ambiguous) >= AMBIGUITY_MAX_CANDIDATES:
                break

    if len(ambiguous) < 2:
        return result

    result["is_ambiguous"] = True
    result["candidates"] = [
        {
            "name": candidate.get("name"),
            "distance_meters": candidate.get("distance_meters"),
            "vector_name": candidate.get("vector_name"),
            "osm_class": candidate.get("osm_class"),
            "osm_type": candidate.get("osm_type"),
            "score": candidate.get("score"),
        }
        for candidate in ambiguous
    ]
    return result


def build_geolocate_result(
    question: str,
    analysis: dict,
    lat: Optional[float],
    lon: Optional[float],
    facing: Optional[str] = None,
    top_results: Optional[list] = None,
    timings=None,
):
    """
    解析結果と位置情報から、llm_qa に渡せる geolocate_result 形式の dict を構築する。

    1. 固有名詞・キーワードがあれば Nominatim で検索する
    2. Nominatim で見つからない場合は、現在地周辺を Overpass API で検索し、
       タグ一致度・近さ・方位一致度で候補をランキングする

    Overpass 検索に使うタグは `feature_tags.collect_search_tags` で
    `expanded_tags` / `mapfeatures.csv` の類似度結果 / `high_buildings.csv` を
    統合したものを用いる（詳細は同モジュールの docstring を参照）。

    :param timings: `StageTimer` などの ``mark(name)`` を持つオブジェクト（任意）
    """
    resolved_entities = analysis.get("resolved_entities", [])
    expanded_tags = analysis.get("expanded_tags", [])
    feature_keywords = analysis.get("feature_keywords", [])
    search_tags = collect_search_tags(analysis, top_results=top_results)

    # 検索クエリの決定
    # 「ホテル」「駅」のようなクラス語だけの質問は、Nominatim だと別の施設を
    # 拾いやすい（例: 「このホテルは何？」→ 数百m離れた別ホテル）。
    # クラス語だけの場合は Nominatim を飛ばし、Overpass のタグ検索に任せる。
    # 「左前のドーム」のように方向詞が混ざる場合は、方向詞を除いて判定する。
    content_keywords = _content_feature_keywords(feature_keywords, analysis)
    generic_only = bool(content_keywords) and all(
        keyword in GENERIC_FEATURE_KEYWORDS for keyword in content_keywords
    )
    resolved_name = (
        resolved_entities[0].get("matched_name", "") if resolved_entities else ""
    )

    # クラス語だけの質問は、類似度検索のタグではなくクラス専用タグで検索する。
    # 例: 「この建物は何？」→ building=yes（historic=building では0件）
    generic_profile = None
    generic_keyword = None
    if not resolved_name or resolved_name in GENERIC_FEATURE_KEYWORDS:
        generic_keyword, generic_profile = _generic_profile_entry(
            content_keywords, question
        )
    if generic_profile:
        search_tags = generic_profile

    # 駅は railway=station を優先する（近くの tram_stop に負けないように）。
    if "駅" in content_keywords:
        search_tags = _prioritize_station_tags(search_tags)

    if timings is not None:
        timings.mark("tags")

    search_query = None
    if resolved_name and resolved_name not in GENERIC_FEATURE_KEYWORDS:
        search_query = resolved_name
    elif content_keywords and not generic_only:
        search_query = " ".join(content_keywords[:3])
    elif expanded_tags and not generic_only:
        # class=value 形式の場合は値部分だけを使う
        search_query = expanded_tags[0].split("=", 1)[-1].replace("_", " ")

    candidates = []
    found_target = None
    status = "not_found"
    overpass_meta = None

    if search_query:
        nominatim_result = nominatim_search(search_query, lat=lat, lon=lon)
        if timings is not None:
            timings.mark("nominatim")
        if nominatim_result:
            try:
                target_lat = float(nominatim_result.get("lat", 0))
                target_lon = float(nominatim_result.get("lon", 0))
                distance = None
                bearing = None
                vector_name = None
                if lat is not None and lon is not None:
                    distance = round(haversine(lat, lon, target_lat, target_lon))
                    bearing = round(calculate_bearing(lat, lon, target_lat, target_lon))
                    vector_name = vector_to_cardinal(bearing)

                found_target = {
                    "name": nominatim_result.get("display_name", "不明").split(",")[0],
                    "latitude": target_lat,
                    "longitude": target_lon,
                    "osm_class": nominatim_result.get("class", "不明"),
                    "osm_type": nominatim_result.get("type", "不明"),
                    "distance_meters": distance,
                    "bearing": bearing,
                    "vector_name": vector_name,
                    "display_name": nominatim_result.get("display_name", "不明"),
                    "tags": nominatim_result,
                }
                candidates.append(found_target)
                status = "geocode_success"
            except Exception as e:
                print(f"[geocode parse error] {e}", file=sys.stderr)

    # Nominatim で見つからない場合は、現在地周辺を Overpass で検索する
    if found_target is None and lat is not None and lon is not None and search_tags:
        overpass_candidates, overpass_meta = overpass_search_with_meta(
            lat, lon, search_tags
        )
        if timings is not None:
            timings.mark("overpass")
        if overpass_candidates:
            if "駅" in feature_keywords:
                overpass_candidates = _drop_bus_transport_candidates(
                    overpass_candidates, question
                )
            if generic_profile and generic_keyword not in NOTABILITY_FILTER_EXCLUDED_KEYWORDS:
                overpass_candidates = _prefer_notable_candidates(overpass_candidates)
            candidates = rank_candidates(
                overpass_candidates, analysis, facing=facing, search_tags=search_tags
            )
            found_target = candidates[0]
            status = "overpass_success"
        elif generic_keyword in CONTAINMENT_SEARCH_TAGS:
            # 国立公園のように現在地がポリゴン内部深くにある場合、around 検索では
            # 外周が 500m 圏外となり 0 件になる。is_in で包含エリアを拾う。
            containment_tags = CONTAINMENT_SEARCH_TAGS[generic_keyword]
            containment_candidates, containment_meta = overpass_is_in_with_meta(
                lat, lon, containment_tags
            )
            if timings is not None:
                timings.mark("overpass_is_in")
            if containment_candidates:
                containment_candidates = _prefer_notable_candidates(
                    containment_candidates
                )
                candidates = rank_candidates(
                    containment_candidates,
                    analysis,
                    facing=facing,
                    search_tags=containment_tags,
                )
                found_target = candidates[0]
                status = "overpass_success"
                overpass_meta = containment_meta

    return {
        "status": status,
        "found_target": found_target,
        "candidates": candidates,
        "ambiguity": detect_ambiguity(candidates),
        "analysis": analysis,
        "input_text": question,
        "search_tags": search_tags,
        "top_results": top_results or [],
        "overpass": overpass_meta,
    }


# ==============================================================================
# エンドポイント
# ==============================================================================

@app.get("/api/health")
def health_check():
    return {"status": "ok"}


@app.get("/api/llm-info", response_model=LlmInfoResponse)
def llm_info():
    """現在選択されている LLM プロバイダの設定を返す（API キーは含めない）。"""
    return get_llm_info()


@app.post("/api/analyze", response_model=AnalyzeResponse)
def analyze_text(request: AnalyzeRequest):
    """
    自然文から方向・疑問意図・固有名詞・OSMタグ候補を解析する。
    """
    if not request.text or not request.text.strip():
        raise HTTPException(status_code=400, detail="text が空です")

    try:
        result = analyze_and_search(
            request.text,
            method=request.method,
            use_ginza=False,  # APIレスポンスを軽くするため GiNZA は無効化
            top_k=request.top_k,
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"解析に失敗しました: {e}")


@app.post("/api/ask", response_model=AskResponse)
def ask(request: AskRequest):
    """
    質問文と現在地を受け取り、LLM で回答を生成する。
    """
    if not request.question or not request.question.strip():
        raise HTTPException(status_code=400, detail="question が空です")

    timer = StageTimer()
    log_record = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "question": request.question,
    }

    try:
        analysis = analyze_and_search(
            request.question,
            method="difflib",
            use_ginza=False,
            top_k=5,
        )
    except Exception as e:
        log_record.update(error=f"analysis: {e}", timings=timer.timings)
        write_timings_log(log_record)
        raise HTTPException(status_code=500, detail=f"テキスト解析に失敗しました: {e}")
    timer.mark("analysis")

    try:
        geolocate_result = build_geolocate_result(
            request.question,
            analysis["analysis"],
            lat=request.latitude,
            lon=request.longitude,
            facing=request.facing,
            top_results=analysis.get("top_results"),
            timings=timer,
        )
    except Exception as e:
        log_record.update(error=f"geolocate: {e}", timings=timer.timings)
        write_timings_log(log_record)
        raise HTTPException(status_code=500, detail=f"位置検索に失敗しました: {e}")

    current_location = None
    if request.latitude is not None and request.longitude is not None:
        current_location = (request.latitude, request.longitude)

    if request.skip_llm:
        llm_result = build_answer_without_llm(geolocate_result)
        timer.mark("llm_skipped")
    else:
        try:
            llm_result = answer_question(
                geolocate_result=geolocate_result,
                question=request.question,
                current_location=current_location,
                facing=request.facing,
                generate_audio=request.generate_audio,
                timings=timer,
            )
        except RuntimeError as e:
            log_record.update(error=f"llm: {e}", timings=timer.timings)
            write_timings_log(log_record)
            raise HTTPException(status_code=500, detail=str(e))
        except Exception as e:
            log_record.update(error=f"llm: {e}", timings=timer.timings)
            write_timings_log(log_record)
            raise HTTPException(status_code=500, detail=f"回答生成に失敗しました: {e}")

    audio_url = _to_audio_url(llm_result.get("audio_path"))

    log_record.update(
        status=geolocate_result.get("status"),
        found_target=(geolocate_result.get("found_target") or {}).get("name"),
        ambiguous=bool(
            (geolocate_result.get("ambiguity") or {}).get("is_ambiguous")
        ),
        search_tags=geolocate_result.get("search_tags"),
        overpass=geolocate_result.get("overpass"),
        timings=timer.timings,
    )
    write_timings_log(log_record)

    return {
        "question": request.question,
        "answer": llm_result["answer"],
        "audio_path": audio_url,
        "analysis": analysis["analysis"],
        "found_target": geolocate_result.get("found_target"),
        "ambiguity": geolocate_result.get("ambiguity"),
        "search_tags": geolocate_result.get("search_tags") or [],
        "top_results": analysis.get("top_results") or [],
        "overpass": geolocate_result.get("overpass"),
    }


# ==============================================================================
# 音声入力・音声応答
# ==============================================================================

MAX_AUDIO_UPLOAD_BYTES = 15 * 1024 * 1024  # 15MB
MAX_TTS_TEXT_CHARS = 1000


class TranscribeResponse(BaseModel):
    text: str
    language: str


class TtsRequest(BaseModel):
    text: str = Field(..., description="音声合成するテキスト")
    lang: str = Field("ja", description="gTTS の言語コード（例: ja, en）")


class TtsResponse(BaseModel):
    text: str
    lang: str
    audio_path: str


@app.post("/api/transcribe", response_model=TranscribeResponse)
async def transcribe(
    file: UploadFile = File(..., description="文字起こしする音声ファイル (wav/webm/ogg/mp3 など)"),
    language: str = "ja-JP",
):
    """
    アップロードされた音声ファイルを文字起こししてテキストを返す。

    WAV は標準ライブラリで解析し、それ以外の形式は ffmpeg で変換する。
    ブラウザの MediaRecorder が生成する webm/ogg にも対応する。
    """
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="音声ファイルが空です")
    if len(data) > MAX_AUDIO_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="音声ファイルが大きすぎます")

    try:
        text = transcribe_bytes(data, language=language, filename=file.filename)
    except TranscriptionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"文字起こしに失敗しました: {e}")

    return {"text": text, "language": language}


@app.post("/api/tts", response_model=TtsResponse)
def synthesize_speech(request: TtsRequest):
    """
    指定されたテキストを gTTS で mp3 に変換し、再生用の URL を返す。

    デバッグ画面からの音声再生テストや、LLM を介さない読み上げに使う。
    """
    text = request.text.strip() if request.text else ""
    if not text:
        raise HTTPException(status_code=400, detail="text が空です")
    if len(text) > MAX_TTS_TEXT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"text は {MAX_TTS_TEXT_CHARS} 文字以内で指定してください",
        )

    lang = (request.lang or "ja").strip() or "ja"

    try:
        audio_path = text_to_speech(text, lang=lang)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"音声合成に失敗しました: {e}")

    if not audio_path:
        raise HTTPException(status_code=500, detail="音声ファイルの生成に失敗しました")
    if not _is_remote_audio(audio_path) and not os.path.isfile(audio_path):
        raise HTTPException(status_code=500, detail="音声ファイルの生成に失敗しました")

    return {
        "text": text,
        "lang": lang,
        "audio_path": _to_audio_url(audio_path),
    }


@app.get("/api/audio/{filename}")
def get_audio(filename: str):
    """生成済みの音声ファイルを配信する。"""
    # パストラバーサル対策: 単純なファイル名のみ許可する
    if filename != os.path.basename(filename) or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="不正なファイル名です")

    # Vercel Blob（private ストア）の音声はバックエンド経由で配信する
    if blob_storage_enabled():
        try:
            data, media_type = get_audio_from_blob(filename)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="音声ファイルが見つかりません")
        except Exception as e:
            print(f"[blob audio error] {e}", file=sys.stderr)
            raise HTTPException(status_code=502, detail="音声ファイルの取得に失敗しました")

        return Response(
            content=data,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=60"},
        )

    base_dir = os.path.realpath(AUDIO_DIR)
    audio_path = os.path.realpath(os.path.join(base_dir, filename))
    if not audio_path.startswith(base_dir + os.sep) or not os.path.isfile(audio_path):
        raise HTTPException(status_code=404, detail="音声ファイルが見つかりません")

    media_type = "audio/mpeg" if filename.lower().endswith(".mp3") else "application/octet-stream"
    return FileResponse(audio_path, media_type=media_type, filename=filename)


class LlmOnlyRequest(BaseModel):
    prompt: str = Field(..., description="LLM に送信するプロンプト")
    model: Optional[str] = Field(None, description="使用するモデル名（未指定時はプロバイダの既定値）")
    provider: Optional[str] = Field(
        None, description="使用するプロバイダ (openai / gemini / auto)"
    )
    web_search: Optional[bool] = Field(
        None, description="Web 検索を有効にするか（未指定時は LLM_WEB_SEARCH）"
    )


class LlmOnlyResponse(BaseModel):
    prompt: str
    answer: str


@app.post("/api/ask-llm-only", response_model=LlmOnlyResponse)
def ask_llm_only(request: LlmOnlyRequest):
    """
    プロンプトをそのまま LLM に送信し、回答のみを返す（ジオコーディングなし）。

    プロバイダは `LLM_PROVIDER`（既定 auto = OpenAI 互換優先）に従う。
    リクエストの `provider` / `web_search` で一時的に上書きできる。
    """
    if not request.prompt or not request.prompt.strip():
        raise HTTPException(status_code=400, detail="prompt が空です")

    try:
        answer = ask_llm(
            request.prompt,
            model=request.model,
            provider=request.provider,
            web_search=request.web_search,
        )
        return {"prompt": request.prompt, "answer": answer}
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"LLM API 呼び出しに失敗しました: {e}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
