"""GitHub Pages への公開の再試行のテスト（外部に接続しない）。

実行: python3 -m pytest tests/test_publish_retry.py
"""

import io
import json
import urllib.error

import pytest

from src import report_publisher as rp


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(code, body=b""):
    return urllib.error.HTTPError("https://api.github.com/x", code, "err", {}, io.BytesIO(body))


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test")
    monkeypatch.setenv("GITHUB_REPO", "owner/news-report-pages")
    monkeypatch.setattr(rp.time, "sleep", lambda s: None)


def _fake_urlopen(put_results, calls):
    """GET は成功、PUT は put_results の順に結果を返す。"""
    def urlopen(req, timeout=30):
        calls.append((req.get_method(), req.full_url))
        if req.get_method() == "GET":
            return FakeResp(json.dumps({"sha": "abc", "object": {"sha": "def"}}).encode())
        r = put_results.pop(0)
        if isinstance(r, Exception):
            raise r
        return FakeResp(json.dumps({"content": {}}).encode())
    return urlopen


def test_publish_succeeds_first_time(monkeypatch):
    calls = []
    monkeypatch.setattr(rp.urllib.request, "urlopen", _fake_urlopen(["ok"], calls))
    assert rp.publish("<html></html>") == "https://owner.github.io/news-report-pages/"
    assert sum(1 for m, _ in calls if m == "PUT") == 1


def test_publish_retries_on_500_then_succeeds(monkeypatch):
    calls = []
    monkeypatch.setattr(rp.urllib.request, "urlopen", _fake_urlopen([_http_error(500), "ok"], calls))
    assert rp.publish("<html></html>").endswith("news-report-pages/")
    assert sum(1 for m, _ in calls if m == "PUT") == 2


def test_publish_retries_on_network_error_and_conflict(monkeypatch):
    calls = []
    results = [urllib.error.URLError("reset"), _http_error(409), _http_error(502), "ok"]
    monkeypatch.setattr(rp.urllib.request, "urlopen", _fake_urlopen(results, calls))
    rp.publish("<html></html>")
    assert sum(1 for m, _ in calls if m == "PUT") == 4


def test_publish_gives_up_after_all_retries(monkeypatch):
    calls = []
    results = [_http_error(500)] * 4
    monkeypatch.setattr(rp.urllib.request, "urlopen", _fake_urlopen(results, calls))
    with pytest.raises(rp.GitHubAPIError) as ei:
        rp.publish("<html></html>")
    assert ei.value.status == 500
    assert sum(1 for m, _ in calls if m == "PUT") == 4


@pytest.mark.parametrize("code", [401, 403, 404, 422])
def test_publish_does_not_retry_client_errors(monkeypatch, code):
    calls = []
    monkeypatch.setattr(rp.urllib.request, "urlopen", _fake_urlopen([_http_error(code)], calls))
    with pytest.raises(rp.GitHubAPIError):
        rp.publish("<html></html>")
    assert sum(1 for m, _ in calls if m == "PUT") == 1


def test_sha_is_refetched_on_each_attempt(monkeypatch):
    calls = []
    monkeypatch.setattr(rp.urllib.request, "urlopen", _fake_urlopen([_http_error(409), "ok"], calls))
    rp.publish("<html></html>")
    sha_gets = [u for m, u in calls if m == "GET" and "/contents/index.html" in u]
    assert len(sha_gets) == 2
