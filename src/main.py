"""エントリーポイント。Railway cron から 1 回実行され、完了したら exit する。"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import List

from . import renderer, report_publisher, slack_notifier
from .config import OUT_DIR, dry_run, missing_required_env, write_preview
from .config import load_genres
from .models import GenreConfig, GenreReport
from .researcher import research_genre


# --- logging ----------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("news-report-bot")


# --- helpers ----------------------------------------------------------------


_GENRE_INTERVAL_SEC = 90  # ジャンル間のウェイト（レートリミット対策）


class GenreResearchError(RuntimeError):
    """ジャンル単位のリサーチ失敗。Slack 通知にはジャンル名と元の例外の種類だけを出す。"""

    def __init__(self, genre_key: str, cause_type: str) -> None:
        super().__init__(f"[{genre_key}] {cause_type}")
        self.genre_key = genre_key
        self.cause_type = cause_type


def failure_notice(exc: BaseException) -> str:
    """Slack に送るエラー通知。例外メッセージ全文や API レスポンス本文は含めない。

    詳細は Railway のログ (log.exception) にだけ出す。
    """
    if isinstance(exc, GenreResearchError):
        return f"⚠️ ニュースレポート生成失敗: {exc.cause_type}（ジャンル: {exc.genre_key}）"
    return f"⚠️ ニュースレポート生成失敗: {type(exc).__name__}"


def _fetch_sequential(genres: List[GenreConfig]) -> List[GenreReport]:
    """ジャンルを順次リサーチする。

    並列実行すると 2 リクエストが同時に走り 30,000 input tokens/分 の
    レートリミットを超えやすいため、順次実行 + ジャンル間にウェイトを設けた。
    1 日 1 回の朝 6 時実行なので所要時間の増加は問題なし。
    """
    import time

    reports: List[GenreReport] = []
    for idx, g in enumerate(genres):
        if idx > 0:
            log.info("レートリミット対策: %d 秒ウェイト中...", _GENRE_INTERVAL_SEC)
            time.sleep(_GENRE_INTERVAL_SEC)
        try:
            items = research_genre(g)
            reports.append(GenreReport(config=g, items=items))
        except Exception as e:
            log.exception("[%s] リサーチ失敗: %s", g.key, e)
            raise GenreResearchError(g.key, type(e).__name__) from e
    return reports


def _write_preview_file(html: str) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / "preview.html"
    path.write_text(html, encoding="utf-8")
    return path


# --- main -------------------------------------------------------------------


def run_once() -> int:
    log.info("=== news-report-bot start (dry_run=%s) ===", dry_run())

    # Claude の呼び出し (課金) を始める前に、必須の環境変数を確認する。
    missing = missing_required_env()
    if missing:
        log.error("必須の環境変数が未設定です: %s", ", ".join(missing))
        return 1
    if not dry_run():
        report_publisher.warn_if_code_repo(os.environ.get("GITHUB_REPO", ""))

    try:
        genres = load_genres()
        log.info("対象ジャンル: %s", [g.key for g in genres])

        sections = _fetch_sequential(genres)

        subject = renderer.subject_line()
        html = renderer.render_email(sections, subject)
        log.info("HTML 生成完了: %d bytes", len(html))

        if write_preview():
            path = _write_preview_file(html)
            log.info("プレビュー HTML を書き出しました: %s", path)

        if dry_run():
            log.info("DRY_RUN=true のため GitHub Pages 公開・Slack 通知はスキップします（subject=%s）", subject)
        else:
            url = report_publisher.publish(html)
            slack_notifier.notify(url, subject)

        log.info("=== news-report-bot done ===")
        return 0

    except Exception as e:
        log.exception("ジョブ失敗: %s", e)
        if not dry_run():
            try:
                slack_notifier.notify("https://github.com", failure_notice(e))
            except Exception as inner:  # noqa: BLE001
                log.exception("Slack エラー通知にも失敗: %s", inner)
        return 1


if __name__ == "__main__":
    sys.exit(run_once())
