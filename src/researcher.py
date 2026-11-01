"""Claude Messages API の web_search ツールでニュースを収集する。"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from typing import Any, List

import pytz
from anthropic import Anthropic, APIStatusError

from .config import anthropic_api_key, claude_model, timezone_name
from .models import GenreConfig, NewsItem, Source

log = logging.getLogger(__name__)

# Claude ビルトインの web_search ツール
# https://docs.anthropic.com/en/docs/build-with-claude/tool-use/web-search
WEB_SEARCH_TOOL: dict[str, Any] = {
    "type": "web_search_20250305",
    "name": "web_search",
    "max_uses": 5,  # レートリミット対策（30k input tokens/分）
    "user_location": {
        "type": "approximate",
        "country": "JP",
        "timezone": "Asia/Tokyo",
    },
}

# ```json ... ``` のコードフェンスを抽出する正規表現
_JSON_FENCE_RE = re.compile(r"```json\s*(.*?)\s*```", re.DOTALL)


def _today_jst_str() -> str:
    tz = pytz.timezone(timezone_name())
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M (%a)")


def _format_prompt(template: str) -> str:
    """prompts.yaml 内の {today_jst} プレースホルダを置換する。

    JSON 例に波括弧が多数含まれるため、`str.format` ではなく
    プレーンな `replace` で対応する。
    """
    return template.replace("{today_jst}", _today_jst_str())


def _collect_text(response: Any) -> str:
    """Claude レスポンスから JSON 配列を含む text ブロックを返す。

    web_search 使用時の content 構造:
      [text(前置き)?, server_tool_use, web_search_tool_result, ...繰り返し, text(最終回答)]

    ただし最後の text ブロックが短い散文（JSON なし）で終わることがある。
    そのため:
      1. ```json フェンスを含む text ブロックを優先して返す
      2. なければ "[" を含む text ブロックのうち最も長いものを返す
      3. それもなければ全 text ブロックを結合して返す（フォールバック）
    """
    texts: list[str] = []
    for block in getattr(response, "content", []):
        if getattr(block, "type", None) == "text":
            t = getattr(block, "text", "")
            if t:
                texts.append(t)

    if not texts:
        return ""

    # 優先1: ```json フェンスを含むブロック（後ろから探す）
    for t in reversed(texts):
        if "```json" in t:
            log.debug("JSON フェンスを含む text ブロックを使用 (len=%d)", len(t))
            return t

    # 優先2: "[" を含む最長のブロック
    candidates = [t for t in texts if "[" in t and "]" in t]
    if candidates:
        best = max(candidates, key=len)
        log.debug("JSON 配列候補の最長 text ブロックを使用 (len=%d)", len(best))
        return best

    # フォールバック: 全 text ブロックを結合
    joined = "\n\n".join(texts)
    log.debug("全 text ブロックを結合して使用 (len=%d)", len(joined))
    return joined


def _web_search_was_used(response: Any) -> bool:
    """web_search ツールが実際に呼び出されたか判定する。

    サーバーサイドツール実行時のブロック型:
      - server_tool_use      : Claude がツール呼び出しを発行したブロック
      - web_search_tool_result: 検索結果が返ってきたブロック
    これらが 1 つでもあれば検索済みと判定する。
    """
    for block in getattr(response, "content", []):
        block_type = getattr(block, "type", None)
        if block_type in ("server_tool_use", "web_search_tool_result"):
            return True
    return False


def _extract_json_array(text: str) -> list[dict]:
    """レスポンステキストから JSON 配列を抽出してパースする。

    優先順位:
        1. ```json ... ``` フェンス内の内容
        2. テキスト全体から最初の JSON 配列らしき部分
    """
    # 1. フェンス内を優先
    m = _JSON_FENCE_RE.search(text)
    if m:
        payload = m.group(1).strip()
        try:
            data = json.loads(payload)
            if isinstance(data, list):
                return data
        except json.JSONDecodeError as e:
            log.warning("フェンス内 JSON のパースに失敗: %s", e)

    # 2. フォールバック: 最初の '[' から対応する ']' までを取り出して試す
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1 and end > start:
        candidate = text[start : end + 1]
        try:
            data = json.loads(candidate)
            if isinstance(data, list):
                return data
        except json.JSONDecodeError as e:
            log.warning("フォールバック JSON のパースに失敗: %s", e)

    raise ValueError("Claude レスポンスから JSON 配列を抽出できませんでした")


def _strip_cite_tags(text: str) -> str:
    """Claude の web_search が挿入する <cite> タグを除去し、中のテキストは保持する。"""
    # 開きタグ <cite ...> を除去
    text = re.sub(r"<cite[^>]*>", "", text, flags=re.IGNORECASE)
    # 閉じタグ </cite> を除去
    text = re.sub(r"</cite>", "", text, flags=re.IGNORECASE)
    return text.strip()


def _to_news_item(raw: dict) -> NewsItem | None:
    """1 要素 dict を NewsItem に変換。欠損時は None を返しスキップ。"""
    title = _strip_cite_tags(str(raw.get("title", ""))).strip()
    summary = _strip_cite_tags(str(raw.get("summary", ""))).strip()
    if not title or not summary:
        log.warning("title/summary が空の要素をスキップ: %s", raw)
        return None

    sources_raw = raw.get("sources") or []
    sources: list[Source] = []
    for s in sources_raw:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name", "")).strip()
        url = str(s.get("url", "")).strip()
        if not name or not url:
            continue
        sources.append(Source(name=name, url=url))

    if not sources:
        log.warning("sources が空のニュースをスキップ: %s", title)
        return None

    return NewsItem(title=title, summary=summary, sources=sources)


_RETRY_SUFFIX = (
    "\n\n**追加指示（必読）**: あなたのトレーニングデータは古い可能性があります。"
    "必ず web_search ツールを複数回使って本日のニュースを実際に検索し、"
    "実在する URL を取得してから回答してください。"
    "検索なしに学習データだけで回答することは厳禁です。"
)


# Claude Sonnet 5.5 では thinking (adaptive) が既定で有効。thinking のトークンも max_tokens に
# 含まれ出力として課金されるため、effort を明示して使いすぎを抑える。
# (多段のツール利用では medium から始めるのが公式の推奨。精度が足りなければ high に上げる)
_EFFORT = "medium"

# 429 (レート制限) / 529 (過負荷) は待ち時間を伸ばしながら再試行する。
# SDK 既定の短い再試行 (max_retries=2) で足りなかった場合の追加分。
_RETRY_STATUS_CODES = (429, 529)
_API_RETRY_WAITS_SEC = (30, 60, 120)


def _create_with_retry(client: Anthropic, genre_key: str, kwargs: dict[str, Any]) -> Any:
    """messages.create を呼ぶ。429/529 のときだけ、待ち時間を伸ばして数回再試行する。"""
    waits = list(_API_RETRY_WAITS_SEC)
    attempt = 0
    while True:
        try:
            return client.messages.create(**kwargs)
        except APIStatusError as e:
            status = getattr(e, "status_code", None)
            if status not in _RETRY_STATUS_CODES or attempt >= len(waits):
                raise
            wait = waits[attempt]
            attempt += 1
            log.warning(
                "[%s] Anthropic API %s。%d 秒待って再試行します (%d/%d)",
                genre_key, status, wait, attempt, len(waits),
            )
            time.sleep(wait)


def _call_claude(
    client: Anthropic,
    genre_key: str,
    prompt: str,
    *,
    is_retry: bool = False,
) -> Any:
    """Claude API を呼び出して response を返す。

    Claude Sonnet 5.5 は `tool_choice` の any / tool (ツールの強制使用) を 400 で拒否する。
    そのためツールは常に auto で、再試行時は _RETRY_SUFFIX で web_search の使用を指示する。
    temperature / top_p / top_k / thinking の budget も 400 になるので渡さない。
    """
    kwargs: dict[str, Any] = dict(
        model=claude_model(),
        max_tokens=16000,
        tools=[WEB_SEARCH_TOOL],
        output_config={"effort": _EFFORT},
        messages=[{"role": "user", "content": prompt}],
    )

    log.info(
        "[%s] Claude API 呼び出し開始 (model=%s, effort=%s, retry=%s)",
        genre_key,
        claude_model(),
        _EFFORT,
        is_retry,
    )
    return _create_with_retry(client, genre_key, kwargs)


def _warn_if_truncated(genre_key: str, response: Any) -> None:
    """出力が途中で切れた (max_tokens) / 拒否された (refusal) 場合にログへ警告を出す。

    thinking のトークンも max_tokens に含まれるため、JSON が途中で切れて 0 件になることがある。
    """
    stop = getattr(response, "stop_reason", None)
    if stop == "max_tokens":
        log.warning("[%s] max_tokens に達して出力が途中で切れました (thinking 分も含む)", genre_key)
    elif stop == "refusal":
        details = getattr(response, "stop_details", None)
        log.warning("[%s] リクエストが拒否されました (category=%s)", genre_key, getattr(details, "category", None))


def research_genre(genre: GenreConfig) -> List[NewsItem]:
    """1 ジャンル分のニュースを Claude で収集する。"""
    client = Anthropic(api_key=anthropic_api_key())
    prompt = _format_prompt(genre.prompt)

    # 1st attempt
    response = _call_claude(client, genre.key, prompt)
    log.info(
        "[%s] Claude API 応答 (stop_reason=%s, content blocks=%d)",
        genre.key,
        getattr(response, "stop_reason", "?"),
        len(getattr(response, "content", []) or []),
    )

    _warn_if_truncated(genre.key, response)

    # web_search が使われなかった場合はリトライ
    if not _web_search_was_used(response):
        import time as _time
        _RETRY_WAIT_SEC = 60
        log.warning(
            "[%s] web_search が使われませんでした。%d 秒ウェイト後に 強化プロンプトでリトライします。",
            genre.key,
            _RETRY_WAIT_SEC,
        )
        _time.sleep(_RETRY_WAIT_SEC)
        response = _call_claude(
            client,
            genre.key,
            prompt + _RETRY_SUFFIX,
            is_retry=True,
        )
        _warn_if_truncated(genre.key, response)
        log.info(
            "[%s] リトライ応答 (stop_reason=%s, content blocks=%d)",
            genre.key,
            getattr(response, "stop_reason", "?"),
            len(getattr(response, "content", []) or []),
        )
        if not _web_search_was_used(response):
            log.warning("[%s] リトライ後も web_search が使われませんでした。", genre.key)

    def _parse_items(resp: Any) -> list[NewsItem]:
        """レスポンスから NewsItem リストを抽出する。"""
        t = _collect_text(resp)
        if not t:
            return []
        try:
            raws = _extract_json_array(t)
        except ValueError:
            return []
        result = []
        for raw in raws:
            item = _to_news_item(raw) if isinstance(raw, dict) else None
            if item is not None:
                result.append(item)
        return result

    items = _parse_items(response)
    log.info("[%s] JSON パース成功: %d 件", genre.key, len(items))

    # 0 件の場合は強化プロンプトでリトライ
    if not items:
        import time as _time
        _RETRY_WAIT_SEC = 60
        log.warning(
            "[%s] 有効な記事が 0 件でした。%d 秒ウェイト後に 強化プロンプトでリトライします。",
            genre.key,
            _RETRY_WAIT_SEC,
        )
        _time.sleep(_RETRY_WAIT_SEC)
        response = _call_claude(
            client,
            genre.key,
            prompt + _RETRY_SUFFIX,
            is_retry=True,
        )
        _warn_if_truncated(genre.key, response)
        log.info(
            "[%s] リトライ応答 (stop_reason=%s, content blocks=%d)",
            genre.key,
            getattr(response, "stop_reason", "?"),
            len(getattr(response, "content", []) or []),
        )
        items = _parse_items(response)
        log.info("[%s] リトライ後: %d 件", genre.key, len(items))

    if not items:
        raise RuntimeError(f"[{genre.key}] 有効なニュース記事が 1 件も抽出できませんでした")

    log.info("[%s] 収集完了: %d 件", genre.key, len(items))
    for i, it in enumerate(items, 1):
        source_str = " | ".join(f"{s.name}" for s in it.sources)
        log.info("  %2d. %s  [%s]", i, it.title, source_str)

    return items
