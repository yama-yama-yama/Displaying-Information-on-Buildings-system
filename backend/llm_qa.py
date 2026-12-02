# -*- coding: utf-8 -*-
"""
LLM 連携 QA モジュール (llm_qa.py)

geolocate_step_serch.py の探索結果（建物名・座標・属性・周辺データ）と
ユーザーの質問文を受け取り、LLM で回答を生成する。
必要に応じて gTTS で回答テキストを mp3 音声ファイルに変換する。

LLM プロバイダは `LLM_PROVIDER` で明示できる:
- `openai` : OpenAI 互換 API（`OPENAI_API_KEY` 必須）
- `gemini` : Gemini API（`GEMINI_API_KEY` または `api_KEY.txt`）
- `auto`   : 未設定時の既定。OpenAI 互換 → Gemini の順で自動選択

OpenAI 互換 API は `OPENAI_BASE_URL` / `OPENAI_MODEL` で接続先とモデルを
指定できる（OpenAI / Azure OpenAI / Ollama / LM Studio / vLLM など）。
`auto` で OpenAI 呼び出しに失敗した場合は Gemini にフォールバックする。

Web 検索は既定で有効。OpenAI 互換 API では Responses API の
`tools=[{"type": "web_search"}]` を使い、Gemini では Google Search
グラウンディングを使う。`LLM_WEB_SEARCH=0` で無効化できる。
"""

import argparse
import json
import os
import sys
import tempfile
import time
import uuid

import requests
from gtts import gTTS

if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

DEFAULT_API_KEY_PATH = os.path.join(os.path.dirname(__file__), "api_KEY.txt")
# 後方互換のためモジュール読み込み時点の環境変数も保持する（実処理では load_gemini_api_key を使う）
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
# 軽量・高速な Flash-Lite を既定にする（503 多発時は GEMINI_MODEL で上書き可能）
DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
# Gemini のタイムアウト（ミリ秒）。HttpOptions.timeout はミリ秒指定。
LLM_TIMEOUT_MS = int(os.getenv("LLM_TIMEOUT_MS", "60000"))

# OpenAI 互換 API の既定値（OPENAI_BASE_URL / OPENAI_MODEL で上書き可能）
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_OPENAI_TIMEOUT = 60
DEFAULT_OPENAI_MAX_RETRIES = 2
# 再試行対象の HTTP ステータス（レート制限・一時的なサーバー障害）
OPENAI_RETRY_STATUS_CODES = (429, 500, 502, 503, 504)

# Web 検索ツール。LLM_WEB_SEARCH=0/false/off で無効化できる。
WEB_SEARCH_TOOL = {"type": "web_search"}
WEB_SEARCH_ENV = "LLM_WEB_SEARCH"

DEFAULT_AUDIO_PATH = "answer.mp3"
# 生成した mp3 を保存するディレクトリ（GET /api/audio/{filename} から配信する）
AUDIO_DIR = os.path.join(os.path.dirname(__file__), "audio")

# Vercel Blob に保存する場合の環境変数とパス接頭辞
BLOB_TOKEN_ENV = "BLOB_READ_WRITE_TOKEN"
BLOB_ACCESS_ENV = "BLOB_ACCESS"
BLOB_DEFAULT_ACCESS = "private"
AUDIO_BLOB_PREFIX = "audio/"


SYSTEM_PROMPT = """あなたは屋外ナビゲーションアシスタントです。
以下の情報をもとに、ユーザーの質問に対して日本語で簡潔かつ親しみやすく回答してください。

【回答のルール】
- 【特定された建物】に書かれている名称だけを、特定できた建物として扱ってください。
- 建物名や目的の施設が分かっている場合は、まずそれを明示してください。
- 建物を特定できなかった場合は、距離や方角を推測しないでください。「特定できませんでした」と伝え、看板・駅名標・地図アプリで確認するよう促してください。
- 現在地からの方角とおよその距離を、ユーザーがイメージしやすい言葉で伝えてください。
- 方角は「北・北東・東・南東・南・南西・西・北西」のいずれかを使い、「北西北」のような不自然な表現は避けてください。
- 周辺の目印（交差点、駅、看板、他の店舗など）が分かれば加えてください。
- 【地図データ上の参考情報】は地図の登録内容であり、最新とは限りません。現在の事実として断言せず、「地図データ上は」「登録上は」と出典を明示するか、必要がなければ触れないでください。
- 参考情報に無い営業時間・料金・定休日・階数・電話番号を推測して書かないでください。
- 公式サイトなどで確認できた場合だけ、その旨を添えて補足してください。
- 不確かな情報は「おそらく」「〜の可能性があります」などとし、誤った確信を持って伝えないでください。
- 【候補が複数あります】がある場合は、先頭の候補に断定せず、「〜と〜があります」のように複数を示して、看板・現地表示・地図アプリで確認するよう促してください。
- 回答は 3〜5 文程度にまとめ、長すぎないようにしてください。
"""

# 変動しやすい OSM タグ。回答では「現在の事実」として断言させない。
# これらは【地図データ上の参考情報】ブロックに分離する。
REFERENCE_TAG_LABELS = (
    ("opening_hours", "営業時間"),
    ("charge", "料金"),
    ("fee", "料金の有無"),
    ("phone", "電話"),
    ("contact:phone", "電話"),
    ("building:levels", "階数"),
    ("height", "高さ"),
    ("check_date", "地図データの確認日"),
    ("survey:date", "地図データの調査日"),
    ("branch", "支店・拠点名"),
)
REFERENCE_TAG_KEYS = {key for key, _ in REFERENCE_TAG_LABELS}

# 編集者のメモであり、事実の根拠にしないタグ。プロンプトに含めない。
DROPPED_TAG_KEYS = {"note", "description", "fixme", "FIXME"}
# 名称は【特定された建物】に表示済みなので、タグの重複出力を避ける。
REDUNDANT_TAG_KEYS = {"name", "name:ja"}

# 曖昧表示で方角を日本語にするための対応表。
CARDINAL_JA = {
    "north": "北",
    "northeast": "北東",
    "east": "東",
    "southeast": "南東",
    "south": "南",
    "southwest": "南西",
    "west": "西",
    "northwest": "北西",
}



def load_gemini_api_key(path=DEFAULT_API_KEY_PATH):
    """
    Gemini API キーを取得する。

    優先順位:
    1. 環境変数 GEMINI_API_KEY
    2. api_KEY.txt（`DEFAULT_API_KEY_PATH`、存在する場合）

    :return: API キー文字列。見つからなければ None。
    """
    env_key = os.getenv("GEMINI_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()

    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                key = f.read().strip()
            return key or None
        except Exception:
            return None
    return None


def load_openai_config():
    """
    OpenAI 互換 API の接続設定を環境変数から読み込む。

    - `OPENAI_API_KEY`   : API キー（必須）
    - `OPENAI_BASE_URL`  : ベース URL（既定: https://api.openai.com/v1）
    - `OPENAI_API_BASE`  : `OPENAI_BASE_URL` の別名
    - `OPENAI_MODEL`     : モデル名（既定: gpt-4o-mini）

    :return: 設定 dict。`OPENAI_API_KEY` が無ければ None。
    """
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key or not api_key.strip():
        return None

    base_url = (
        os.getenv("OPENAI_BASE_URL")
        or os.getenv("OPENAI_API_BASE")
        or DEFAULT_OPENAI_BASE_URL
    ).strip()
    model = (os.getenv("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL).strip()

    return {
        "api_key": api_key.strip(),
        "base_url": base_url,
        "model": model,
    }


def openai_timeout_seconds():
    """OpenAI 互換 API のタイムアウト（秒）。`OPENAI_TIMEOUT` で上書きできる。"""
    raw = os.getenv("OPENAI_TIMEOUT")
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return float(DEFAULT_OPENAI_TIMEOUT)


def openai_max_retries():
    """OpenAI 互換 API の最大再試行回数。`OPENAI_MAX_RETRIES` で上書きできる。"""
    raw = os.getenv("OPENAI_MAX_RETRIES")
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_OPENAI_MAX_RETRIES


def openai_retry_backoff_seconds():
    """再試行の初回待機秒。`OPENAI_RETRY_BACKOFF_SEC` で上書きできる。"""
    raw = os.getenv("OPENAI_RETRY_BACKOFF_SEC")
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 1.0


def web_search_enabled():
    """
    Web 検索ツールを使うかどうか。

    環境変数 `LLM_WEB_SEARCH` が `0` / `false` / `off` / `no` の場合は無効。
    未設定または空文字の場合は有効（既定で検索する）。
    """
    value = os.getenv(WEB_SEARCH_ENV)
    if value is None or not value.strip():
        return True
    return value.strip().lower() not in ("0", "false", "off", "no")


def _detect_auto_provider(path=DEFAULT_API_KEY_PATH):
    """`auto` の自動選択。OpenAI 互換を優先し、無ければ Gemini。"""
    if load_openai_config():
        return "openai"
    if load_gemini_api_key(path):
        return "gemini"
    return None


def detect_provider(path=DEFAULT_API_KEY_PATH):
    """
    使用する LLM プロバイダを判定する。

    `LLM_PROVIDER` の値:
    - `openai`: OpenAI 互換（`OPENAI_API_KEY` が必要）
    - `gemini`: Gemini（`GEMINI_API_KEY` または api_KEY.txt が必要）
    - `auto` / 未設定: OpenAI 互換 → Gemini の順で自動選択

    明示したプロバイダのキーが無い場合は None を返す（別プロバイダへは
    切り替えない）。`auto` だけがフォールバックする。

    :return: "openai" / "gemini" / None
    """
    explicit = (os.getenv("LLM_PROVIDER") or "auto").strip().lower()
    if explicit == "openai":
        return "openai" if load_openai_config() else None
    if explicit == "gemini":
        return "gemini" if load_gemini_api_key(path) else None
    if explicit not in ("", "auto"):
        print(
            f"[LLM warning] 不明な LLM_PROVIDER={explicit!r} のため auto を使用します",
            file=sys.stderr,
        )
    return _detect_auto_provider(path)


def get_llm_info(path=DEFAULT_API_KEY_PATH):
    """
    現在選択されている LLM の設定を返す（API キーは含めない）。

    `/api/llm-info` と起動ログで使用する。
    """
    provider = detect_provider(path)
    web_search = web_search_enabled()

    if provider == "openai":
        config = load_openai_config() or {}
        return {
            "provider": "openai",
            "model": config.get("model"),
            "base_url": config.get("base_url"),
            "web_search": web_search,
        }
    if provider == "gemini":
        return {
            "provider": "gemini",
            "model": DEFAULT_MODEL,
            "base_url": "https://generativelanguage.googleapis.com",
            "web_search": web_search,
        }
    return {
        "provider": None,
        "model": None,
        "base_url": None,
        "web_search": web_search,
    }


def _split_found_tags(tags):
    """found_target のタグを (安定情報, 参考情報) に分ける。

    参考情報は営業時間・料金・階数など変動しやすい値。
    編集メモ（note など）は事実の根拠にしないため、どちらにも入れない。
    """
    stable = {}
    reference = {}
    for key, value in (tags or {}).items():
        if value in (None, ""):
            continue
        if key in DROPPED_TAG_KEYS:
            continue
        if key in REDUNDANT_TAG_KEYS:
            continue
        if key in REFERENCE_TAG_KEYS:
            reference[key] = value
        else:
            stable[key] = value
    return stable, reference


def _reference_items(found):
    """参考情報ブロックに出す (ラベル, 値) を、重複を除いて返す。"""
    tags = found.get("tags") or {}
    items: dict[str, object] = {}
    for key, label in REFERENCE_TAG_LABELS:
        value = tags.get(key)
        if value not in (None, ""):
            items.setdefault(label, value)

    # タグに無い場合だけ found 直下の値を使う（旧形式の後方互換）
    if "階数" not in items and found.get("building_levels"):
        items["階数"] = found["building_levels"]
    if "高さ" not in items and found.get("height"):
        items["高さ"] = found["height"]
    return list(items.items())


def build_prompt(geolocate_result, question, current_location=None, facing=None):
    """
    ジオロケーション結果と質問から LLM へのプロンプトを構築する。
    """
    res = geolocate_result or {}
    analysis = res.get("analysis", {})
    target = analysis.get("target_attribute", {})

    is_success = res.get("status") in ("geocode_success", "success", "overpass_success")
    ambiguity = res.get("ambiguity") or {}
    is_ambiguous = bool(ambiguity.get("is_ambiguous"))
    result_block = ""
    reference_block = ""
    if is_success:
        # main.py の build_geolocate_result は "found_target" を返す。
        # 旧 geolocate_step_serch_v2 形式の "result" も後方互換で受け付ける。
        found = res.get("found_target") or res.get("result") or {}
        bearing = found.get("bearing")
        bearing_suffix = f" ({bearing}°)" if bearing is not None else ""
        heading = "【特定された建物（暫定）】" if is_ambiguous else "【特定された建物】"
        result_block = (
            f"{heading}\n"
            f"- 名称: {found.get('name', '不明')}\n"
            f"- 座標: 緯度 {found.get('latitude', '不明')}, 経度 {found.get('longitude', '不明')}\n"
            f"- OSM属性: class={found.get('osm_class', '不明')}, type={found.get('osm_type', '不明')}\n"
            f"- 現在地からの距離: 約 {found.get('distance_meters', '不明')}m\n"
            f"- 方角/ベクトル: {found.get('vector_name', '不明')}{bearing_suffix}\n"
        )
        if found.get("display_name"):
            result_block += f"- 住所/表示名: {found['display_name']}\n"
        stable_tags, _ = _split_found_tags(found.get("tags"))
        if stable_tags:
            result_block += (
                f"- その他のOSMタグ: {json.dumps(stable_tags, ensure_ascii=False)}\n"
            )
        start_date = (
            found.get("start_date")
            or (found.get("tags") or {}).get("start_date")
            or (found.get("tags") or {}).get("year")
        )
        if start_date:
            result_block += f"- 竣工年/建造年: {start_date}\n"

        reference_items = _reference_items(found)
        if reference_items:
            reference_block = "【地図データ上の参考情報（変更されている可能性あり）】\n"
            for label, value in reference_items:
                reference_block += f"- {label}: {value}\n"
    else:
        result_block = (
            "【特定された建物】\n"
            "情報が不足しており、建物を特定できませんでした。\n"
            "距離や方角を推測せず、その旨を伝えてください。\n"
        )

    location_block = ""
    if current_location:
        location_block += f"- 現在地: 緯度 {current_location[0]}, 経度 {current_location[1]}\n"
    if facing:
        location_block += f"- 進行方向/向いている方角: {facing}\n"

    ambiguity_block = ""
    if is_ambiguous:
        ambiguity_block = (
            "【候補が複数あります】\n"
            "同じ種類の候補が近くに複数あります。先頭の候補に断定しないでください。\n"
        )
        for i, item in enumerate(ambiguity.get("candidates") or [], 1):
            distance = item.get("distance_meters")
            distance_text = f"約{distance}m" if distance is not None else "距離不明"
            direction = CARDINAL_JA.get(
                str(item.get("vector_name")), item.get("vector_name") or "方角不明"
            )
            ambiguity_block += (
                f"{i}. {item.get('name', '不明')}（{direction}、{distance_text}）\n"
            )

    candidate_block = ""
    candidates = res.get("candidates")
    if candidates:
        candidate_block = "【候補建物】\n"
        for i, c in enumerate(candidates[:5], 1):
            candidate_block += (
                f"{i}. {c.get('name', '不明')} "
                f"({c.get('osm_class', '?')}={c.get('osm_type', '?')}, "
                f"距離 {c.get('distance_meters', '?')}m, スコア {c.get('score', 0):.2f})\n"
            )

    prompt = (
        f"{SYSTEM_PROMPT}\n\n"
        f"{result_block}\n"
        f"{reference_block}\n"
        f"{ambiguity_block}\n"
        f"{candidate_block}\n"
        f"{location_block}\n"
        f"【ユーザーの質問】\n{question}\n\n"
    )
    return prompt
#↓をpromptに含まないことで生成を早くできるかのテスト
#f"上記をもとに、ユーザーが目的の場所にスムーズにたどり着けるよう案内してください。"

def ask_gemini(prompt, api_key=None, model=None, web_search=None):
    """
    Gemini API にプロンプトを送信し、回答テキストを返す。

    `web_search=True`（既定）の場合は Google Search グラウンディングを有効にする。
    """
    key = api_key or load_gemini_api_key(DEFAULT_API_KEY_PATH)
    if not key:
        raise RuntimeError(
            "Gemini API キーが見つかりません。環境変数 GEMINI_API_KEY を設定するか、"
            f"{DEFAULT_API_KEY_PATH} を用意してください。"
        )

    use_web_search = web_search_enabled() if web_search is None else web_search
    model = model or DEFAULT_MODEL
    try:
        from google import genai
        from google.genai import types as genai_types

        # タイムアウトとリトライを明示する（未指定だと長時間待ち・即時失敗になる）
        http_options = genai_types.HttpOptions(
            timeout=LLM_TIMEOUT_MS,
            retry_options=genai_types.HttpRetryOptions(attempts=2),
        )
        client = genai.Client(api_key=key, http_options=http_options)

        config_kwargs = {}
        if use_web_search:
            config_kwargs["tools"] = [
                genai_types.Tool(google_search=genai_types.GoogleSearch())
            ]
        # thinking 非対応モデルでは 400 になるため、環境変数でオプトインする
        thinking_budget = os.getenv("LLM_THINKING_BUDGET")
        if thinking_budget:
            config_kwargs["thinking_config"] = genai_types.ThinkingConfig(
                thinking_budget=int(thinking_budget)
            )

        config = (
            genai_types.GenerateContentConfig(**config_kwargs)
            if config_kwargs
            else None
        )
        response = client.models.generate_content(
            model=model, contents=prompt, config=config
        )
        return response.text.strip() if response and response.text else ""
    except Exception as e:
        raise RuntimeError(f"Gemini API 呼び出しに失敗しました: {e}")


class OpenAIApiError(RuntimeError):
    """OpenAI 互換 API の HTTP エラー（フォールバック判定用）。"""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


# Responses API が使えるかどうかのプロセス内キャッシュ（None=未判定）
_responses_supported = None


def build_openai_endpoint(base_url=None):
    """ベース URL から chat/completions のエンドポイントを組み立てる。"""
    url = (base_url or DEFAULT_OPENAI_BASE_URL).strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/responses"):
        return url[: -len("/responses")] + "/chat/completions"
    return f"{url}/chat/completions"


def build_openai_responses_endpoint(base_url=None):
    """ベース URL から responses のエンドポイントを組み立てる。"""
    url = (base_url or DEFAULT_OPENAI_BASE_URL).strip().rstrip("/")
    if url.endswith("/responses"):
        return url
    if url.endswith("/chat/completions"):
        return url[: -len("/chat/completions")] + "/responses"
    return f"{url}/responses"


def _openai_headers(key):
    return {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


def _post_openai_json(endpoint, payload, key, timeout):
    """
    OpenAI 互換 API に JSON を POST し、レスポンス JSON を返す。

    429 / 500 / 502 / 503 / 504 と通信エラーは指数バックオフで再試行する。
    再試行回数は `OPENAI_MAX_RETRIES`、初回待機は
    `OPENAI_RETRY_BACKOFF_SEC` で調整できる。
    """
    max_retries = openai_max_retries()
    backoff = openai_retry_backoff_seconds()
    last_error = None

    for attempt in range(max_retries + 1):
        try:
            response = requests.post(
                endpoint, json=payload, headers=_openai_headers(key), timeout=timeout
            )
        except requests.RequestException as e:
            last_error = RuntimeError(f"OpenAI 互換 API 呼び出しに失敗しました: {e}")
            if attempt < max_retries:
                time.sleep(backoff * (2 ** attempt))
                continue
            raise last_error

        if response.status_code in OPENAI_RETRY_STATUS_CODES and attempt < max_retries:
            print(
                f"[OpenAI] HTTP {response.status_code} のため再試行します "
                f"({attempt + 1}/{max_retries})",
                file=sys.stderr,
            )
            time.sleep(backoff * (2 ** attempt))
            continue

        if response.status_code >= 400:
            detail = (response.text or "")[:500]
            raise OpenAIApiError(
                f"HTTP {response.status_code}: {detail}", response.status_code
            )

        try:
            return response.json()
        except Exception as e:
            raise RuntimeError(f"OpenAI 互換 API のレスポンス解析に失敗しました: {e}")

    raise last_error or RuntimeError("OpenAI 互換 API 呼び出しに失敗しました")


def _extract_chat_text(data):
    """chat/completions 形式から回答テキストを取り出す。"""
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None


def _extract_responses_text(data):
    """
    Responses API 形式から回答テキストを取り出す。

    `output_text` が無い場合は `output[].content[].text` を連結する。
    ゲートウェイが chat/completions 形式で返す場合にも対応する。
    """
    if not isinstance(data, dict):
        return None

    output_text = data.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        return output_text

    texts = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "output_text" and item.get("text"):
            texts.append(item["text"])
            continue
        for content in item.get("content") or []:
            if not isinstance(content, dict):
                continue
            if content.get("type") in ("output_text", "text") and content.get("text"):
                texts.append(content["text"])

    if texts:
        return "".join(texts)

    return _extract_chat_text(data)


def _ask_openai_responses(prompt, key, base_url, model, timeout):
    """Responses API + web_search ツールで問い合わせる。"""
    endpoint = build_openai_responses_endpoint(base_url)
    payload = {
        "model": model,
        "input": prompt,
        "tools": [dict(WEB_SEARCH_TOOL)],
    }
    data = _post_openai_json(endpoint, payload, key, timeout)
    text = _extract_responses_text(data)
    if text is None:
        raise RuntimeError("OpenAI 互換 API のレスポンス形式が不正です")
    return (text or "").strip()


def _ask_openai_chat(prompt, key, base_url, model, timeout, web_search):
    """chat/completions で問い合わせる（必要なら web_search ツール付き）。"""
    endpoint = build_openai_endpoint(base_url)
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    }
    if web_search:
        payload["tools"] = [dict(WEB_SEARCH_TOOL)]

    try:
        data = _post_openai_json(endpoint, payload, key, timeout)
    except OpenAIApiError as e:
        if not web_search or e.status_code not in (400, 404, 405, 422):
            raise
        # tools 非対応サーバー向け: ツール無しで再試行する
        payload.pop("tools", None)
        data = _post_openai_json(endpoint, payload, key, timeout)

    text = _extract_chat_text(data)
    if text is None:
        text = _extract_responses_text(data)
    if text is None:
        raise RuntimeError("OpenAI 互換 API のレスポンス形式が不正です")
    return (text or "").strip()


def ask_openai(prompt, api_key=None, base_url=None, model=None,
               timeout=None, web_search=None):
    """
    OpenAI 互換 API（OpenAI / Azure OpenAI / Ollama / LM Studio / vLLM など）に
    プロンプトを送信し、回答テキストを返す。

    タイムアウトは `OPENAI_TIMEOUT`（秒、既定60）に従う。
    Web 検索が有効（既定）の場合は、まず Responses API に
    `tools=[{"type": "web_search"}]` を付けて問い合わせる。Responses API 非対応の
    サーバーでは chat/completions にフォールバックする。
    """
    global _responses_supported

    config = load_openai_config() or {}
    key = api_key or config.get("api_key")
    if not key:
        raise RuntimeError(
            "OpenAI 互換 API キーが見つかりません。環境変数 OPENAI_API_KEY を設定してください。"
        )

    base_url = base_url or config.get("base_url")
    model = model or config.get("model") or DEFAULT_OPENAI_MODEL
    use_web_search = web_search_enabled() if web_search is None else web_search
    timeout = openai_timeout_seconds() if timeout is None else timeout

    if use_web_search and _responses_supported is not False:
        try:
            answer = _ask_openai_responses(prompt, key, base_url, model, timeout)
            _responses_supported = True
            return answer
        except OpenAIApiError as e:
            if e.status_code not in (400, 404, 405, 422):
                # 429 / 5xx は再試行済み。auto 側で Gemini にフォールバックできるよう
                # ここでは握りつぶさず、そのまま送出する。
                raise
            _responses_supported = False
            print(
                "[OpenAI] responses API を利用できないため chat/completions に切り替えます: "
                f"{e}",
                file=sys.stderr,
            )
        except RuntimeError as e:
            print(
                "[OpenAI] responses API を利用できないため chat/completions に切り替えます: "
                f"{e}",
                file=sys.stderr,
            )

    return _ask_openai_chat(prompt, key, base_url, model, timeout, use_web_search)


def ask_llm(prompt, api_key=None, model=None, web_search=None, provider=None):
    """
    利用可能なプロバイダ（OpenAI 互換 / Gemini）を選択して回答を生成する。

    `provider` は "openai" / "gemini" / "auto"。未指定時は `LLM_PROVIDER`
    （未設定なら auto）に従う。`auto` は OpenAI 互換を優先し、失敗時に
    Gemini へフォールバックする。明示指定（openai / gemini）では
    フォールバックせず、設定不足・呼び出し失敗をそのまま返す。

    `api_key` が明示された場合は従来どおり Gemini のキーとして扱う。
    `web_search` を省略した場合は環境変数 `LLM_WEB_SEARCH` に従う（既定: 有効）。
    """
    if api_key:
        return ask_gemini(prompt, api_key=api_key, model=model, web_search=web_search)

    requested = (
        provider if provider is not None else os.getenv("LLM_PROVIDER") or "auto"
    ).strip().lower()
    if requested not in ("auto", "openai", "gemini"):
        print(
            f"[LLM warning] 不明な provider={requested!r} のため auto を使用します",
            file=sys.stderr,
        )
        requested = "auto"

    if requested == "openai":
        if not load_openai_config():
            raise RuntimeError(
                "OpenAI 互換 API キーが見つかりません。環境変数 OPENAI_API_KEY を設定してください。"
            )
        selected = "openai"
    elif requested == "gemini":
        if not load_gemini_api_key():
            raise RuntimeError(
                "Gemini API キーが見つかりません。環境変数 GEMINI_API_KEY を設定するか、"
                f"{DEFAULT_API_KEY_PATH} を用意してください。"
            )
        selected = "gemini"
    else:
        selected = detect_provider()

    if selected == "gemini":
        return ask_gemini(prompt, model=model, web_search=web_search)

    if selected == "openai":
        config = load_openai_config() or {}
        try:
            return ask_openai(
                prompt,
                api_key=config.get("api_key"),
                base_url=config.get("base_url"),
                model=model or config.get("model"),
                web_search=web_search,
            )
        except RuntimeError as e:
            # auto のときだけ Gemini にフォールバックする。
            # 明示指定（LLM_PROVIDER=openai / provider="openai"）は失敗を隠さない。
            if requested == "auto" and load_gemini_api_key():
                print(
                    "[LLM] OpenAI 互換 API に失敗したため Gemini にフォールバックします: "
                    f"{e}",
                    file=sys.stderr,
                )
                return ask_gemini(prompt, model=model, web_search=web_search)
            raise

    raise RuntimeError(
        "LLM API キーが見つかりません。環境変数 OPENAI_API_KEY または "
        "GEMINI_API_KEY を設定してください。"
    )


def build_unique_audio_path(directory=None, ext=".mp3"):
    """衝突しない mp3 の出力パスを生成する（UUID 連番）。"""
    directory = directory or AUDIO_DIR
    os.makedirs(directory, exist_ok=True)
    filename = f"answer_{uuid.uuid4().hex[:12]}{ext}"
    return os.path.join(directory, filename)


def _remove_previous_audio_files(current_path):
    """新しく生成した音声以外の古い音声ファイルを削除する。

    音声は毎回 `answer_<uuid>.mp3` として保存されるため、同一ディレクトリに
    残っている古い生成物を消して最新の 1 件だけを残す。
    再生中のファイルなどで削除に失敗した場合は、処理を止めずに警告だけ出す。
    """
    directory = os.path.dirname(os.path.abspath(current_path))
    current = os.path.realpath(current_path)

    try:
        names = os.listdir(directory)
    except OSError as e:
        print(f"[audio cleanup error] {e}", file=sys.stderr)
        return

    for name in names:
        if not (name.startswith("answer_") and name.lower().endswith(".mp3")):
            continue
        path = os.path.realpath(os.path.join(directory, name))
        if path == current:
            continue
        try:
            os.remove(path)
        except OSError as e:
            print(f"[audio cleanup error] {e}", file=sys.stderr)


def blob_storage_enabled():
    """BLOB_READ_WRITE_TOKEN が設定されている場合は Vercel Blob を使う。"""
    return bool(os.environ.get(BLOB_TOKEN_ENV, "").strip())


def _blob_access():
    """
    Blob ストアのアクセス設定。

    既定は private。公開ストアを使う場合のみ `BLOB_ACCESS=public` を設定する。
    private ストアの音声はバックエンド経由で配信する。
    """
    access = os.environ.get(BLOB_ACCESS_ENV, BLOB_DEFAULT_ACCESS).strip().lower()
    return access if access in {"public", "private"} else BLOB_DEFAULT_ACCESS


def _load_blob_sdk():
    """Vercel Blob SDK を遅延読み込みする（ローカル実行時の依存を避ける）。"""
    from vercel.blob import sync as blob

    return blob


def _upload_audio_to_blob(path):
    """生成した mp3 を Vercel Blob に保存し、(URL, pathname) を返す。"""
    blob = _load_blob_sdk()
    pathname = f"{AUDIO_BLOB_PREFIX}{os.path.basename(path)}"
    with open(path, "rb") as f:
        data = f.read()

    # 音声は短命なので、CDN キャッシュも短めにする（最小 60 秒）
    result = blob.put_blob(
        pathname,
        data,
        access=_blob_access(),
        content_type="audio/mpeg",
        cache_control_max_age=60,
    )
    return result.url, result.pathname


def get_audio_from_blob(filename):
    """
    Vercel Blob から音声を取得する。

    private ストアの音声はブラウザから直接 URL を開けないため、
    `/api/audio/{filename}` 経由で配信するときに使う。

    :return: (音声データ, Content-Type)
    """
    blob = _load_blob_sdk()
    pathname = f"{AUDIO_BLOB_PREFIX}{os.path.basename(filename)}"
    try:
        result = blob.get_blob(pathname, access=_blob_access())
    except blob.BlobNotFoundError as e:
        # 呼び出し側で 404 として扱えるように変換する
        raise FileNotFoundError(filename) from e

    media_type = result.metadata.content_type or "audio/mpeg"
    return result.body, media_type


def _remove_previous_blobs(current_pathname):
    """Vercel Blob 上の古い生成音声を削除し、最新の 1 件だけ残す。"""
    blob = _load_blob_sdk()
    try:
        items = list(blob.query_blobs(prefix=AUDIO_BLOB_PREFIX))
    except Exception as e:
        print(f"[audio cleanup error] {e}", file=sys.stderr)
        return

    for item in items:
        if item.pathname == current_pathname:
            continue
        try:
            blob.delete_blob(item.pathname)
        except Exception as e:
            print(f"[audio cleanup error] {e}", file=sys.stderr)


def text_to_speech(text, output_path=None, lang="ja"):
    """
    gTTS を使ってテキストを mp3 ファイルに保存する。

    `BLOB_READ_WRITE_TOKEN` が設定されている場合は Vercel Blob に保存し、
    公開 URL を返す。未設定の場合は従来どおり `AUDIO_DIR` に保存して
    ローカルパスを返す。

    :param output_path: None の場合は自動で出力先を決める。
    """
    if not text:
        return None

    use_blob = blob_storage_enabled()
    generated_temp = output_path is None and use_blob

    if output_path is None:
        if use_blob:
            # Vercel のファイルシステムは読み取り専用のため、一時ディレクトリに書く
            output_path = os.path.join(
                tempfile.gettempdir(),
                f"answer_{uuid.uuid4().hex[:12]}.mp3",
            )
        else:
            output_path = build_unique_audio_path()
    else:
        parent = os.path.dirname(os.path.abspath(output_path))
        os.makedirs(parent, exist_ok=True)

    tts = gTTS(text=text, lang=lang)
    tts.save(output_path)

    if use_blob:
        try:
            url, pathname = _upload_audio_to_blob(output_path)
        finally:
            if generated_temp:
                try:
                    os.remove(output_path)
                except OSError:
                    pass
        # 新しい音声の保存に成功したら、ひとつ前に生成された音声を削除する
        _remove_previous_blobs(pathname)
        return url

    # 新しい音声の保存に成功したら、ひとつ前に生成された音声を削除する
    _remove_previous_audio_files(output_path)
    return output_path


def answer_question(geolocate_result, question, current_location=None, facing=None,
                    api_key=None, model=None, web_search=None,
                    generate_audio=False, audio_path=None, timings=None):
    """
    geolocate_step_serch の結果と質問から LLM 回答を生成し、必要なら音声化する。

    LLM プロバイダは `ask_llm` が自動選択する（Gemini → OpenAI 互換の順）。
    `web_search` を省略した場合は環境変数 `LLM_WEB_SEARCH` に従う（既定: 有効）。

    :param timings: ``mark(name)`` を持つ計測オブジェクト（任意）
    :return: dict {"answer": str, "audio_path": str|None, "prompt": str}
    """
    prompt = build_prompt(geolocate_result, question,
                          current_location=current_location, facing=facing)
    answer = ask_llm(prompt, api_key=api_key, model=model, web_search=web_search)
    if timings is not None:
        timings.mark("llm")

    saved_path = None
    if generate_audio and answer:
        saved_path = text_to_speech(answer, output_path=audio_path)
        if timings is not None:
            timings.mark("tts")

    return {
        "answer": answer,
        "audio_path": saved_path,
        "prompt": prompt,
    }


def main():
    parser = argparse.ArgumentParser(description="LLM QA + gTTS 音声生成")
    parser.add_argument("question", nargs="*", help="質問文 (例: あの建物は何ですか)")
    parser.add_argument("--result", default=None, help="geolocate_step_serch の JSON 結果ファイルパス")
    parser.add_argument("--lat", type=float, default=None, help="現在地の緯度")
    parser.add_argument("--lon", type=float, default=None, help="現在地の経度")
    parser.add_argument("--facing", default=None, help="向いている方角")
    parser.add_argument("--audio", default=DEFAULT_AUDIO_PATH, help="出力する mp3 ファイルパス")
    parser.add_argument("--no-audio", action="store_true", help="音声生成をスキップ")
    parser.add_argument("--model", default=None, help="LLM モデル名（未指定時はプロバイダの既定値）")

    args = parser.parse_args()

    question = " ".join(args.question) if args.question else None
    if not question:
        try:
            question = input("質問文を入力してください: ").strip()
        except (EOFError, KeyboardInterrupt):
            question = "この建物について教えて"
    if not question:
        question = "この建物について教えて"

    geolocate_result = None
    if args.result:
        try:
            with open(args.result, "r", encoding="utf-8") as f:
                geolocate_result = json.load(f)
        except Exception as e:
            print(f"[警告] 結果ファイルの読み込みに失敗しました: {e}", file=sys.stderr)

    current_location = (args.lat, args.lon) if args.lat is not None and args.lon is not None else None

    try:
        result = answer_question(
            geolocate_result=geolocate_result,
            question=question,
            current_location=current_location,
            facing=args.facing,
            model=args.model,
            generate_audio=(not args.no_audio),
            audio_path=args.audio,
        )
    except RuntimeError as e:
        print(f"[エラー] {e}", file=sys.stderr)
        sys.exit(1)

    print("=" * 80)
    print("【LLM 回答】")
    print("=" * 80)
    print(result["answer"])
    if result["audio_path"]:
        print(f"\n[音声ファイル] {result['audio_path']} を生成しました")
    print("=" * 80)


if __name__ == "__main__":
    main()
