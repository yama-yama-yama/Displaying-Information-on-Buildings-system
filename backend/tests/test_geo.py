# -*- coding: utf-8 -*-
"""座標計算ヘルパーと build_geolocate_result のテスト。"""

import json
import os

import main


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


# ==============================================================================
# 距離・方角
# ==============================================================================

def test_haversine_known_distance():
    """東京駅付近と東京タワー付近の距離はおよそ 2.7km。"""
    distance = main.haversine(35.6812, 139.7671, 35.6586, 139.7454)
    assert 2000 < distance < 4000


def test_haversine_zero_for_same_point():
    assert main.haversine(35.0, 139.0, 35.0, 139.0) == 0


def test_calculate_bearing_cardinal():
    assert main.calculate_bearing(0.0, 0.0, 1.0, 0.0) == 0.0      # 北
    assert round(main.calculate_bearing(0.0, 0.0, 0.0, 1.0)) == 90  # 東
    assert round(main.calculate_bearing(0.0, 0.0, -1.0, 0.0)) == 180  # 南
    assert round(main.calculate_bearing(0.0, 0.0, 0.0, -1.0)) == 270  # 西


def test_vector_to_cardinal():
    assert main.vector_to_cardinal(0) == "北"
    assert main.vector_to_cardinal(45) == "北東"
    assert main.vector_to_cardinal(90) == "東"
    assert main.vector_to_cardinal(180) == "南"
    assert main.vector_to_cardinal(270) == "西"
    assert main.vector_to_cardinal(350) == "北"  # ラップ


# ==============================================================================
# build_geolocate_result
# ==============================================================================

def test_build_geolocate_result_success(monkeypatch):
    monkeypatch.setattr(
        main,
        "nominatim_search",
        lambda *a, **k: {
            "lat": "35.658000",
            "lon": "139.745000",
            "display_name": "スターバックス 渋谷店, 渋谷区, 東京都, 日本",
            "class": "amenity",
            "type": "cafe",
        },
    )
    analysis = {
        "resolved_entities": [{"matched_name": "スターバックス"}],
        "expanded_tags": ["amenity=cafe"],
        "feature_keywords": ["スタバ"],
    }

    result = main.build_geolocate_result(
        "スタバはどこ？", analysis, lat=35.6812, lon=139.7671
    )

    assert result["status"] == "geocode_success"
    target = result["found_target"]
    assert target["name"] == "スターバックス 渋谷店"
    assert target["latitude"] == 35.658
    assert target["longitude"] == 139.745
    assert target["distance_meters"] is not None
    assert target["bearing"] is not None
    assert target["vector_name"] is not None
    assert result["candidates"][0] is target


def test_build_geolocate_result_not_found(monkeypatch):
    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)
    analysis = {"resolved_entities": [], "expanded_tags": [], "feature_keywords": []}

    result = main.build_geolocate_result("こんにちは", analysis, lat=None, lon=None)

    assert result["status"] == "not_found"
    assert result["found_target"] is None
    assert result["candidates"] == []


def test_build_geolocate_result_uses_feature_keywords(monkeypatch):
    """固有名詞が無い場合は feature_keywords で検索する。"""
    captured = {}

    def fake_search(query, lat=None, lon=None):
        captured["query"] = query
        return None

    monkeypatch.setattr(main, "nominatim_search", fake_search)
    analysis = {
        "resolved_entities": [],
        "expanded_tags": ["amenity=cafe"],
        "feature_keywords": ["カフェ", "駅前"],
    }

    main.build_geolocate_result("カフェはどこ？", analysis, lat=None, lon=None)
    assert captured["query"] == "カフェ 駅前"


def test_build_geolocate_result_finds_sandome(monkeypatch):
    """実解析相当の疎なタグから、ドーム→building=stadium でサンドーム福井を特定できる。

    解析パイプラインは「ドーム」に対して ``leisure=stadium`` しか返さないが、
    サンドーム福井は ``building=stadium`` で描かれている。クラス語プロファイルで
    ``building=stadium`` を補えることを検証する（手動で expanded_tags に足さない）。
    """
    fixture_path = os.path.join(
        os.path.dirname(__file__), "fixtures", "overpass_sandome.json"
    )
    with open(fixture_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)
    monkeypatch.setattr(main.requests, "post", lambda *a, **k: FakeResponse(payload))

    analysis = {
        "resolved_entities": [],
        "expanded_tags": ["leisure=stadium"],
        "feature_keywords": ["左前", "ドーム"],
        "directions": [
            {"category": "relative", "key": "front_left", "matched": "左前"}
        ],
    }

    result = main.build_geolocate_result(
        "左前のドームの大きさは",
        analysis,
        lat=35.93195159457257,
        lon=136.184824593492,
        facing="southwest",
    )

    assert "building=stadium" in result["search_tags"]
    assert result["status"] == "overpass_success"
    target = result["found_target"]
    assert target["name"] == "サンドーム福井"
    assert 170 <= target["distance_meters"] <= 190


class FakeTextResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        pass


OSM_MAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="test">
  <node id="1" lat="35.9305000" lon="136.1857000"/>
  <node id="2" lat="35.9307000" lon="136.1859000"/>
  <node id="3" lat="35.9305100" lon="136.1857100"/>
  <way id="523336150">
    <nd ref="1"/>
    <nd ref="2"/>
    <tag k="building" v="stadium"/>
    <tag k="name" v="サンドーム福井"/>
  </way>
  <node id="4" lat="35.9305200" lon="136.1857200">
    <tag k="amenity" v="cafe"/>
    <tag k="name" v="関係ないカフェ"/>
  </node>
</osm>
"""


def test_parse_osm_map_elements_matches_tags_and_centers_ways():
    elements = main._parse_osm_map_elements(OSM_MAP_XML, ["building=stadium"])

    assert len(elements) == 1
    element = elements[0]
    assert element["type"] == "way"
    assert element["id"] == 523336150
    assert element["tags"]["name"] == "サンドーム福井"
    assert abs(element["center"]["lat"] - 35.9306) < 1e-6
    assert abs(element["center"]["lon"] - 136.1858) < 1e-6


def test_overpass_search_falls_back_to_osm_api(monkeypatch):
    """公開 Overpass が落ちていても OSM map API で候補を取得できる。"""

    def fail_post(*args, **kwargs):
        raise RuntimeError("overpass down")

    monkeypatch.setattr(main.requests, "post", fail_post)
    monkeypatch.setattr(
        main.requests, "get", lambda *a, **k: FakeTextResponse(OSM_MAP_XML)
    )
    monkeypatch.setattr(main, "OSM_API_FALLBACK", True)
    monkeypatch.setattr(main, "OSM_API_FIRST", False)
    monkeypatch.setattr(main, "_OVERPASS_CACHE", {})

    candidates, meta = main.overpass_search_with_meta(
        35.9306,
        136.1858,
        ["building=stadium"],
        radius=500,
        use_cache=False,
        sticky=False,
    )

    assert meta["source"] == "osm_api"
    assert meta["status_code"] == 200
    assert [c["name"] for c in candidates] == ["サンドーム福井"]


def test_osm_api_first_skips_overpass(monkeypatch):
    """OSM_API_FIRST が有効なら Overpass を呼ばず OSM API を使う。"""

    def fail_post(*args, **kwargs):
        raise AssertionError("Overpass should not be called")

    monkeypatch.setattr(main.requests, "post", fail_post)
    monkeypatch.setattr(
        main.requests, "get", lambda *a, **k: FakeTextResponse(OSM_MAP_XML)
    )
    monkeypatch.setattr(main, "OSM_API_FALLBACK", True)
    monkeypatch.setattr(main, "OSM_API_FIRST", True)
    monkeypatch.setattr(main, "_OVERPASS_CACHE", {})

    candidates, meta = main.overpass_search_with_meta(
        35.9306,
        136.1858,
        ["building=stadium"],
        radius=500,
        use_cache=False,
        sticky=False,
    )

    assert meta["source"] == "osm_api"
    assert [c["name"] for c in candidates] == ["サンドーム福井"]

