# news-report-bot — Claude Code 引き継ぎドキュメント

## プロジェクト概要

Claude API のビルトイン Web 検索ツールを使って「国内外の金融・マクロ経済」と「国際政治」の重要ニュースを毎朝 06:00 JST に収集し、
HTML レポートを **GitHub Pages に公開**して、公開 URL を **Slack に通知**する Bot。
Railway の Cron 機能で 1 日 1 回だけ起動 → 完了したら自動停止。Web のエンドポイントは持たない (外向き通信のみ)。

(2026-04-20 にメール配信から GitHub Pages + Slack 通知に切り替え済み。メール送信 (Gmail / Resend) のコードと環境変数は削除した。)

## リポジトリ

- **ローカルパス**: `/Users/kimiya/Claude/news-report-bot`
- **コード本体**: `kimiyanaito/news-report-bot`（GitHub 上は公開）
- **レポート公開専用**: `<owner>/news-report-pages`（`GITHUB_REPO` に設定する別リポジトリ。`gh-pages` ブランチの `index.html` を更新する）
- **デプロイ先**: Railway（コード本体の `main` ブランチへの push で自動デプロイ）

> 公開先をコード本体のリポジトリにしない。`GITHUB_TOKEN` が漏れたときに、コード (= Railway にデプロイされる内容) を書き換えられてしまうため。
> `GITHUB_REPO` が `news-report-bot` だと起動時に警告ログを出す。

---

## システム構成

### 処理フロー

```
[Railway Cron: 毎日 21:00 UTC = 06:00 JST]
  ├─ src/main.py 起動
  ├─ 必須環境変数のチェック（足りなければ不足分を表示して終了コード 1。Claude は呼ばない）
  ├─ config/prompts.yaml から 2 ジャンル (finance / politics) を読み込み
  ├─ ジャンルを順次 (間に 90 秒) Claude API で収集
  │   ├─ model = claude-sonnet-5-5（CLAUDE_MODEL で上書き可）。thinking は adaptive（既定）、effort=medium
  │   ├─ tool  = web_search_20250305（max_uses=5。tool_choice は常に auto）
  │   ├─ 検索未使用 / 0 件のときは 60 秒待って、検索を指示する追加プロンプトで再試行（ジャンルごと最大 3 回呼ぶ）
  │   └─ 429 / 529 は 30→60→120 秒と待ち時間を伸ばして再試行
  ├─ Jinja2 で HTML を生成
  ├─ GitHub Contents API で GITHUB_REPO の gh-pages/index.html を更新
  ├─ Slack chat.postMessage でレポート URL を通知
  └─ exit 0（失敗時は Slack に「例外の種類 + ジャンル名」だけ通知して exit 1）
```

### ファイル構成

| ファイル | 役割 |
|---|---|
| `src/main.py` | エントリーポイント（1 回実行で exit）。起動時チェック・エラー通知 |
| `src/config.py` | 環境変数 / `config/prompts.yaml` 読み込み、必須変数チェック |
| `src/researcher.py` | Claude API + web_search ツール呼び出し・JSON 抽出・429/529 再試行 |
| `src/renderer.py` | Jinja2 で HTML 生成 |
| `src/report_publisher.py` | GitHub Pages (gh-pages ブランチ) へ公開 |
| `src/slack_notifier.py` | Slack へ公開 URL を通知 |
| `src/models.py` | `Source` / `NewsItem` / `GenreConfig` / `GenreReport` dataclass |
| `config/prompts.yaml` | 2 ジャンルのリサーチプロンプト（`{today_jst}` プレースホルダあり） |
| `templates/news_email.html.j2` | HTML テンプレ |
| `tests/test_security.py` | 外部に接続しないテスト（起動時チェック・エラー通知・再試行） |
| `Dockerfile` | `python:3.12-slim` ベース。`src/` `config/` `templates/` だけをコピー |
| `railway.json` | Railway Cron schedule（`0 21 * * *` = 06:00 JST）、再起動しない |
| `.gitignore` / `.dockerignore` | `.env` 系・鍵ファイルを除外 |

---

## 環境変数（Railway Variables）

| 変数名 | 必須 | 内容 |
|---|---|---|
| `ANTHROPIC_API_KEY` | ○ | https://console.anthropic.com/ で発行（用途ごとに専用キー、月の上限額を設定） |
| `GITHUB_TOKEN` | ○* | Fine-grained token。対象リポジトリは `GITHUB_REPO` だけ、権限は **Contents: Read and write** のみ。有効期限を設定 |
| `GITHUB_REPO` | ○* | レポート公開専用リポジトリ（例: `<owner>/news-report-pages`） |
| `SLACK_BOT_TOKEN` | ○* | Personal-bot の Bot Token（`chat:write` があればよい） |
| `SLACK_CHANNEL_ID` | ○* | 通知先チャンネル ID |
| `CLAUDE_MODEL` | | 既定 `claude-sonnet-5-5`。**Railway に古い値 (`claude-sonnet-4-5` など) が設定されていると、そちらが優先される** |
| `TIMEZONE` | | 既定 `Asia/Tokyo` |
| `DRY_RUN` | | `true` で GitHub 公開・Slack 通知をせずログのみ |
| `WRITE_PREVIEW` | | `true` で `out/preview.html` にプレビューを書き出し（ローカル検証用） |

○* は `DRY_RUN=true` のときは不要。

**起動時チェック**: `ANTHROPIC_API_KEY`（`DRY_RUN` でなければ `GITHUB_TOKEN` / `GITHUB_REPO` / `SLACK_BOT_TOKEN` / `SLACK_CHANNEL_ID` も）が
未設定（空白のみを含む）なら、不足分をまとめてログに出して **終了コード 1 で終了**する。Claude の呼び出し（課金）より前に判定する。

---

## 初回セットアップ手順

### 1. Anthropic API キー発行

1. https://console.anthropic.com/ → **API Keys** → Create Key
2. `ANTHROPIC_API_KEY` に設定し、Anthropic 側で月の上限額を設定する

### 2. レポート公開用リポジトリと GitHub トークン

1. 公開リポジトリ `news-report-pages` を作成する（README などで `main` ブランチを作っておく。`gh-pages` ブランチは初回実行で自動作成される）
2. そのリポジトリの **Settings → Pages** で、公開元を `gh-pages` ブランチにする
3. Fine-grained personal access token を作る
   - Repository access: **Only select repositories** → `news-report-pages` だけ
   - Permissions: **Contents: Read and write**（Metadata: Read は自動）。それ以外は付けない
   - 有効期限を設定する
4. `GITHUB_TOKEN` と `GITHUB_REPO=<owner>/news-report-pages` に設定する
5. 公開 URL は `https://<owner>.github.io/news-report-pages/`

### 3. Slack

Personal-bot の Bot Token を `SLACK_BOT_TOKEN` に、通知先チャンネル ID を `SLACK_CHANNEL_ID` に設定する（Bot をそのチャンネルに招待しておく）。

### 4. ローカル dry-run（Claude 呼び出しまで。公開・通知なし）

```bash
cd /Users/kimiya/Claude/news-report-bot
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

export ANTHROPIC_API_KEY="sk-ant-..."
export DRY_RUN=true
export WRITE_PREVIEW=true

python -m src.main
open out/preview.html   # 生成された HTML を確認
```

ログに 2 ジャンル × 数本のニュースタイトルが出れば OK。

### 5. Railway デプロイ

1. https://railway.app/new → **Deploy from GitHub repo** → `news-report-bot`
2. **Variables** タブで上表の env を登録（`.env` ファイルは Docker イメージに入らない）
3. **Settings** で Cron Schedule が `0 21 * * *` になっていることを確認（`railway.json` が反映される想定。されなければ UI で設定）
4. Restart Policy: **Never**（cron で 1 回実行して停止するのが正）

### 6. 動作確認

- Railway ログで `=== news-report-bot start ===` → `GitHub Pages に公開しました` → `Slack 通知完了` が流れていること
- 公開 URL を開いてレポートが更新されていること、Slack に通知が届くこと

---

## テスト

```bash
python3 tests/test_security.py   # 外部に接続しない。起動時チェック・エラー通知・再試行を確認
```

---

## デプロイ

```bash
git add <ファイル>
git commit -m "..."
git push origin main   # Railway が自動デプロイ
```

---

## よくあるエラーと対処

| エラー | 原因 | 対処 |
|---|---|---|
| ログに `必須の環境変数が未設定です: ...` で終了コード 1 | Railway Variables の登録漏れ | 表示された変数を Railway に追加 → redeploy |
| ログに `GITHUB_REPO=... はコード本体のリポジトリです` | 公開先がコード本体のリポジトリ | `news-report-pages` などの専用リポジトリに変更 |
| Slack に `⚠️ ニュースレポート生成失敗: <例外の種類>（ジャンル: ...）` | リサーチまたは公開の失敗 | 詳細（例外メッセージ）は Railway のログにだけ出る。ログで原因を確認 |
| `Claude レスポンスから JSON 配列を抽出できませんでした` | Claude が ```json フェンスを付けずに返した | `config/prompts.yaml` のフォーマット指示を強化、または `src/researcher.py::_extract_json_array` を拡張 |
| ログに `max_tokens に達して出力が途中で切れました` | thinking のトークンも `max_tokens` (16000) に含まれる | `src/researcher.py` の `_EFFORT` を下げる (`low`)。非ストリーミングのため `max_tokens` はこれ以上上げにくい |
| `anthropic.BadRequestError` (400) | Claude Sonnet 5.5 が拒否する設定を送った (`temperature` / `top_p` / `top_k`、`thinking` の `budget_tokens` / `disabled`、`tool_choice` の `any` / `tool`、assistant prefill) | これらの設定は使わない。ツールは `tool_choice: auto` のまま、プロンプトで指示する |
| `anthropic.RateLimitError` / 529 | API のレート上限・過負荷 | 30→60→120 秒の再試行で足りなければ時間をずらす、`CLAUDE_MODEL` を下位モデルに変更、上限引き上げ |
| GitHub API 401 / 403 / 404 | トークンの期限切れ・権限不足・リポジトリ違い | トークンを再発行（Contents: Read and write、対象は `GITHUB_REPO` のみ） |
| Railway Cron が発火しない | `railway.json` の cronSchedule が読み込まれていない | Railway UI の Settings で手動設定（`0 21 * * *`） |

---

## 将来の拡張メモ

- **ジャンル追加**: `config/prompts.yaml` に genre を足すだけで本数に制限なし（呼び出し回数と待ち時間は増える）。
- **過去ログ蓄積**: 公開用リポジトリに日付別ファイルとして残せば、過去のレポートを検索可能な形で蓄積できる。
