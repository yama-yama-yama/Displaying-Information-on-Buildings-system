# -*- coding: utf-8 -*-
"""ローカル CSV とタグマージ (`feature_tags`) のテスト。"""

import feature_tags
import main


# ==============================================================================
# CSV 読み込み
# ==============================================================================

def test_load_tag_csv_reads_mapfeatures():
    rows = feature_tags.load_tag_csv(feature_tags.MAPFEATURES_CSV)
    assert rows
    assert all(isinstance(cls, str) and isinstance(value, str) for cls, value in rows)
    assert ("amenity", "cafe") in rows


def test_load_tag_csv_reads_high_buildings():
    rows = feature_tags.load_tag_csv(feature_tags.HIGH_BUILDINGS_CSV)
    assert ("man_made", "tower") in rows
    assert ("building", "office") in rows


def test_load_tag_csv_missing_file_returns_empty(tmp_path):
    assert feature_tags.load_tag_csv(str(tmp_path / "missing.csv")) == []


def test_load_high_building_tags_format():
    tags = feature_tags.load_high_building_tags()
    assert "man_made=tower" in tags
    assert all("=" in tag for tag in tags)


def test_is_high_building():
    assert feature_tags.is_high_building("man_made", "tower") is True
    assert feature_tags.is_high_building("building", "office") is True
    assert feature_tags.is_high_building("amenity", "cafe") is False


# ==============================================================================
# collect_search_tags
# ==============================================================================

def test_collect_search_tags_prioritizes_expanded_tags_and_dedupes():
    analysis = {"expanded_tags": ["amenity=cafe"], "feature_keywords": []}
    top_results = [
        {"class": "shop", "value": "bakery", "score": 0.9},
        {"class": "amenity", "value": "cafe", "score": 0.8},  # 重複
        {"class": "building", "value": "yes", "score": 0.2},  # しきい値未満
    ]

    tags = feature_tags.collect_search_tags(analysis, top_results=top_results)

    assert tags == ["amenity=cafe", "shop=bakery"]


def test_collect_search_tags_sorts_top_results_by_score():
    analysis = {"expanded_tags": [], "feature_keywords": []}
    top_results = [
        {"class": "a", "value": "low", "score": 0.6},
        {"class": "b", "value": "high", "score": 0.95},
    ]

    tags = feature_tags.collect_search_tags(analysis, top_results=top_results)
    assert tags == ["b=high", "a=low"]


def test_collect_search_tags_uses_embedded_top_results():
    analysis = {
        "expanded_tags": [],
        "feature_keywords": [],
        "top_results": [{"class": "amenity", "value": "cafe", "score": 0.9}],
    }
    assert feature_tags.collect_search_tags(analysis) == ["amenity=cafe"]


def test_collect_search_tags_supplements_high_buildings():
    analysis = {"expanded_tags": [], "feature_keywords": ["高いビル"]}
    tags = feature_tags.collect_search_tags(analysis)

    assert "building=office" in tags
    assert "building=apartments" in tags


def test_collect_search_tags_supplements_for_english():
    analysis = {"expanded_tags": [], "feature_keywords": [], "translated_en": "tall tower"}
    tags = feature_tags.collect_search_tags(analysis)
    assert "building=office" in tags


def test_collect_search_tags_no_supplement_for_cafe():
    analysis = {"expanded_tags": ["amenity=cafe"], "feature_keywords": ["カフェ"]}
    tags = feature_tags.collect_search_tags(analysis)

    assert tags == ["amenity=cafe"]
    assert "man_made=tower" not in tags


def test_collect_search_tags_raises_threshold_when_expanded_tags_exist():
    analysis = {"expanded_tags": ["leisure=stadium"], "feature_keywords": []}
    top_results = [
        {"class": "building", "value": "home", "score": 0.80},
        {"class": "building", "value": "stadium", "score": 1.0},
    ]

    tags = feature_tags.collect_search_tags(analysis, top_results=top_results)

    assert tags == ["leisure=stadium", "building=stadium"]
    assert "building=home" not in tags


def test_collect_search_tags_respects_max_tags():
    analysis = {"expanded_tags": ["amenity=cafe"], "feature_keywords": ["高層ビル"]}
    tags = feature_tags.collect_search_tags(analysis, max_tags=3)
    assert len(tags) == 3


# ==============================================================================
# build_geolocate_result との統合
# ==============================================================================

def test_build_geolocate_result_uses_merged_tags(monkeypatch):
    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)
    captured = {}

    def fake_overpass_search(lat, lon, tags, **kwargs):
        captured["tags"] = tags
        return ([{
            "name": "タワーA",
            "latitude": lat,
            "longitude": lon,
            "bearing": 0,
            "distance_meters": 100,
            "tags": {"man_made": "tower"},
        }], {"endpoint": "test"})

    monkeypatch.setattr(main, "overpass_search_with_meta", fake_overpass_search)

    analysis = {
        "resolved_entities": [],
        "expanded_tags": [],
        "feature_keywords": ["高層ビル"],
        "directions": [],
    }
    top_results = [{"class": "man_made", "value": "tower", "score": 0.9}]

    result = main.build_geolocate_result(
        "あの高層ビルは？", analysis, lat=35.0, lon=139.0, top_results=top_results
    )

    assert result["status"] == "overpass_success"
    # expanded_tags は空だが、top_results と high_buildings.csv がマージされる
    assert "man_made=tower" in captured["tags"]
    assert "building=office" in captured["tags"]
    assert result["search_tags"] == captured["tags"]


# ==============================================================================
# クラス語プロファイル
# ==============================================================================

def test_generic_search_profile_for_building_uses_building_yes():
    """「建物」は feature_keywords から落ちても質問文から補完する。"""
    assert main._generic_search_profile([], "この建物は何？") == ["building=yes"]


def test_generic_search_profile_for_retail():
    tags = main._generic_search_profile(["商業施設"], "この商業施設は何？")
    assert "building=retail" in tags
    assert "building=yes" in tags


def test_generic_search_profile_for_worship():
    tags = main._generic_search_profile(["神社"], "この神社は何？")
    assert tags[0] == "amenity=place_of_worship"
    assert "building=shrine" in tags


def test_generic_search_profile_none_for_station():
    assert main._generic_search_profile(["駅"], "この駅は何？") is None


def test_generic_search_profile_for_hospital_prioritizes_amenity():
    tags = main._generic_search_profile(["病院"], "この病院は何？")
    assert tags[0] == "amenity=hospital"
    assert "building=hospital" in tags


def test_generic_search_profile_for_school_prioritizes_building():
    tags = main._generic_search_profile(["学校"], "この学校は何？")
    assert tags[0] == "building=school"
    assert "amenity=school" in tags


def test_generic_search_profile_for_library():
    tags = main._generic_search_profile(["図書館"], "この図書館は何？")
    assert tags[0] == "amenity=library"


def test_generic_search_profile_for_public_building():
    tags = main._generic_search_profile(["公共施設"], "この公共施設は何？")
    assert tags[0] == "building=public"


def test_generic_search_profile_for_mountain():
    tags = main._generic_search_profile(["山"], "この山は何？")
    assert tags == ["natural=peak", "natural=volcano"]


def test_generic_search_profile_for_park_includes_national_park():
    tags = main._generic_search_profile(["公園"], "この公園は何？")
    assert tags[0] == "leisure=park"
    assert "boundary=national_park" in tags


def test_generic_search_profile_for_national_park():
    tags = main._generic_search_profile(["国立公園"], "この国立公園は何？")
    assert tags == ["leisure=park", "boundary=national_park"]


def test_generic_search_profile_for_bridge_from_question():
    """「橋」は feature_keywords から落ちるため、質問文から補完する。"""
    assert main._generic_search_profile([], "この橋は何？") == ["man_made=bridge"]


def test_generic_search_profile_for_castle_excludes_attraction():
    tags = main._generic_search_profile(["城"], "この城は何？")
    assert tags[0] == "historic=castle"
    assert "historic=fort" in tags
    assert "building=castle" in tags


def test_generic_search_profile_for_tower():
    tags = main._generic_search_profile(["塔"], "この塔は何？")
    assert tags[0] == "man_made=tower"
    assert "building=tower" in tags


def test_generic_search_profile_for_museum_and_art_museum():
    assert main._generic_search_profile(["博物館"], "この博物館は何？")[0] == "tourism=museum"
    assert main._generic_search_profile(["美術館"], "この美術館は何？")[0] == "tourism=museum"


def test_generic_search_profile_for_stadium():
    tags = main._generic_search_profile(["競技場"], "この競技場は何？")
    assert tags[0] == "leisure=stadium"


def test_generic_search_profile_for_dome_includes_building_stadium():
    """「ドーム」は building=stadium で描かれる施設（サンドーム福井など）も探す。"""
    tags = main._generic_search_profile(["ドーム"], "左前のドームの大きさは")
    assert tags[0] == "leisure=stadium"
    assert "building=stadium" in tags


def test_generic_profile_entry_ignores_direction_words():
    """「左前のドーム」でも方向詞を除いたクラス語でプロファイルを引く。"""
    analysis = {
        "directions": [
            {"category": "relative", "key": "front_left", "matched": "左前"}
        ]
    }
    content = main._content_feature_keywords(["左前", "ドーム"], analysis)
    assert content == ["ドーム"]

    keyword, tags = main._generic_profile_entry(content, "左前のドームの大きさは")
    assert keyword == "ドーム"
    assert "building=stadium" in tags


def test_content_feature_keywords_keeps_names_with_direction_kanji():
    """「南館」のような固有名詞の一部は方向詞として削らない。"""
    analysis = {"directions": []}
    assert main._content_feature_keywords(["南館"], analysis) == ["南館"]


def test_generic_search_profile_for_attraction_includes_theme_park():
    tags = main._generic_search_profile(["観光名所"], "この観光名所は何？")
    assert tags[0] == "tourism=attraction"
    assert "tourism=theme_park" in tags


def test_generic_search_profile_for_hotel():
    tags = main._generic_search_profile(["ホテル"], "このホテルは何？")
    assert tags[0] == "tourism=hotel"


def test_generic_profile_entry_returns_keyword():
    keyword, tags = main._generic_profile_entry(["観光名所"], "この観光名所は何？")
    assert keyword == "観光名所"
    assert tags[0] == "tourism=attraction"


def test_attraction_prefers_nearest_over_far_notable(monkeypatch):
    """「観光名所」では Wikidata 付きの遠隔候補より最寄りを選ぶ。"""
    near = {
        "name": "千葉周作修行之地",
        "distance_meters": 80,
        "bearing": 0,
        "tags": {"tourism": "attraction"},
    }
    far = {
        "name": "小山樋門",
        "distance_meters": 475,
        "bearing": 0,
        "tags": {"tourism": "attraction", "wikidata": "Q65962636"},
    }
    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)
    monkeypatch.setattr(
        main,
        "overpass_search_with_meta",
        lambda *a, **k: ([far, near], {"endpoint": "test"}),
    )

    analysis = {
        "resolved_entities": [],
        "expanded_tags": ["tourism=attraction"],
        "feature_keywords": ["観光名所"],
        "directions": [],
    }
    result = main.build_geolocate_result("この観光名所は何？", analysis, lat=35.0, lon=136.0)
    assert result["found_target"]["name"] == "千葉周作修行之地"


def test_generic_castle_prefers_wikidata_candidate(monkeypatch):
    """「城」の質問では、無名の城壁より Wikidata 付きの天守を優先する。"""
    named = {
        "name": "姫路城",
        "distance_meters": 334,
        "bearing": 0,
        "tags": {"historic": "castle", "building": "castle", "wikidata": "Q188754"},
    }
    wall = {
        "name": "名称不明の施設",
        "distance_meters": 261,
        "bearing": 0,
        "tags": {"historic": "castle", "barrier": "wall"},
    }
    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)

    def fake_overpass_search(lat, lon, tags, **kwargs):
        assert tags[0] == "historic=castle"
        assert "building=castle" in tags
        return ([wall, named], {"endpoint": "test"})

    monkeypatch.setattr(main, "overpass_search_with_meta", fake_overpass_search)

    analysis = {
        "resolved_entities": [],
        "expanded_tags": ["historic=castle"],
        "feature_keywords": ["城"],
        "directions": [],
    }
    result = main.build_geolocate_result("この城は何？", analysis, lat=34.84, lon=134.69)
    assert result["found_target"]["name"] == "姫路城"


def test_generic_keywords_include_mountain_park_bridge():
    assert {"山", "公園", "国立公園", "橋"} <= main.GENERIC_FEATURE_KEYWORDS


def test_build_geolocate_result_uses_mountain_tags(monkeypatch):
    captured = {}

    def fake_nominatim(*a, **k):
        captured["nominatim"] = True
        return None

    def fake_overpass_search(lat, lon, tags, **kwargs):
        captured["tags"] = tags
        return ([], {"endpoint": "test"})

    monkeypatch.setattr(main, "nominatim_search", fake_nominatim)
    monkeypatch.setattr(main, "overpass_search_with_meta", fake_overpass_search)

    analysis = {
        "resolved_entities": [],
        "expanded_tags": ["natural=peak"],
        "feature_keywords": ["山"],
        "directions": [],
    }
    main.build_geolocate_result("この山は何？", analysis, lat=36.4, lon=138.5)

    assert captured["tags"] == ["natural=peak", "natural=volcano"]
    assert "nominatim" not in captured


def test_generic_keywords_include_library_and_public():
    assert {"図書館", "公共施設"} <= main.GENERIC_FEATURE_KEYWORDS


def test_prefer_notable_candidates_prefers_wikidata():
    candidates = [
        {"name": "名称不明の施設", "tags": {"building": "yes"}},
        {"name": "有名な建物", "tags": {"building": "yes", "wikidata": "Q1"}},
    ]
    filtered = main._prefer_notable_candidates(candidates)
    assert [c["name"] for c in filtered] == ["有名な建物"]


def test_prefer_notable_candidates_falls_back_to_named():
    candidates = [
        {"name": "名称不明の施設", "tags": {"building": "yes"}},
        {"name": "商店", "tags": {"building": "yes", "name": "商店"}},
    ]
    filtered = main._prefer_notable_candidates(candidates)
    assert [c["name"] for c in filtered] == ["商店"]


def test_prefer_notable_candidates_falls_back_to_all():
    candidates = [{"name": "名称不明の施設", "tags": {"building": "yes"}}]
    assert main._prefer_notable_candidates(candidates) == candidates


def test_prioritize_station_tags_puts_station_first():
    tags = [
        "railway=station",
        "railway=tram_stop",
        "railway=halt",
        "public_transport=station",
        "office=transport",
    ]
    assert main._prioritize_station_tags(tags) == [
        "railway=station",
        "public_transport=station",
        "railway=halt",
        "railway=tram_stop",
        "office=transport",
    ]


def test_drop_bus_transport_candidates_removes_bus_station():
    """「駅」質問では、駅本体より近いバスターミナルを除外する（lm-059 の回帰）。"""
    candidates = [
        {
            "name": "宮崎駅バスセンター",
            "distance_meters": 71,
            "tags": {"amenity": "bus_station", "public_transport": "station"},
        },
        {
            "name": "宮崎駅",
            "distance_meters": 125,
            "tags": {"railway": "station", "public_transport": "station"},
        },
    ]
    filtered = main._drop_bus_transport_candidates(candidates, "この駅は何？")
    assert [c["name"] for c in filtered] == ["宮崎駅"]


def test_drop_bus_transport_candidates_removes_bus_stop():
    candidates = [
        {"name": "バス停", "tags": {"highway": "bus_stop"}},
        {"name": "駅", "tags": {"railway": "station"}},
    ]
    filtered = main._drop_bus_transport_candidates(candidates, "正面の駅は？")
    assert [c["name"] for c in filtered] == ["駅"]


def test_drop_bus_transport_candidates_keeps_bus_when_requested():
    candidates = [
        {"name": "宮崎駅バスセンター", "tags": {"amenity": "bus_station"}},
        {"name": "宮崎駅", "tags": {"railway": "station"}},
    ]
    assert main._drop_bus_transport_candidates(candidates, "バス停はどこ？") == candidates


def test_drop_bus_transport_candidates_keeps_bus_without_railway():
    candidates = [{"name": "バスセンター", "tags": {"amenity": "bus_station"}}]
    assert main._drop_bus_transport_candidates(candidates, "この駅は？") == candidates


def test_build_geolocate_result_generic_building_filters_unnamed(monkeypatch):
    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)
    captured = {}

    def fake_overpass_search(lat, lon, tags, **kwargs):
        captured["tags"] = tags
        return ([
            {
                "name": "名称不明の施設",
                "latitude": lat,
                "longitude": lon,
                "bearing": 0,
                "distance_meters": 10,
                "tags": {"building": "yes"},
            },
            {
                "name": "市役所",
                "latitude": lat,
                "longitude": lon,
                "bearing": 0,
                "distance_meters": 200,
                "tags": {"building": "yes", "wikidata": "Q1", "name": "市役所"},
            },
        ], {"endpoint": "test"})

    monkeypatch.setattr(main, "overpass_search_with_meta", fake_overpass_search)

    analysis = {
        "resolved_entities": [],
        "expanded_tags": [],
        "feature_keywords": [],
        "directions": [],
    }
    result = main.build_geolocate_result(
        "この建物は何？", analysis, lat=35.0, lon=139.0
    )

    assert captured["tags"] == ["building=yes"]
    assert result["found_target"]["name"] == "市役所"


def test_build_geolocate_result_skips_nominatim_for_retail(monkeypatch):
    called = {"nominatim": False}

    def fake_nominatim(*a, **k):
        called["nominatim"] = True
        return None

    monkeypatch.setattr(main, "nominatim_search", fake_nominatim)
    monkeypatch.setattr(
        main,
        "overpass_search_with_meta",
        lambda lat, lon, tags, **kwargs: ([], {"endpoint": "test"}),
    )

    analysis = {
        "resolved_entities": [],
        "expanded_tags": [],
        "feature_keywords": ["商業施設"],
        "directions": [],
    }
    main.build_geolocate_result(
        "この商業施設は何？", analysis, lat=35.0, lon=139.0
    )

    assert called["nominatim"] is False


# ==============================================================================
# 同クラス密集時の曖昧判定（P3）
# ==============================================================================

def _cand(name, distance, score, osm_class="tourism", osm_type="attraction",
          vector_name="north"):
    return {
        "name": name,
        "distance_meters": distance,
        "score": score,
        "osm_class": osm_class,
        "osm_type": osm_type,
        "vector_name": vector_name,
    }


def test_detect_ambiguity_flags_same_class_nearby():
    candidates = [
        _cand("Indian rhinoceros", 38, 0.908),
        _cand("Chital deer", 118, 0.905),
    ]
    result = main.detect_ambiguity(candidates)

    assert result["is_ambiguous"] is True
    assert [c["name"] for c in result["candidates"]] == [
        "Indian rhinoceros",
        "Chital deer",
    ]


def test_detect_ambiguity_ignores_score_gap():
    candidates = [
        _cand("A", 38, 0.908),
        _cand("B", 100, 0.700),
    ]
    assert main.detect_ambiguity(candidates)["is_ambiguous"] is False


def test_detect_ambiguity_ignores_distance_gap():
    candidates = [
        _cand("A", 38, 0.908),
        _cand("B", 400, 0.905),
    ]
    assert main.detect_ambiguity(candidates)["is_ambiguous"] is False


def test_detect_ambiguity_ignores_different_class():
    candidates = [
        _cand("A", 92, 0.929, osm_class="railway", osm_type="station"),
        _cand("B", 94, 0.891, osm_class="railway", osm_type="halt"),
    ]
    assert main.detect_ambiguity(candidates)["is_ambiguous"] is False


def test_detect_ambiguity_merges_same_name_and_promotes_next():
    """同名2件をまとめ、3番目に隠れていた正解を候補に出す（lm-031 の回帰）。"""
    candidates = [
        _cand("秋葉古道", 106, 0.899, vector_name="east"),
        _cand("秋葉古道", 40, 0.897, vector_name="north"),
        _cand("片倉南原お堂の桜", 173, 0.868, vector_name="southeast"),
    ]
    result = main.detect_ambiguity(candidates)

    assert result["is_ambiguous"] is True
    assert [c["name"] for c in result["candidates"]] == [
        "秋葉古道",
        "片倉南原お堂の桜",
    ]


def test_detect_ambiguity_single_distinct_candidate():
    candidates = [
        _cand("秋葉古道", 106, 0.899),
        _cand("秋葉古道", 40, 0.897),
    ]
    assert main.detect_ambiguity(candidates)["is_ambiguous"] is False


def test_detect_ambiguity_skips_unnamed_candidates():
    candidates = [
        _cand("", 10, 0.9),
        _cand("A", 20, 0.9),
    ]
    assert main.detect_ambiguity(candidates)["is_ambiguous"] is False


def test_build_geolocate_result_includes_ambiguity(monkeypatch):
    monkeypatch.setattr(main, "nominatim_search", lambda *a, **k: None)

    def fake_overpass_search(lat, lon, tags, **kwargs):
        return ([
            {
                "name": "アイファー（爬虫類生態館）",
                "latitude": lat,
                "longitude": lon,
                "bearing": 30,
                "distance_meters": 66,
                "osm_class": "tourism",
                "osm_type": "attraction",
                "tags": {"tourism": "attraction", "name": "アイファー（爬虫類生態館）"},
            },
            {
                "name": "サイ舎",
                "latitude": lat,
                "longitude": lon,
                "bearing": 40,
                "distance_meters": 13,
                "osm_class": "tourism",
                "osm_type": "attraction",
                "tags": {"tourism": "attraction", "name": "サイ舎"},
            },
        ], {"endpoint": "test"})

    monkeypatch.setattr(main, "overpass_search_with_meta", fake_overpass_search)

    analysis = {
        "resolved_entities": [],
        "expanded_tags": [],
        "feature_keywords": [],
        "directions": [],
    }
    result = main.build_geolocate_result(
        "この建物は何？", analysis, lat=35.0, lon=139.0
    )

    assert result["ambiguity"]["is_ambiguous"] is True
    assert len(result["ambiguity"]["candidates"]) == 2
    # 採点対象（found_target）は従来どおり先頭候補のまま
    assert result["found_target"] is result["candidates"][0]

