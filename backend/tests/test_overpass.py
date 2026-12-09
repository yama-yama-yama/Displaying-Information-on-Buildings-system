# -*- coding: utf-8 -*-
"""Overpass 周辺検索と候補ランキングのテスト。"""

import os

import pytest

import main


class FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


# ==============================================================================
# タグフィルタ
# ==============================================================================

def test_overpass_tag_filter_key_value():
    assert main._overpass_tag_filter("amenity=cafe") == '["amenity"="cafe"]'


def test_overpass_tag_filter_single_key():
    assert main._overpass_tag_filter("building") == '["building"]'


def test_overpass_tag_filter_rejects_invalid():
    assert main._overpass_tag_filter("") is None
    assert main._overpass_tag_filter("amenity=cafe;out;") is None
    assert main._overpass_tag_filter("amenity=") is None
    assert main._overpass_tag_filter(None) is None


# ==============================================================================
# overpass_search
# ==============================================================================

def test_overpass_search_parses_nodes_and_ways(monkeypatch):
    payload = {
        "elements": [
            {
                "type": "node",
                "lat": 35.6815,
                "lon": 139.7675,
                "tags": {
                    "amenity": "cafe",
                    "name": "カフェA",
                    "building:levels": "2",
                },
            },
            {
                "type": "way",
                "center": {"lat": 35.6800, "lon": 139.7660},
                "tags": {
                    "amenity": "cafe",
                    "name": "カフェB",
                    "height": "10",
                    "start_date": "2020",
                },
            },
            # 座標が無い要素はスキップされる
            {"type": "node", "tags": {"amenity": "cafe"}},
        ]
    }
    captured = {}

    def fake_post(url, data=None, headers=None, timeout=None):
        captured["url"] = url
        captured["query"] = data["data"]
        return FakeResponse(payload)

    monkeypatch.setattr(main.requests, "post", fake_post)

    candidates = main.overpass_search(35.6812, 139.7671, ["amenity=cafe", "building"])

    assert len(candidates) == 2
    assert "nwr[\"amenity\"=\"cafe\"]" in captured["query"]
    assert "nwr[\"building\"]" in captured["query"]
    assert "around:" in captured["query"]

    cafe_a, cafe_b = candidates
    assert cafe_a["name"] == "カフェA"
    assert cafe_a["osm_class"] == "amenity"
    assert cafe_a["osm_type"] == "cafe"
    assert cafe_a["building_levels"] == "2"
    assert cafe_a["is_high_building"] is False
    assert isinstance(cafe_a["distance_meters"], int)
    assert cafe_a["vector_name"] in {"北", "北東", "東", "南東", "南", "南西", "西", "北西"}

    assert cafe_b["height"] == "10"
    assert cafe_b["start_date"] == "2020"
    assert cafe_b["latitude"] == 35.68


def test_overpass_search_without_tags_returns_empty(monkeypatch):
    def fail(*args, **kwargs):  # pragma: no cover
        raise AssertionError("タグが無い場合は API を呼ばない")

    monkeypatch.setattr(main.requests, "post", fail)
    assert main.overpass_search(35.0, 139.0, []) == []


def test_overpass_search_marks_high_building(monkeypatch):
    payload = {
        "elements": [
            {
                "type": "node",
                "lat": 35.6586,
                "lon": 139.7454,
                "tags": {"man_made": "tower", "name": "タワー"},
            }
        ]
    }
    monkeypatch.setattr(
        main.requests, "post", lambda *a, **k: FakeResponse(payload)
    )

    candidates = main.overpass_search(35.6812, 139.7671, ["man_made=tower"])
    assert len(candidates) == 1
    assert candidates[0]["is_high_building"] is True


def test_overpass_search_handles_request_error(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(main.requests, "post", boom)
    assert main.overpass_search(35.0, 139.0, ["amenity=cafe"]) == []


def test_overpass_timeout_from_env(monkeypatch):
    captured = {}

    def fake_post(url, data=None, headers=None, timeout=None):
        captured["timeout"] = timeout
        return FakeResponse({"elements": []})

    monkeypatch.setattr(main, "OVERPASS_TIMEOUT_SEC", 42)
    monkeypatch.setattr(main.requests, "post", fake_post)

    main.overpass_search(35.0, 139.0, ["amenity=cafe"])
    assert captured["timeout"] == 42


@pytest.mark.skipif(
    os.getenv("OVERPASS_TIMEOUT_SEC") is not None,
    reason="OVERPASS_TIMEOUT_SEC が環境変数で上書きされている",
)
def test_overpass_default_timeout_covers_public_latency():
    """公開 Overpass の実測 40〜53 秒をカバーする既定値であること（2026-12-08）。"""
    assert main.OVERPASS_TIMEOUT_SEC >= 60
    assert main.OVERPASS_QUERY_TIMEOUT == main.OVERPASS_TIMEOUT_SEC - 5


def test_overpass_falls_back_to_secondary(monkeypatch):
    calls = []
    payload = {
        "elements": [
            {
                "type": "node",
                "lat": 35.0,
                "lon": 139.0,
                "tags": {"amenity": "cafe", "name": "予備で取得"},
            }
        ]
    }

    def fake_post(url, data=None, headers=None, timeout=None):
        calls.append(url)
        if len(calls) == 1:
            raise RuntimeError("503 Service Unavailable")
        return FakeResponse(payload)

    monkeypatch.setattr(main.requests, "post", fake_post)

    candidates = main.overpass_search(35.0, 139.0, ["amenity=cafe"])

    assert len(calls) == 2
    assert calls[0] == main.OVERPASS_ENDPOINTS[0]
    assert calls[1] == main.OVERPASS_ENDPOINTS[1]
    assert candidates[0]["name"] == "予備で取得"


def test_overpass_uses_osm_headers(monkeypatch):
    captured = {}

    def fake_post(url, data=None, headers=None, timeout=None):
        captured["headers"] = headers
        return FakeResponse({"elements": []})

    monkeypatch.setattr(main.requests, "post", fake_post)
    main.overpass_search(35.0, 139.0, ["amenity=cafe"])

    assert captured["headers"] == main.OSM_HEADERS
    assert "example.com" not in captured["headers"]["User-Agent"]


def test_overpass_with_meta_records_diagnostics_and_cache(monkeypatch):
    payload = {
        "elements": [
            {
                "type": "node",
                "lat": 35.0,
                "lon": 139.0,
                "tags": {"amenity": "cafe", "name": "Cafe"},
            }
        ]
    }
    calls = []

    def fake_post(url, data=None, headers=None, timeout=None):
        calls.append(url)
        return FakeResponse(payload)

    monkeypatch.setattr(main, "OVERPASS_ENDPOINTS", ["http://test/api"])
    monkeypatch.setattr(main, "_OVERPASS_PREFERRED_ENDPOINT", 0)
    monkeypatch.setattr(main, "_OVERPASS_CACHE", {})
    monkeypatch.setattr(main, "OVERPASS_CACHE_TTL_SEC", 60)
    monkeypatch.setattr(main.requests, "post", fake_post)

    candidates, meta = main.overpass_search_with_meta(
        35.0, 139.0, ["amenity=cafe"], use_cache=True, sticky=False
    )

    assert candidates[0]["name"] == "Cafe"
    assert meta["endpoint"] == "http://test/api"
    assert meta["status_code"] == 200
    assert meta["element_count"] == 1
    assert meta["cache_hit"] is False
    assert meta["elapsed_ms"] >= 0
    assert len(meta["attempts"]) == 1

    # 2回目は同じ地点・タグなのでキャッシュから返る
    candidates2, meta2 = main.overpass_search_with_meta(
        35.0, 139.0, ["amenity=cafe"], use_cache=True, sticky=False
    )
    assert candidates2[0]["name"] == "Cafe"
    assert meta2["cache_hit"] is True
    assert len(calls) == 1


# ==============================================================================
# rank_candidates
# ==============================================================================

def _candidate(name, bearing, distance, amenity="cafe"):
    return {
        "name": name,
        "bearing": bearing,
        "distance_meters": distance,
        "tags": {"amenity": amenity},
    }


def test_rank_candidates_prefers_matching_relative_direction():
    analysis = {
        "directions": [{"category": "relative", "key": "front_right", "vector": [1, 1]}],
        "expanded_tags": ["amenity=cafe"],
        "feature_keywords": ["カフェ"],
    }
    candidates = [
        _candidate("左斜め前", bearing=315, distance=50),
        _candidate("右斜め前", bearing=45, distance=100),
    ]

    ranked = main.rank_candidates(candidates, analysis, facing="north")

    assert ranked[0]["name"] == "右斜め前"
    assert ranked[0]["direction_score"] == 1.0
    assert ranked[1]["direction_score"] == 0.0
    assert ranked[0]["score"] > ranked[1]["score"]


def test_rank_candidates_prefers_matching_cardinal_direction():
    analysis = {
        "directions": [{"category": "cardinal", "key": "north", "vector": [0, 1]}],
        "expanded_tags": [],
        "feature_keywords": [],
    }
    candidates = [
        _candidate("南", bearing=180, distance=50),
        _candidate("北", bearing=5, distance=120),
    ]

    ranked = main.rank_candidates(candidates, analysis, facing="north")
    assert ranked[0]["name"] == "北"


def test_rank_candidates_without_direction_is_neutral():
    analysis = {"directions": [], "expanded_tags": ["amenity=cafe"], "feature_keywords": []}
    candidates = [_candidate("近い", bearing=0, distance=50), _candidate("遠い", bearing=180, distance=400)]

    ranked = main.rank_candidates(candidates, analysis)
    assert ranked[0]["name"] == "近い"
    assert all(c["direction_score"] == 0.5 for c in ranked)


def test_rank_candidates_uses_search_tags():
    """expanded_tags が空でも、実際に Overpass へ渡した search_tags で一致評価する。"""
    analysis = {"directions": [], "expanded_tags": [], "feature_keywords": []}
    candidates = [
        {
            "name": "駅",
            "bearing": 0,
            "distance_meters": 100,
            "tags": {"railway": "station"},
        },
        {
            "name": "カフェ",
            "bearing": 0,
            "distance_meters": 100,
            "tags": {"amenity": "cafe"},
        },
    ]

    ranked = main.rank_candidates(
        candidates, analysis, search_tags=["railway=station", "public_transport=station"]
    )

    assert ranked[0]["name"] == "駅"
    assert ranked[0]["tag_score"] == 1.0
    assert ranked[1]["tag_score"] == 0.0


def test_rank_candidates_uses_facing_as_soft_prior():
    """方向表現が無くても facing に近い候補をわずかに優先する。"""
    analysis = {"directions": [], "expanded_tags": [], "feature_keywords": []}
    candidates = [
        _candidate("北", bearing=0, distance=100),
        _candidate("南", bearing=180, distance=100),
    ]

    ranked = main.rank_candidates(candidates, analysis, facing="north")

    assert ranked[0]["name"] == "北"
    assert ranked[0]["direction_score"] > ranked[1]["direction_score"]
    assert ranked[1]["direction_score"] == 0.0



# ==============================================================================
# build_geolocate_result の Overpass フォールバック
# ==============================================================================

def test_build_geolocate_result_falls_back_to_overpass(monkeypatch):
    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)

    overpass_candidates = [
        _candidate("カフェB", bearing=45, distance=120),
        _candidate("カフェA", bearing=315, distance=80),
    ]

    def fake_overpass_search(lat, lon, tags, **kwargs):
        return overpass_candidates, {"endpoint": "test"}

    monkeypatch.setattr(main, "overpass_search_with_meta", fake_overpass_search)

    analysis = {
        "resolved_entities": [],
        "expanded_tags": ["amenity=cafe"],
        "feature_keywords": [],
        "directions": [{"category": "cardinal", "key": "northeast", "vector": [1, 1]}],
    }

    result = main.build_geolocate_result(
        "北東のカフェは？", analysis, lat=35.6812, lon=139.7671, facing="north"
    )

    assert result["status"] == "overpass_success"
    assert result["found_target"]["name"] == "カフェB"
    assert len(result["candidates"]) == 2
    assert result["candidates"][0]["score"] >= result["candidates"][1]["score"]


def test_build_geolocate_result_no_overpass_without_location(monkeypatch):
    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)

    def fail(*args, **kwargs):  # pragma: no cover
        raise AssertionError("位置情報が無い場合は Overpass を呼ばない")

    monkeypatch.setattr(main, "overpass_search_with_meta", fail)

    analysis = {
        "resolved_entities": [],
        "expanded_tags": ["amenity=cafe"],
        "feature_keywords": [],
    }
    result = main.build_geolocate_result("カフェは？", analysis, lat=None, lon=None)

    assert result["status"] == "not_found"


# ==============================================================================
# is_in（包含エリア検索）
# ==============================================================================

def test_element_matches_tags_supports_key_value_and_key():
    tags = {"boundary": "national_park", "name": "知床国立公園"}
    assert main._element_matches_tags(tags, ["boundary=national_park"])
    assert main._element_matches_tags(tags, ["boundary"])
    assert not main._element_matches_tags(tags, ["leisure=park"])


def test_overpass_is_in_with_meta_fetches_center(monkeypatch):
    is_in_payload = {
        "elements": [
            {
                "type": "area",
                "id": 3605664674,
                "tags": {
                    "boundary": "national_park",
                    "name": "知床国立公園",
                    "wikidata": "Q739391",
                },
            },
            {
                "type": "area",
                "id": 3600382313,
                "tags": {"boundary": "administrative", "name": "日本"},
            },
        ]
    }
    detail_payload = {
        "elements": [
            {
                "type": "relation",
                "id": 5664674,
                "center": {"lat": 44.1764, "lon": 145.1899},
                "tags": {
                    "boundary": "national_park",
                    "name": "知床国立公園",
                    "wikidata": "Q739391",
                },
            }
        ]
    }
    queries = []

    def fake_post(url, data=None, headers=None, timeout=None):
        query = data["data"]
        queries.append(query)
        return FakeResponse(is_in_payload if "is_in(" in query else detail_payload)

    monkeypatch.setattr(main, "OVERPASS_ENDPOINTS", ["http://test/api"])
    monkeypatch.setattr(main, "_OVERPASS_PREFERRED_ENDPOINT", 0)
    monkeypatch.setattr(main.requests, "post", fake_post)

    candidates, meta = main.overpass_is_in_with_meta(
        44.16, 145.23, ["boundary=national_park", "boundary=protected_area"]
    )

    assert len(candidates) == 1
    assert candidates[0]["name"] == "知床国立公園"
    assert candidates[0]["contained"] is True
    assert candidates[0]["distance_meters"] == 0
    assert candidates[0]["center_distance_meters"] > 0
    assert "is_in(44.16,145.23)" in queries[0]
    assert "rel(5664674)" in queries[-1]
    assert meta["method"] == "is_in"


def test_build_geolocate_result_uses_is_in_for_enclosing_park(monkeypatch):
    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)
    monkeypatch.setattr(
        main,
        "overpass_search_with_meta",
        lambda *a, **k: ([], {"endpoint": "around", "element_count": 0}),
    )

    contained = {
        "name": "知床国立公園",
        "latitude": 44.1764,
        "longitude": 145.1899,
        "osm_class": "boundary",
        "osm_type": "national_park",
        "distance_meters": 4200,
        "bearing": 280,
        "vector_name": "西",
        "tags": {"boundary": "national_park", "wikidata": "Q739391"},
        "contained": True,
    }
    monkeypatch.setattr(
        main,
        "overpass_is_in_with_meta",
        lambda *a, **k: ([contained], {"endpoint": "isin", "method": "is_in"}),
    )

    analysis = {
        "resolved_entities": [],
        "expanded_tags": [],
        "feature_keywords": ["公園"],
        "directions": [],
    }
    result = main.build_geolocate_result(
        "この公園は何？", analysis, lat=44.16, lon=145.23
    )

    assert result["status"] == "overpass_success"
    assert result["found_target"]["name"] == "知床国立公園"
    assert result["overpass"]["method"] == "is_in"


def test_build_geolocate_result_skips_is_in_for_non_area_class(monkeypatch):
    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)
    monkeypatch.setattr(
        main,
        "overpass_search_with_meta",
        lambda *a, **k: ([], {"endpoint": "around", "element_count": 0}),
    )

    def fail(*args, **kwargs):  # pragma: no cover
        raise AssertionError("公園以外では is_in を呼ばない")

    monkeypatch.setattr(main, "overpass_is_in_with_meta", fail)

    analysis = {
        "resolved_entities": [],
        "expanded_tags": [],
        "feature_keywords": ["神社"],
        "directions": [],
    }
    result = main.build_geolocate_result(
        "この神社は何？", analysis, lat=35.0, lon=136.0
    )

    assert result["status"] == "not_found"
