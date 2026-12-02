# -*- coding: utf-8 -*-
"""llm_qa のテスト。

Gemini / gTTS は外部通信するためモック化する。
"""

import os
import sys
import types

import pytest

import llm_qa


@pytest.fixture(autouse=True)
def _clear_llm_env(monkeypatch):
    """テスト間でプロバイダ設定が漏れないようにする。"""
    for name in (
        "LLM_PROVIDER",
        "LLM_WEB_SEARCH",
        "OPENAI_TIMEOUT",
        "OPENAI_MAX_RETRIES",
        "OPENAI_RETRY_BACKOFF_SEC",
    ):
        monkeypatch.delenv(name, raising=False)


# ==============================================================================
# build_prompt: geolocate_result のキー参照
# ==============================================================================

def _geolocate_result(status, **overrides):
    base = {
        "status": status,
        "found_target": {
            "name": "東京タワー",
            "latitude": 35.6586,
            "longitude": 139.7454,
            "osm_class": "man_made",
            "osm_type": "tower",
            "distance_meters": 820,
            "bearing": 18,
            "vector_name": "北",
            "display_name": "東京タワー, 港区, 東京都, 日本",
            "height": "333",
        },
        "candidates": [],
    }
    base.update(overrides)
    return base


def test_build_prompt_uses_found_target_on_geocode_success():
    """status=geocode_success でも found_target から建物情報を読むこと（バグ修正の回帰テスト）。"""
    prompt = llm_qa.build_prompt(_geolocate_result("geocode_success"), "あの塔は何？")

    assert "名称: 東京タワー" in prompt
    assert "35.6586" in prompt
    assert "約 820m" in prompt
    assert "北 (18°)" in prompt
    assert "情報が不足" not in prompt


def test_build_prompt_supports_overpass_success():
    prompt = llm_qa.build_prompt(_geolocate_result("overpass_success"), "あの塔は何？")

    assert "名称: 東京タワー" in prompt
    assert "高さ: 333" in prompt


def test_build_prompt_supports_legacy_result_key():
    """旧形式（result キー）でも後方互換で読めること。"""
    legacy = {
        "status": "geocode_success",
        "result": {"name": "旧形式ビル", "latitude": 1.0, "longitude": 2.0},
    }
    prompt = llm_qa.build_prompt(legacy, "これは？")

    assert "名称: 旧形式ビル" in prompt


def test_build_prompt_not_found():
    prompt = llm_qa.build_prompt({"status": "not_found"}, "どこ？")
    assert "情報が不足" in prompt


def test_build_prompt_includes_location_and_facing():
    prompt = llm_qa.build_prompt(
        {"status": "not_found"},
        "どこ？",
        current_location=(35.0, 139.0),
        facing="north",
    )
    assert "現在地: 緯度 35.0, 経度 139.0" in prompt
    assert "向いている方角: north" in prompt


def test_build_prompt_empty_result():
    prompt = llm_qa.build_prompt(None, "どこ？")
    assert "情報が不足" in prompt


def test_build_prompt_separates_volatile_tags_into_reference_block():
    """営業時間・料金・階数・電話は「参考情報」に分離し、断言させない。"""
    result = _geolocate_result("overpass_success")
    result["found_target"]["tags"] = {
        "name": "東京タワー",
        "name:ja": "東京タワー",
        "tourism": "attraction",
        "wikidata": "Q185582",
        "start_date": "1958",
        "opening_hours": "Mo-Su 09:00-22:00",
        "charge": "1200 JPY",
        "building:levels": "16",
        "phone": "+81-3-3333-3333",
        "note": "編集者のメモ",
    }

    prompt = llm_qa.build_prompt(result, "あの塔は何？")

    assert "【地図データ上の参考情報（変更されている可能性あり）】" in prompt
    for line in (
        "- 営業時間: Mo-Su 09:00-22:00",
        "- 料金: 1200 JPY",
        "- 階数: 16",
        "- 電話: +81-3-3333-3333",
    ):
        assert line in prompt

    # 安定情報は【特定された建物】側のタグに残る
    stable_line = next(
        line for line in prompt.splitlines() if line.startswith("- その他のOSMタグ:")
    )
    assert "wikidata" in stable_line
    assert "tourism" in stable_line
    # 参考情報は安定情報ブロックに混ざらない
    assert "opening_hours" not in stable_line
    assert "building:levels" not in stable_line

    # 竣工年は安定情報として残る
    assert "- 竣工年/建造年: 1958" in prompt
    # 編集メモはプロンプトに出さない
    assert "編集者のメモ" not in prompt
    # 名称の重複出力を避ける
    assert '"name":' not in stable_line


def test_build_prompt_reference_block_only_when_success():
    prompt = llm_qa.build_prompt({"status": "not_found"}, "どこ？")
    assert "【地図データ上の参考情報（変更されている可能性あり）】" not in prompt


def test_build_prompt_instructs_not_to_assert_reference_values():
    """参考情報を現在の事実として断言しないよう、システムプロンプトで指示する。"""
    prompt = llm_qa.build_prompt(_geolocate_result("overpass_success"), "何時まで？")
    assert "現在の事実として断言せず" in prompt
    assert "推測して書かないでください" in prompt


def test_build_prompt_includes_ambiguity_block():
    """曖昧なときは候補を複数示し、断定しないよう指示する（P3）。"""
    ambiguity = {
        "is_ambiguous": True,
        "distance_threshold_m": 120,
        "score_threshold": 0.06,
        "candidates": [
            {
                "name": "アイファー（爬虫類生態館）",
                "distance_meters": 66,
                "vector_name": "northeast",
                "score": 0.932,
            },
            {
                "name": "サイ舎",
                "distance_meters": 13,
                "vector_name": "north",
                "score": 0.906,
            },
        ],
    }
    prompt = llm_qa.build_prompt(
        _geolocate_result("overpass_success", ambiguity=ambiguity), "この観光名所は何？"
    )

    assert "【特定された建物（暫定）】" in prompt
    assert "【候補が複数あります】" in prompt
    assert "アイファー（爬虫類生態館）（北東、約66m）" in prompt
    assert "サイ舎（北、約13m）" in prompt
    assert "先頭の候補に断定しないでください" in prompt


def test_build_prompt_omits_ambiguity_block_when_not_ambiguous():
    result = _geolocate_result(
        "overpass_success", ambiguity={"is_ambiguous": False, "candidates": []}
    )
    prompt = llm_qa.build_prompt(result, "この観光名所は何？")

    assert "【候補が複数あります】\n同じ種類の候補" not in prompt
    assert "【特定された建物（暫定）】" not in prompt
    assert "【特定された建物】" in prompt


def test_system_prompt_has_ambiguity_rule():
    assert "【候補が複数あります】がある場合は" in llm_qa.SYSTEM_PROMPT



# ==============================================================================
# load_gemini_api_key
# ==============================================================================

def test_load_gemini_api_key_prefers_env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "  env-key  ")
    assert llm_qa.load_gemini_api_key() == "env-key"


def test_load_gemini_api_key_falls_back_to_file(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    key_file = tmp_path / "api_KEY.txt"
    key_file.write_text("file-key\n", encoding="utf-8")

    assert llm_qa.load_gemini_api_key(path=str(key_file)) == "file-key"


def test_load_gemini_api_key_returns_none(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert llm_qa.load_gemini_api_key(path=str(tmp_path / "missing.txt")) is None


# ==============================================================================
# ask_gemini / answer_question
# ==============================================================================

def test_ask_gemini_without_key_raises(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(llm_qa, "DEFAULT_API_KEY_PATH", str(tmp_path / "missing.txt"))

    try:
        llm_qa.ask_gemini("hello")
    except RuntimeError as e:
        assert "API キー" in str(e)
    else:  # pragma: no cover
        raise AssertionError("RuntimeError が送出されるべき")


def test_ask_gemini_enables_google_search_grounding(monkeypatch):
    captured = {}

    class FakeResponse:
        text = "回答"

    class FakeModels:
        def generate_content(self, model, contents, config=None):
            captured.update(model=model, contents=contents, config=config)
            return FakeResponse()

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            captured["api_key"] = api_key
            captured["http_options"] = http_options
            self.models = FakeModels()

    class FakeConfig:
        def __init__(self, **kwargs):
            self.tools = kwargs.get("tools")
            self.thinking_config = kwargs.get("thinking_config")
            self.kwargs = kwargs

    class FakeTool:
        def __init__(self, google_search=None):
            self.google_search = google_search

    class FakeGoogleSearch:
        pass

    class FakeHttpRetryOptions:
        def __init__(self, attempts=None):
            self.attempts = attempts

    class FakeHttpOptions:
        def __init__(self, timeout=None, retry_options=None):
            self.timeout = timeout
            self.retry_options = retry_options

    class FakeThinkingConfig:
        def __init__(self, thinking_budget=None):
            self.thinking_budget = thinking_budget

    fake_google = types.ModuleType("google")
    fake_genai = types.ModuleType("google.genai")
    fake_types = types.ModuleType("google.genai.types")
    fake_genai.Client = FakeClient
    fake_genai.types = fake_types
    fake_google.genai = fake_genai
    fake_types.GenerateContentConfig = FakeConfig
    fake_types.Tool = FakeTool
    fake_types.GoogleSearch = FakeGoogleSearch
    fake_types.HttpOptions = FakeHttpOptions
    fake_types.HttpRetryOptions = FakeHttpRetryOptions
    fake_types.ThinkingConfig = FakeThinkingConfig

    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", fake_types)

    assert llm_qa.ask_gemini("質問", api_key="k", model="m") == "回答"
    assert captured["model"] == "m"
    assert captured["contents"] == "質問"
    assert isinstance(captured["config"], FakeConfig)
    assert len(captured["config"].tools) == 1
    assert isinstance(captured["config"].tools[0].google_search, FakeGoogleSearch)
    # タイムアウトとリトライが SDK に渡っていること
    assert captured["http_options"].timeout == llm_qa.LLM_TIMEOUT_MS
    assert captured["http_options"].retry_options.attempts == 2
    # 既定では thinking_config を送らない（モデル非対応の 400 を避ける）
    assert captured["config"].thinking_config is None


def test_answer_question_builds_prompt_and_audio(monkeypatch):
    monkeypatch.setattr(
        llm_qa,
        "ask_llm",
        lambda prompt, api_key=None, model=None, web_search=None: "回答です",
    )
    saved = {}

    def fake_tts(text, output_path=None, lang="ja"):
        saved["text"] = text
        saved["output_path"] = output_path
        return output_path

    monkeypatch.setattr(llm_qa, "text_to_speech", fake_tts)

    result = llm_qa.answer_question(
        _geolocate_result("geocode_success"),
        "あの塔は何？",
        generate_audio=True,
        audio_path="out.mp3",
    )

    assert result["answer"] == "回答です"
    assert result["audio_path"] == "out.mp3"
    assert saved["text"] == "回答です"
    assert "東京タワー" in result["prompt"]


def test_answer_question_without_audio(monkeypatch):
    monkeypatch.setattr(
        llm_qa,
        "ask_llm",
        lambda prompt, api_key=None, model=None, web_search=None: "回答です",
    )

    def fail_tts(*args, **kwargs):  # pragma: no cover
        raise AssertionError("generate_audio=False では呼ばれない")

    monkeypatch.setattr(llm_qa, "text_to_speech", fail_tts)

    result = llm_qa.answer_question(_geolocate_result("geocode_success"), "質問")
    assert result["audio_path"] is None


# ==============================================================================
# text_to_speech: 古い音声ファイルの削除
# ==============================================================================

class FakeGtts:
    def __init__(self, text, lang="ja"):
        self.text = text
        self.lang = lang

    def save(self, path):
        with open(path, "wb") as f:
            f.write(b"new-audio")


def test_text_to_speech_removes_previous_audio_files(monkeypatch, tmp_path):
    monkeypatch.delenv(llm_qa.BLOB_TOKEN_ENV, raising=False)
    old_audio_1 = tmp_path / "answer_old1.mp3"
    old_audio_1.write_bytes(b"old1")
    old_audio_2 = tmp_path / "answer_old2.mp3"
    old_audio_2.write_bytes(b"old2")
    unrelated = tmp_path / "keep.txt"
    unrelated.write_text("keep", encoding="utf-8")
    new_audio = tmp_path / "answer_new.mp3"

    monkeypatch.setattr(llm_qa, "gTTS", FakeGtts)

    result = llm_qa.text_to_speech("新しい音声", output_path=str(new_audio))

    assert result == str(new_audio)
    assert new_audio.read_bytes() == b"new-audio"
    # 直前に生成された音声を含め、古い生成物は残らない
    assert not old_audio_1.exists()
    assert not old_audio_2.exists()
    # 生成音声以外のファイルは削除しない
    assert unrelated.exists()


def test_text_to_speech_keeps_previous_audio_when_save_fails(monkeypatch, tmp_path):
    monkeypatch.delenv(llm_qa.BLOB_TOKEN_ENV, raising=False)
    old_audio = tmp_path / "answer_old.mp3"
    old_audio.write_bytes(b"old")

    class FailingGtts:
        def __init__(self, text, lang="ja"):
            pass

        def save(self, path):
            raise RuntimeError("save failed")

    monkeypatch.setattr(llm_qa, "gTTS", FailingGtts)

    with pytest.raises(RuntimeError):
        llm_qa.text_to_speech("失敗", output_path=str(tmp_path / "answer_new.mp3"))

    # 新しい音声の保存に失敗した場合は、前の音声を残す
    assert old_audio.exists()


# ==============================================================================
# text_to_speech: Vercel Blob 保存
# ==============================================================================

def test_blob_storage_enabled_requires_token(monkeypatch):
    monkeypatch.delenv(llm_qa.BLOB_TOKEN_ENV, raising=False)
    assert llm_qa.blob_storage_enabled() is False

    monkeypatch.setenv(llm_qa.BLOB_TOKEN_ENV, "   ")
    assert llm_qa.blob_storage_enabled() is False

    monkeypatch.setenv(llm_qa.BLOB_TOKEN_ENV, "vercel_blob_rw_test")
    assert llm_qa.blob_storage_enabled() is True


def test_text_to_speech_saves_to_blob_when_token_is_set(monkeypatch, tmp_path):
    monkeypatch.setenv(llm_qa.BLOB_TOKEN_ENV, "vercel_blob_rw_test")
    monkeypatch.setattr(llm_qa.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(llm_qa, "gTTS", FakeGtts)

    blob_url = (
        "https://store.public.blob.vercel-storage.com/audio/answer_new.mp3"
    )
    captured = {}

    def fake_upload(path):
        captured["uploaded_path"] = path
        with open(path, "rb") as f:
            captured["content"] = f.read()
        return blob_url, "audio/answer_new.mp3"

    monkeypatch.setattr(llm_qa, "_upload_audio_to_blob", fake_upload)
    monkeypatch.setattr(
        llm_qa,
        "_remove_previous_blobs",
        lambda pathname: captured.update(cleanup_pathname=pathname),
    )

    result = llm_qa.text_to_speech("新しい音声")

    assert result == blob_url
    assert captured["content"] == b"new-audio"
    assert captured["cleanup_pathname"] == "audio/answer_new.mp3"
    # ローカルの一時ファイルはアップロード後に削除される
    assert not os.path.exists(captured["uploaded_path"])
    assert list(tmp_path.glob("answer_*.mp3")) == []


def test_text_to_speech_keeps_previous_blob_when_upload_fails(monkeypatch, tmp_path):
    monkeypatch.setenv(llm_qa.BLOB_TOKEN_ENV, "vercel_blob_rw_test")
    monkeypatch.setattr(llm_qa.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(llm_qa, "gTTS", FakeGtts)

    def fail_upload(path):
        raise RuntimeError("upload failed")

    cleanup_called = []
    monkeypatch.setattr(llm_qa, "_upload_audio_to_blob", fail_upload)
    monkeypatch.setattr(
        llm_qa,
        "_remove_previous_blobs",
        lambda pathname: cleanup_called.append(pathname),
    )

    with pytest.raises(RuntimeError):
        llm_qa.text_to_speech("失敗")

    # アップロードに失敗した場合は古い音声を消さず、一時ファイルだけ片付ける
    assert cleanup_called == []
    assert list(tmp_path.glob("answer_*.mp3")) == []


def test_upload_audio_to_blob_uses_private_access_by_default(monkeypatch, tmp_path):
    audio = tmp_path / "answer_x.mp3"
    audio.write_bytes(b"mp3-data")
    captured = {}
    monkeypatch.delenv(llm_qa.BLOB_ACCESS_ENV, raising=False)

    class FakeResult:
        url = "https://store.private.blob.vercel-storage.com/audio/answer_x.mp3"
        pathname = "audio/answer_x.mp3"

    class FakeBlob:
        def put_blob(self, pathname, body, **options):
            captured.update(pathname=pathname, body=body, options=options)
            return FakeResult()

    monkeypatch.setattr(llm_qa, "_load_blob_sdk", lambda: FakeBlob())

    url, pathname = llm_qa._upload_audio_to_blob(str(audio))

    assert url == FakeResult.url
    assert pathname == FakeResult.pathname
    assert captured["pathname"] == "audio/answer_x.mp3"
    assert captured["body"] == b"mp3-data"
    assert captured["options"]["access"] == "private"
    assert captured["options"]["content_type"] == "audio/mpeg"


def test_upload_audio_to_blob_supports_public_store(monkeypatch, tmp_path):
    audio = tmp_path / "answer_x.mp3"
    audio.write_bytes(b"mp3-data")
    captured = {}
    monkeypatch.setenv(llm_qa.BLOB_ACCESS_ENV, "public")

    class FakeResult:
        url = "https://store.public.blob.vercel-storage.com/audio/answer_x.mp3"
        pathname = "audio/answer_x.mp3"

    class FakeBlob:
        def put_blob(self, pathname, body, **options):
            captured.update(options)
            return FakeResult()

    monkeypatch.setattr(llm_qa, "_load_blob_sdk", lambda: FakeBlob())

    llm_qa._upload_audio_to_blob(str(audio))

    assert captured["access"] == "public"


def test_get_audio_from_blob_uses_private_access(monkeypatch):
    captured = {}

    class FakeMetadata:
        content_type = "audio/mpeg"

    class FakeResult:
        metadata = FakeMetadata()
        body = b"blob-audio"

    class FakeBlob:
        def get_blob(self, pathname, **options):
            captured.update(pathname=pathname, **options)
            return FakeResult()

    monkeypatch.setattr(llm_qa, "_load_blob_sdk", lambda: FakeBlob())
    monkeypatch.delenv(llm_qa.BLOB_ACCESS_ENV, raising=False)

    body, media_type = llm_qa.get_audio_from_blob("answer_x.mp3")

    assert body == b"blob-audio"
    assert media_type == "audio/mpeg"
    assert captured == {"pathname": "audio/answer_x.mp3", "access": "private"}


def test_get_audio_from_blob_converts_not_found_to_file_not_found(monkeypatch):
    class FakeBlob:
        class BlobNotFoundError(Exception):
            pass

        def get_blob(self, pathname, **options):
            raise self.BlobNotFoundError("not found")

    monkeypatch.setattr(llm_qa, "_load_blob_sdk", lambda: FakeBlob())

    with pytest.raises(FileNotFoundError):
        llm_qa.get_audio_from_blob("missing.mp3")


def test_remove_previous_blobs_deletes_only_old_files(monkeypatch):
    class FakeItem:
        def __init__(self, pathname):
            self.pathname = pathname

    class FakeBlob:
        def query_blobs(self, prefix=None):
            assert prefix == llm_qa.AUDIO_BLOB_PREFIX
            return [
                FakeItem("audio/answer_old1.mp3"),
                FakeItem("audio/answer_new.mp3"),
                FakeItem("audio/answer_old2.mp3"),
            ]

        def delete_blob(self, pathname):
            deleted.append(pathname)

    deleted = []
    monkeypatch.setattr(llm_qa, "_load_blob_sdk", lambda: FakeBlob())

    llm_qa._remove_previous_blobs("audio/answer_new.mp3")

    assert deleted == ["audio/answer_old1.mp3", "audio/answer_old2.mp3"]


# ==============================================================================
# OpenAI 互換 API
# ==============================================================================

class FakeHttpResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


def test_load_openai_config_returns_none_without_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert llm_qa.load_openai_config() is None


def test_load_openai_config_reads_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "  sk-test  ")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1/")
    monkeypatch.setenv("OPENAI_MODEL", "llama3")

    config = llm_qa.load_openai_config()

    assert config == {
        "api_key": "sk-test",
        "base_url": "http://localhost:11434/v1/",
        "model": "llama3",
    }


def test_load_openai_config_defaults(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)

    config = llm_qa.load_openai_config()
    assert config["base_url"] == llm_qa.DEFAULT_OPENAI_BASE_URL
    assert config["model"] == llm_qa.DEFAULT_OPENAI_MODEL


def test_load_openai_config_supports_api_base_alias(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_BASE", "http://example.test/v1")

    assert llm_qa.load_openai_config()["base_url"] == "http://example.test/v1"


def test_build_openai_endpoint():
    assert (
        llm_qa.build_openai_endpoint("http://localhost:11434/v1/")
        == "http://localhost:11434/v1/chat/completions"
    )
    # すでにフルパスの場合はそのまま使う
    assert (
        llm_qa.build_openai_endpoint("https://api.openai.com/v1/chat/completions")
        == "https://api.openai.com/v1/chat/completions"
    )
    # responses のフルパスからも chat を組み立てられる
    assert (
        llm_qa.build_openai_endpoint("https://api.openai.com/v1/responses")
        == "https://api.openai.com/v1/chat/completions"
    )


def test_build_openai_responses_endpoint():
    assert (
        llm_qa.build_openai_responses_endpoint("http://localhost:11434/v1/")
        == "http://localhost:11434/v1/responses"
    )
    assert (
        llm_qa.build_openai_responses_endpoint("https://api.openai.com/v1/responses")
        == "https://api.openai.com/v1/responses"
    )
    assert (
        llm_qa.build_openai_responses_endpoint(
            "https://api.openai.com/v1/chat/completions"
        )
        == "https://api.openai.com/v1/responses"
    )


def test_web_search_enabled_by_default(monkeypatch):
    monkeypatch.delenv("LLM_WEB_SEARCH", raising=False)
    assert llm_qa.web_search_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "off", "no", "FALSE"])
def test_web_search_can_be_disabled(monkeypatch, value):
    monkeypatch.setenv("LLM_WEB_SEARCH", value)
    assert llm_qa.web_search_enabled() is False


def _reset_responses_support(monkeypatch):
    monkeypatch.setattr(llm_qa, "_responses_supported", None)


def test_ask_openai_uses_web_search_tool_via_responses(monkeypatch):
    _reset_responses_support(monkeypatch)
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.update(url=url, json=json, headers=headers)
        return FakeHttpResponse(
            200,
            {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": "検索結果に基づく回答"}
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(llm_qa.requests, "post", fake_post)

    answer = llm_qa.ask_openai(
        "質問です",
        api_key="sk-test",
        base_url="http://localhost:11434/v1",
        model="llama3",
    )

    assert answer == "検索結果に基づく回答"
    assert captured["url"] == "http://localhost:11434/v1/responses"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["json"] == {
        "model": "llama3",
        "input": "質問です",
        "tools": [{"type": "web_search"}],
    }


def test_ask_openai_sends_chat_completions_request(monkeypatch):
    _reset_responses_support(monkeypatch)
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.update(url=url, json=json, headers=headers, timeout=timeout)
        return FakeHttpResponse(
            200, {"choices": [{"message": {"content": "  回答です  "}}]}
        )

    monkeypatch.setattr(llm_qa.requests, "post", fake_post)

    answer = llm_qa.ask_openai(
        "質問です",
        api_key="sk-test",
        base_url="http://localhost:11434/v1/",
        model="llama3",
        web_search=False,
    )

    assert answer == "回答です"
    assert captured["url"] == "http://localhost:11434/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["json"]["model"] == "llama3"
    assert captured["json"]["messages"] == [{"role": "user", "content": "質問です"}]
    assert "tools" not in captured["json"]


def test_ask_openai_falls_back_to_chat_when_responses_unsupported(monkeypatch):
    _reset_responses_support(monkeypatch)
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json})
        if url.endswith("/responses"):
            return FakeHttpResponse(404, {}, "not found")
        return FakeHttpResponse(200, {"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(llm_qa.requests, "post", fake_post)

    assert (
        llm_qa.ask_openai(
            "hello", api_key="sk-test", base_url="http://x/v1", model="m"
        )
        == "ok"
    )

    assert [c["url"] for c in calls] == [
        "http://x/v1/responses",
        "http://x/v1/chat/completions",
    ]
    # chat 側でも web_search ツールを付けて試す
    assert calls[1]["json"]["tools"] == [{"type": "web_search"}]


def test_ask_openai_chat_retries_without_tools(monkeypatch):
    _reset_responses_support(monkeypatch)
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json})
        if url.endswith("/responses"):
            return FakeHttpResponse(404, {}, "not found")
        if "tools" in (json or {}):
            return FakeHttpResponse(400, {}, "tools unsupported")
        return FakeHttpResponse(200, {"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(llm_qa.requests, "post", fake_post)

    assert (
        llm_qa.ask_openai(
            "hello", api_key="sk-test", base_url="http://x/v1", model="m"
        )
        == "ok"
    )

    assert len(calls) == 3
    assert calls[-1]["url"] == "http://x/v1/chat/completions"
    assert "tools" not in calls[-1]["json"]


def test_ask_openai_uses_config(monkeypatch):
    _reset_responses_support(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-config")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("OPENAI_MODEL", "model-x")

    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.update(url=url, json=json, headers=headers)
        return FakeHttpResponse(200, {"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(llm_qa.requests, "post", fake_post)

    assert llm_qa.ask_openai("hello", web_search=False) == "ok"
    assert captured["url"] == "https://api.example.com/v1/chat/completions"
    assert captured["json"]["model"] == "model-x"
    assert captured["headers"]["Authorization"] == "Bearer sk-config"


def test_ask_openai_without_key_raises(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(RuntimeError):
        llm_qa.ask_openai("hello")


def test_ask_openai_http_error_raises(monkeypatch):
    _reset_responses_support(monkeypatch)
    monkeypatch.setattr(
        llm_qa.requests,
        "post",
        lambda *a, **k: FakeHttpResponse(401, {}, "unauthorized"),
    )

    with pytest.raises(RuntimeError, match="401"):
        llm_qa.ask_openai("hello", api_key="sk-test", web_search=False)


def test_ask_openai_malformed_response_raises(monkeypatch):
    _reset_responses_support(monkeypatch)
    monkeypatch.setattr(
        llm_qa.requests,
        "post",
        lambda *a, **k: FakeHttpResponse(200, {"choices": []}),
    )

    with pytest.raises(RuntimeError):
        llm_qa.ask_openai("hello", api_key="sk-test", web_search=False)


# ==============================================================================
# detect_provider / ask_llm
# ==============================================================================

def test_detect_provider_auto_prefers_openai(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")

    assert llm_qa.detect_provider(path=str(tmp_path / "missing.txt")) == "openai"


def test_detect_provider_explicit_openai(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")

    assert llm_qa.detect_provider(path=str(tmp_path / "missing.txt")) == "openai"


def test_detect_provider_explicit_gemini(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")

    assert llm_qa.detect_provider(path=str(tmp_path / "missing.txt")) == "gemini"


def test_detect_provider_explicit_openai_without_key_returns_none(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")

    # 明示指定では別プロバイダに切り替えない
    assert llm_qa.detect_provider(path=str(tmp_path / "missing.txt")) is None


def test_detect_provider_uses_openai_without_gemini(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")

    assert llm_qa.detect_provider(path=str(tmp_path / "missing.txt")) == "openai"


def test_detect_provider_uses_api_key_file_as_gemini(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    key_file = tmp_path / "api_KEY.txt"
    key_file.write_text("file-key", encoding="utf-8")

    assert llm_qa.detect_provider(path=str(key_file)) == "gemini"


def test_detect_provider_returns_none(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    assert llm_qa.detect_provider(path=str(tmp_path / "missing.txt")) is None


def test_get_llm_info_openai(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://x/v1")
    monkeypatch.setenv("OPENAI_MODEL", "model-x")

    info = llm_qa.get_llm_info(path=str(tmp_path / "missing.txt"))

    assert info == {
        "provider": "openai",
        "model": "model-x",
        "base_url": "http://x/v1",
        "web_search": True,
    }
    assert "sk-secret" not in str(info)


def test_get_llm_info_gemini(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")

    info = llm_qa.get_llm_info(path=str(tmp_path / "missing.txt"))

    assert info["provider"] == "gemini"
    assert info["model"] == llm_qa.DEFAULT_MODEL
    assert info["base_url"] == "https://generativelanguage.googleapis.com"


def test_get_llm_info_none(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    info = llm_qa.get_llm_info(path=str(tmp_path / "missing.txt"))

    assert info == {
        "provider": None,
        "model": None,
        "base_url": None,
        "web_search": True,
    }


def test_ask_llm_dispatches_to_gemini(monkeypatch):
    monkeypatch.setattr(llm_qa, "detect_provider", lambda *a, **k: "gemini")
    captured = {}

    def fake_ask_gemini(prompt, api_key=None, model=None, web_search=None):
        captured.update(prompt=prompt, model=model, web_search=web_search)
        return f"gemini:{model}"

    monkeypatch.setattr(llm_qa, "ask_gemini", fake_ask_gemini)

    assert llm_qa.ask_llm("hello", model="m", web_search=True) == "gemini:m"
    assert captured == {"prompt": "hello", "model": "m", "web_search": True}


def test_ask_llm_dispatches_to_openai(monkeypatch):
    monkeypatch.setattr(llm_qa, "detect_provider", lambda *a, **k: "openai")
    monkeypatch.setattr(
        llm_qa,
        "load_openai_config",
        lambda: {"api_key": "k", "base_url": "http://x/v1", "model": "llama"},
    )
    captured = {}

    def fake_ask_openai(prompt, api_key=None, base_url=None, model=None, web_search=None):
        captured.update(
            prompt=prompt,
            api_key=api_key,
            base_url=base_url,
            model=model,
            web_search=web_search,
        )
        return "openai-answer"

    monkeypatch.setattr(llm_qa, "ask_openai", fake_ask_openai)

    assert llm_qa.ask_llm("hello") == "openai-answer"
    assert captured == {
        "prompt": "hello",
        "api_key": "k",
        "base_url": "http://x/v1",
        "model": "llama",
        "web_search": None,
    }


def test_ask_llm_openai_model_override(monkeypatch):
    monkeypatch.setattr(llm_qa, "detect_provider", lambda *a, **k: "openai")
    monkeypatch.setattr(
        llm_qa,
        "load_openai_config",
        lambda: {"api_key": "k", "base_url": "http://x/v1", "model": "llama"},
    )
    captured = {}
    monkeypatch.setattr(
        llm_qa,
        "ask_openai",
        lambda prompt, api_key=None, base_url=None, model=None, web_search=None: (
            captured.update(model=model) or "ok"
        ),
    )

    llm_qa.ask_llm("hello", model="override")
    assert captured["model"] == "override"


def test_ask_llm_without_provider_raises(monkeypatch):
    monkeypatch.setattr(llm_qa, "detect_provider", lambda *a, **k: None)

    with pytest.raises(RuntimeError, match="API キー"):
        llm_qa.ask_llm("hello")


def test_ask_llm_explicit_api_key_uses_gemini(monkeypatch):
    def fail_detect(*args, **kwargs):  # pragma: no cover
        raise AssertionError("api_key 明示時は detect_provider を呼ばない")

    monkeypatch.setattr(llm_qa, "detect_provider", fail_detect)
    monkeypatch.setattr(
        llm_qa,
        "ask_gemini",
        lambda prompt, api_key=None, model=None, web_search=None: f"gemini:{api_key}",
    )

    assert llm_qa.ask_llm("hello", api_key="explicit") == "gemini:explicit"


def test_ask_llm_auto_falls_back_to_gemini(monkeypatch):
    monkeypatch.setattr(llm_qa, "detect_provider", lambda *a, **k: "openai")
    monkeypatch.setattr(
        llm_qa,
        "load_openai_config",
        lambda: {"api_key": "k", "base_url": "http://x/v1", "model": "llama"},
    )
    monkeypatch.setattr(llm_qa, "load_gemini_api_key", lambda *a, **k: "gemini-key")
    monkeypatch.setattr(
        llm_qa,
        "ask_openai",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("openai down")),
    )
    monkeypatch.setattr(
        llm_qa,
        "ask_gemini",
        lambda prompt, api_key=None, model=None, web_search=None: "gemini-answer",
    )

    assert llm_qa.ask_llm("hello") == "gemini-answer"


def test_ask_llm_explicit_openai_does_not_fall_back(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setattr(
        llm_qa,
        "load_openai_config",
        lambda: {"api_key": "k", "base_url": "http://x/v1", "model": "llama"},
    )
    monkeypatch.setattr(
        llm_qa,
        "ask_openai",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("openai down")),
    )

    def fail_gemini(*args, **kwargs):  # pragma: no cover
        raise AssertionError("明示指定では Gemini にフォールバックしない")

    monkeypatch.setattr(llm_qa, "ask_gemini", fail_gemini)

    with pytest.raises(RuntimeError, match="openai down"):
        llm_qa.ask_llm("hello")


def test_ask_llm_provider_argument_overrides_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setattr(
        llm_qa,
        "load_openai_config",
        lambda: {"api_key": "k", "base_url": "http://x/v1", "model": "llama"},
    )
    monkeypatch.setattr(
        llm_qa,
        "ask_openai",
        lambda prompt, api_key=None, base_url=None, model=None, web_search=None: "openai-answer",
    )

    assert llm_qa.ask_llm("hello", provider="openai") == "openai-answer"


def test_ask_openai_timeout_from_env(monkeypatch):
    _reset_responses_support(monkeypatch)
    monkeypatch.setenv("OPENAI_TIMEOUT", "12")
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["timeout"] = timeout
        return FakeHttpResponse(200, {"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(llm_qa.requests, "post", fake_post)

    assert (
        llm_qa.ask_openai(
            "hello",
            api_key="sk-test",
            base_url="http://x/v1",
            model="m",
            web_search=False,
        )
        == "ok"
    )
    assert captured["timeout"] == 12.0


def test_ask_openai_retries_on_503(monkeypatch):
    _reset_responses_support(monkeypatch)
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "2")
    monkeypatch.setenv("OPENAI_RETRY_BACKOFF_SEC", "0")
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(url)
        if len(calls) == 1:
            return FakeHttpResponse(503, {}, "unavailable")
        return FakeHttpResponse(200, {"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(llm_qa.requests, "post", fake_post)

    assert (
        llm_qa.ask_openai(
            "hello",
            api_key="sk-test",
            base_url="http://x/v1",
            model="m",
            web_search=False,
        )
        == "ok"
    )
    assert len(calls) == 2


def test_ask_openai_retries_exhausted_raises(monkeypatch):
    _reset_responses_support(monkeypatch)
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "2")
    monkeypatch.setenv("OPENAI_RETRY_BACKOFF_SEC", "0")
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(url)
        return FakeHttpResponse(503, {}, "unavailable")

    monkeypatch.setattr(llm_qa.requests, "post", fake_post)

    with pytest.raises(RuntimeError, match="503"):
        llm_qa.ask_openai(
            "hello",
            api_key="sk-test",
            base_url="http://x/v1",
            model="m",
            web_search=False,
        )

    assert len(calls) == 3
