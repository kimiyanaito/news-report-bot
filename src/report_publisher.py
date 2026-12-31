"""GitHub Pages に HTML レポートを公開する。

GitHub Contents API を使って gh-pages ブランチの index.html を更新する。
更新後、https://<owner>.github.io/<repo>/ でレポートが閲覧できる。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
import urllib.error
import urllib.request
from datetime import datetime

import pytz

from .config import timezone_name

log = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"

# 一時的な障害（GitHub 側の 5xx、通信エラー）のときの再試行の待ち時間（秒）。
# 2027-01-01 に index.html の更新で status=500（本文なし）が1回返り、レポートが公開されなかった。
RETRY_WAITS_SEC = (10, 30, 60)


class GitHubAPIError(RuntimeError):
    """GitHub API のエラー。status は HTTP ステータス（通信エラーは None）。"""

    def __init__(self, message: str, status: int | None):
        super().__init__(message)
        self.status = status

    @property
    def retryable(self) -> bool:
        # 5xx と通信エラーは一時的な障害とみなす。409 は更新の競合（SHA が古い）なので取り直して再試行する。
        return self.status is None or self.status >= 500 or self.status == 409


# コード本体のリポジトリ名。公開先をここにすると、トークンがコードに書き込めてしまうため警告する。
CODE_REPO_NAME = "news-report-bot"


def warn_if_code_repo(repo: str) -> bool:
    """GITHUB_REPO がコード本体のリポジトリなら警告ログを出して True を返す。"""
    if repo.strip().split("/")[-1].lower() == CODE_REPO_NAME:
        log.warning(
            "GITHUB_REPO=%s はコード本体のリポジトリです。レポート公開専用の別リポジトリ "
            "(例: news-report-pages) に変更してください。",
            repo,
        )
        return True
    return False


def _github_token() -> str:
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise RuntimeError("環境変数 GITHUB_TOKEN が設定されていません")
    return token


def _github_repo() -> str:
    repo = os.environ.get("GITHUB_REPO", "")
    if not repo:
        raise RuntimeError("環境変数 GITHUB_REPO が設定されていません（例: kimiyanaito/news-report-bot）")
    return repo


def _api_request(method: str, path: str, body: dict | None = None) -> dict:
    """GitHub API にリクエストを送り、レスポンス JSON を返す。"""
    url = f"{GITHUB_API}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {_github_token()}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8", errors="replace")
        raise GitHubAPIError(
            f"GitHub API エラー: status={e.code}, path={path}, body={error_body}", e.code
        ) from e
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise GitHubAPIError(
            f"GitHub API 通信エラー: path={path}, error={type(e).__name__}", None
        ) from e


def _get_file_sha(repo: str, path: str, branch: str) -> str | None:
    """ファイルの SHA を取得する。ファイルが存在しない場合は None を返す。"""
    try:
        result = _api_request("GET", f"/repos/{repo}/contents/{path}?ref={branch}")
        return result.get("sha")
    except RuntimeError as e:
        if "status=404" in str(e):
            return None
        raise


def _ensure_branch_exists(repo: str, branch: str) -> None:
    """ブランチが存在しなければ main/master から作成する。"""
    # ブランチ一覧を取得
    try:
        _api_request("GET", f"/repos/{repo}/git/ref/heads/{branch}")
        return  # 既に存在する
    except RuntimeError as e:
        if "status=404" not in str(e):
            raise

    # main ブランチの最新コミット SHA を取得
    for base in ("main", "master"):
        try:
            ref_data = _api_request("GET", f"/repos/{repo}/git/ref/heads/{base}")
            base_sha = ref_data["object"]["sha"]
            break
        except RuntimeError:
            continue
    else:
        raise RuntimeError("main または master ブランチが見つかりません")

    # 新しいブランチを作成
    _api_request("POST", f"/repos/{repo}/git/refs", {
        "ref": f"refs/heads/{branch}",
        "sha": base_sha,
    })
    log.info("ブランチ %s を作成しました", branch)


def publish(html: str) -> str:
    """HTML を GitHub Pages に公開し、閲覧用 URL を返す。

    GitHub 側の一時的な障害（5xx・通信エラー・SHA の競合）のときは、
    RETRY_WAITS_SEC の間隔で再試行する。それ以外のエラー（401/403/404/422 など）はすぐに失敗させる。
    """
    attempts = len(RETRY_WAITS_SEC) + 1
    for attempt in range(1, attempts + 1):
        try:
            return _publish_once(html)
        except GitHubAPIError as e:
            if not e.retryable or attempt == attempts:
                raise
            wait = RETRY_WAITS_SEC[attempt - 1]
            log.warning(
                "GitHub への公開に失敗しました (status=%s, %d/%d回目)。%d秒後に再試行します",
                e.status, attempt, attempts, wait,
            )
            time.sleep(wait)
    raise AssertionError("unreachable")


def _publish_once(html: str) -> str:
    repo = _github_repo()
    warn_if_code_repo(repo)
    branch = "gh-pages"
    file_path = "index.html"

    _ensure_branch_exists(repo, branch)

    # 既存ファイルの SHA を取得（更新時に必要。再試行のたびに取り直す）
    sha = _get_file_sha(repo, file_path, branch)

    tz = pytz.timezone(timezone_name())
    now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M JST")

    # HTML を Base64 エンコード
    content_b64 = base64.b64encode(html.encode("utf-8")).decode("ascii")

    body: dict = {
        "message": f"Update news report ({now_str})",
        "content": content_b64,
        "branch": branch,
    }
    if sha:
        body["sha"] = sha  # ファイル更新時は既存 SHA が必要

    _api_request("PUT", f"/repos/{repo}/contents/{file_path}", body)

    # GitHub Pages URL を生成
    owner, repo_name = repo.split("/", 1)
    url = f"https://{owner}.github.io/{repo_name}/"
    log.info("GitHub Pages に公開しました: %s", url)
    return url
