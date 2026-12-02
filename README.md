# GPS_buildings_info — 屋外ナビアシスタント

位置情報・方位・音声入力を利用し、抽象的な質問から特定の建物を割り出して案内する
ナビゲーションシステムです。

- バックエンド: Python 3.12 / FastAPI / Gemini API / OpenStreetMap (Nominatim)
- フロントエンド: Vue 3 + TypeScript + Vite

## ディレクトリ構成

```
backend/
  main.py                       FastAPI エントリポイント
  llm_qa.py                     LLM 連携（OpenAI 互換 / Gemini）・プロンプト構築・gTTS 音声生成
  searchsynonyms_mapfeatures_v2.py  自然文解析・OSM タグ推定
  feature_tags.py               ローカル CSV と解析結果のタグマージ
  transcribe.py                 音声文字起こし（/api/transcribe 用）
  voice_comand_test.py          ローカル録音用 CLI（tkinter / PyAudio）
  mapfeatures.csv               OSM 地物タグ候補（類似度検索用）
  high_buildings.csv            高層建築タグ候補
  tests/                        pytest
frontend/
  src/components/ChatPanel.vue  質問入力・音声入力・回答音声の再生
  src/composables/              Geolocation / DeviceOrientation / 音声認識
  src/services/api.ts           バックエンド API クライアント
landmark_test/
  build_landmarks.py            全国のランドマークリスト生成
  run_test.py                   ランドマーク判定テスト実行
  analyze.py                    正解率・速度の集計レポート
  README.md                     実行方法と判定仕様の要約
```

## セットアップ

### バックエンド

```bash
cd backend
python -m venv venv
# Windows
venv\Scripts\activate
# macOS / Linux
# source venv/bin/activate

pip install -r requirements.txt
```

### LLM プロバイダの設定

既定では **OpenAI 互換 API を優先**します。`LLM_PROVIDER` で明示できます。

| 値 | 動作 |
| --- | --- |
| `openai` | OpenAI 互換 API を使用（`OPENAI_API_KEY` 必須） |
| `gemini` | Gemini API を使用（`GEMINI_API_KEY` または `backend/api_KEY.txt`） |
| `auto` / 未設定 | OpenAI 互換 → Gemini の順で自動選択 |

#### OpenAI 互換 API（既定）

```bash
# Windows (PowerShell)
$env:OPENAI_API_KEY = "your-api-key"
$env:OPENAI_BASE_URL = "https://api.openai.com/v1"  # ゲートウェイに合わせて変更
$env:OPENAI_MODEL = "gpt-4o-mini"
$env:LLM_PROVIDER = "openai"                        # 省略時は auto（OpenAI 優先）

# macOS / Linux
export OPENAI_API_KEY="your-api-key"
export OPENAI_BASE_URL="https://api.openai.com/v1"
export OPENAI_MODEL="gpt-4o-mini"
export LLM_PROVIDER="openai"
```

- `OPENAI_BASE_URL` は `/v1` まで含めて指定してください。`OPENAI_API_BASE` も別名として使えます。
- Azure OpenAI / Ollama / LM Studio / vLLM も、それぞれのベース URL とモデル名を設定すれば使えます。
- `OPENAI_TIMEOUT`（秒、既定 60）、`OPENAI_MAX_RETRIES`（既定 2）、
  `OPENAI_RETRY_BACKOFF_SEC`（既定 1.0）でタイムアウトと再試行を調整できます。
- `auto` で OpenAI 呼び出しに失敗した場合は、Gemini のキーがあれば Gemini にフォールバックします。
  `LLM_PROVIDER=openai` の場合はフォールバックしません。

#### Gemini API（フォールバック）

```bash
# Windows (PowerShell)
$env:GEMINI_API_KEY = "your-api-key"
$env:LLM_PROVIDER = "gemini"

# macOS / Linux
export GEMINI_API_KEY="your-api-key"
export LLM_PROVIDER="gemini"
```

`backend/api_KEY.txt` にキーを 1 行で保存する方法も使えます。
モデルは `GEMINI_MODEL`（既定: `gemini-3.5-flash-lite`）で変更できます。

#### Web 検索ツール

回答生成時は既定で Web 検索を有効にしています。

- **OpenAI 互換 API**: Responses API に `tools=[{"type": "web_search"}]` を付けて問い合わせます。
  Responses API 非対応のサーバーでは chat/completions にフォールバックし、
  ツール非対応の場合はツール無しで再試行します。
- **Gemini API**: Google Search グラウンディングを使用します。

無効化する場合は `LLM_WEB_SEARCH=0` を設定してください。
`/api/llm-info` で、現在選択されている provider / model / base_url と
Web 検索の有効状態を確認できます（API キーは返しません）。

起動:

```bash
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

### フロントエンド

```bash
cd frontend
npm install
npm run dev
```

バックエンドの URL を変更する場合は `frontend/.env.local` に設定します。

```bash
VITE_API_BASE_URL=http://localhost:8000
```

### 音声アップロードについて

`/api/transcribe` は WAV を標準ライブラリで解析し、webm / ogg / mp3 などは
`ffmpeg` で変換します。WAV 以外をサーバーへ送る場合は `ffmpeg` をインストールしてください。
ブラウザが Web Speech API に対応している場合は、音声認識をブラウザ内で行うため
`ffmpeg` は不要です。

### Vercel Blob への音声保存

Vercel のサーバーレス環境ではファイルシステムが永続化されないため、
生成した音声は Vercel Blob に保存できます。

- `BLOB_READ_WRITE_TOKEN` が未設定または空: 従来どおり `backend/audio` に保存し、
  `audio_path` に `/api/audio/{filename}` を返します。
- `BLOB_READ_WRITE_TOKEN` が設定済み: gTTS の mp3 を Vercel Blob の `audio/` に
  アップロードします。ローカルの一時ファイルはアップロード後に削除されます。

Blob のアクセス設定は既定で `private` です。private ストアの音声はブラウザから
直接開けないため、`audio_path` には `/api/audio/{filename}` を返し、バックエンドが
Vercel Blob から取得してストリーミング配信します。フロントエンドは
`VITE_API_BASE_URL` に設定したバックエンドの URL 経由で再生します。
公開（Public）ストアを使う場合のみ `BLOB_ACCESS=public` を設定してください。

新しい音声を生成すると、Blob 上の直前の音声も自動削除されます。

## API

| メソッド | パス | 説明 |
| --- | --- | --- |
| GET | `/api/health` | ヘルスチェック |
| GET | `/api/llm-info` | 選択中の LLM プロバイダ・モデル・ベース URL・Web 検索設定（キーは含まない） |
| POST | `/api/analyze` | 自然文の解析（方向・意図・固有名詞・OSM タグ候補） |
| POST | `/api/ask` | 質問と現在地から建物を特定し、LLM が案内回答を生成 |
| POST | `/api/ask-llm-only` | プロンプトをそのまま LLM（OpenAI 互換 / Gemini を自動選択）に送信 |
| POST | `/api/transcribe` | 音声ファイルを文字起こし（multipart: `file`） |
| POST | `/api/tts` | テキストを gTTS で音声 (mp3) に変換し、再生用パスを返す |
| GET | `/api/audio/{filename}` | 生成された回答音声 (mp3) を配信 |

### リクエスト例

```bash
curl -X POST http://localhost:8000/api/ask \
  -H "Content-Type: application/json" \
  -d '{"question":"北に見える塔は何ですか？","latitude":35.6812,"longitude":139.7671,"facing":"north","generate_audio":true}'
```

`generate_audio: true` の場合、レスポンスの `audio_path` に
`/api/audio/xxxx.mp3` が入ります。フロントエンドはバックエンドの URL を前置して
再生します（Vercel Blob 使用時も同じパスで、バックエンドが Blob から配信します）。

### 音声再生テスト

デバッグ画面 (`/debug`) の「4. gTTS 音声生成・再生テスト」から、任意のテキストを
音声化してその場で再生できます。新しい音声を生成すると、ひとつ前に生成された
音声ファイルは自動的に削除され、最新の 1 件だけが残ります。
API 単体で試す場合は次のとおりです。

```bash
curl -X POST http://localhost:8000/api/tts \
  -H "Content-Type: application/json" \
  -d '{"text":"こんにちは","lang":"ja"}'
```

### デバッグ画面の質問機能とログ

デバッグ画面 (`/debug`) の「5. ホームの質問機能」では、ホーム画面と同じ
`ChatPanel` を使って質問・音声入力・回答音声の再生をそのまま試せます。

マイクボタンまたは送信ボタンを押した時点で「音声再生を許可した」とみなし、
回答音声の生成後に自動再生します。ブラウザの自動再生制限に備えて、ボタン押下時に
同じ `audio` 要素で無音を再生して再生許可を取得します。

「6. デバッグログ」には次の情報が記録されます。

- 質問送信・回答受信・エラーなどのイベント
- `/api/analyze`、LLM、gTTS など各デバッグ操作の開始・完了・エラー
- リクエストごとの経過時間 (ms)
- 回答やエラー内容などの詳細データ

ログはブラウザの `localStorage`（キー: `webprogram-v2-debug-logs`）に保存され、
再読み込み後も保持されます。「JSON をダウンロード」からファイルとして保存できます。
ログは最大 500 件まで保持されます。

## 位置検索のタグマージ方針

Overpass API で周辺検索する際のタグ候補は `backend/feature_tags.py` の
`collect_search_tags()` で組み立てます。優先順位は次のとおりです。

1. `expanded_tags` — 固有名詞解決で得た高信頼タグ（最優先）
2. `top_results` — `mapfeatures.csv` との類似度検索結果（スコア `0.5` 以上のみ）
3. `high_buildings.csv` — 質問が「ビル / タワー / 高層」などの場合は高層建築タグを補完

重複は挿入順を保って除去し、最大 8 件に制限します。`mapfeatures.csv` は候補の網羅性を、
`high_buildings.csv` は高層建築カテゴリの精度を担います。

## テスト

```bash
# バックエンド
cd backend
pip install -r requirements-dev.txt
python -m pytest

# フロントエンド
cd frontend
npm test          # vitest run
npm run type-check

# ランドマーク判定テスト（単体テスト）
cd backend
python -m pytest ../landmark_test/tests -q
```

ランドマーク判定テストの実行方法は `landmark_test/README.md` を参照してください。

## 環境変数

| 変数 | 場所 | 説明 |
| --- | --- | --- |
| `LLM_PROVIDER` | バックエンド | `openai` / `gemini` / `auto`（既定: `auto` = OpenAI 優先） |
| `OPENAI_API_KEY` | バックエンド | OpenAI 互換 API キー（既定プロバイダ） |
| `OPENAI_BASE_URL` | バックエンド | OpenAI 互換 API のベース URL（既定: `https://api.openai.com/v1`） |
| `OPENAI_API_BASE` | バックエンド | `OPENAI_BASE_URL` の別名 |
| `OPENAI_MODEL` | バックエンド | OpenAI 互換 API のモデル名（既定: `gpt-4o-mini`） |
| `OPENAI_TIMEOUT` | バックエンド | OpenAI 互換 API のタイムアウト秒（既定: `60`） |
| `OPENAI_MAX_RETRIES` | バックエンド | 429 / 5xx 時の最大再試行回数（既定: `2`） |
| `OPENAI_RETRY_BACKOFF_SEC` | バックエンド | 再試行の初回待機秒（既定: `1.0`） |
| `GEMINI_API_KEY` | バックエンド | Gemini API キー（フォールバック / `LLM_PROVIDER=gemini`） |
| `GEMINI_MODEL` | バックエンド | Gemini のモデル名（既定: `gemini-3.5-flash-lite`） |
| `LLM_TIMEOUT_MS` | バックエンド | Gemini の HTTP タイムアウト（ms、既定: `60000`） |
| `LLM_WEB_SEARCH` | バックエンド | `0` / `false` / `off` / `no` で Web 検索ツールを無効化（既定: 有効） |
| `VITE_API_BASE_URL` | フロントエンド | バックエンドのベース URL（既定: `http://localhost:8000`） |
