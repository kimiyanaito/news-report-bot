"""外部に接続しないテスト (実 .env は読まない)。実行: python3 tests/test_security.py"""
import os
import sys
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 実 .env を読み込まない (本物の秘密情報をテストプロセスに入れない)
import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *a, **k: False

import httpx  # noqa: E402
import anthropic  # noqa: E402

from src import config, main, report_publisher, researcher  # noqa: E402
from src.models import GenreConfig, GenreReport  # noqa: E402

failures = []
ENV_NAMES = ["ANTHROPIC_API_KEY", "GITHUB_TOKEN", "GITHUB_REPO", "SLACK_BOT_TOKEN",
             "SLACK_CHANNEL_ID", "DRY_RUN"]
FULL = {"ANTHROPIC_API_KEY": "sk-ant-test", "GITHUB_TOKEN": "gh-test",
        "GITHUB_REPO": "owner/news-report-pages", "SLACK_BOT_TOKEN": "xoxb-test",
        "SLACK_CHANNEL_ID": "CTEST"}


def check(label, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {got} (期待 {want})")
    if not ok:
        failures.append(label)


def with_env(env):
    for n in ENV_NAMES:
        os.environ.pop(n, None)
    os.environ.update(env)


# ── 起動時チェック ────────────────────────────────────────────
with_env({})
check("全部未設定 (DRY_RUN=false)", config.missing_required_env(), ["ANTHROPIC_API_KEY", "GITHUB_TOKEN", "GITHUB_REPO", "SLACK_BOT_TOKEN", "SLACK_CHANNEL_ID"])
for k in FULL:
    with_env({kk: v for kk, v in FULL.items() if kk != k})
    check(f"{k} だけ欠け", config.missing_required_env(), [k])
with_env({**FULL, "SLACK_CHANNEL_ID": "   "})
check("空白だけの値は未設定扱い", config.missing_required_env(), ["SLACK_CHANNEL_ID"])
with_env(FULL)
check("全部そろっている", config.missing_required_env(), [])
with_env({"DRY_RUN": "true"})
check("DRY_RUN=true: ANTHROPIC_API_KEY だけ必須", config.missing_required_env(), ["ANTHROPIC_API_KEY"])
with_env({"DRY_RUN": "true", "ANTHROPIC_API_KEY": "sk-ant-test"})
check("DRY_RUN=true: GITHUB_*/SLACK_* なしで OK", config.missing_required_env(), [])

# run_once: 足りなければ Claude を呼ぶ前に終了コード 1
called = []
with mock.patch.object(main, "research_genre", lambda g: called.append(g.key) or []), \
        mock.patch.object(main.slack_notifier, "notify", lambda *a, **k: called.append("slack")):
    with_env({})
    check("run_once: 必須変数なし → 終了コード1", main.run_once(), 1)
    check("run_once: Claude も Slack も呼ばない", called, [])

# ── エラー通知の内容 ──────────────────────────────────────────
SECRET_DETAIL = "token=ghp_SECRET123 body={'message':'Bad credentials'}"
sent = []
genres = [GenreConfig(key="finance", name="金融", emoji="", prompt="p"),
          GenreConfig(key="politics", name="政治", emoji="", prompt="p")]


def run_with(research, publish):
    sent.clear()
    with_env(FULL)
    with mock.patch.object(main, "load_genres", lambda: genres), \
            mock.patch.object(main, "research_genre", research), \
            mock.patch.object(main.report_publisher, "publish", publish), \
            mock.patch.object(main.slack_notifier, "notify", lambda url, text: sent.append(text)), \
            mock.patch.object(main.renderer, "render_email", lambda s, subj: "<html/>"), \
            mock.patch.object(main.renderer, "subject_line", lambda: "subj"), \
            mock.patch("time.sleep", lambda s: None):
        return main.run_once()


def boom(g):
    raise RuntimeError(SECRET_DETAIL)


rc = run_with(boom, lambda html: "https://x/")
check("リサーチ失敗: 終了コード1", rc, 1)
check("通知にジャンル名と例外の種類", ("finance" in sent[0], "RuntimeError" in sent[0]), (True, True))
check("通知に例外メッセージ・秘密を含まない", ("ghp_SECRET123" in sent[0], "Bad credentials" in sent[0], "token=" in sent[0]), (False, False, False))


def boom_publish(html):
    raise RuntimeError("GitHub API エラー: status=401, body=" + SECRET_DETAIL)


rc = run_with(lambda g: [], boom_publish)
check("公開失敗: 終了コード1", rc, 1)
check("公開失敗の通知に本文を含まない", ("401" in sent[0], "ghp_SECRET123" in sent[0], "RuntimeError" in sent[0]), (False, False, True))
check("failure_notice (ジャンルなし)", main.failure_notice(ValueError("secret")), "⚠️ ニュースレポート生成失敗: ValueError")
check("failure_notice (ジャンルあり)", main.failure_notice(main.GenreResearchError("politics", "TimeoutError")),
      "⚠️ ニュースレポート生成失敗: TimeoutError（ジャンル: politics）")

# ── 429 / 529 の再試行 ───────────────────────────────────────
REQ = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


def api_error(status):
    return anthropic.APIStatusError("err", response=httpx.Response(status, request=REQ), body=None)


class FakeMessages:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = 0

    def create(self, **kw):
        self.calls += 1
        if self.statuses:
            s = self.statuses.pop(0)
            if s:
                raise api_error(s)
        return "OK"


class FakeClient:
    def __init__(self, statuses):
        self.messages = FakeMessages(statuses)


def retry_case(statuses):
    waits = []
    client = FakeClient(statuses)
    with mock.patch("time.sleep", lambda s: waits.append(s)):
        try:
            result = researcher._create_with_retry(client, "finance", {})
        except anthropic.APIStatusError as e:
            result = f"raised:{e.status_code}"
    return result, waits, client.messages.calls


check("429 を 2 回 → 成功 (待ちが伸びる)", retry_case([429, 429, None]), ("OK", [30, 60], 3))
check("529 を 1 回 → 成功", retry_case([529, None]), ("OK", [30], 2))
check("429 と 529 の混在", retry_case([429, 529, 429, None]), ("OK", [30, 60, 120], 4))
check("429 が続く → 3 回待って諦める", retry_case([429, 429, 429, 429, 429]), ("raised:429", [30, 60, 120], 4))
check("400 は再試行しない", retry_case([400, None]), ("raised:400", [], 1))
check("500 は再試行しない", retry_case([500, None]), ("raised:500", [], 1))
check("エラーなし", retry_case([None]), ("OK", [], 1))

# ── 公開先リポジトリ ──────────────────────────────────────────
check("コード本体のリポジトリ → 警告", report_publisher.warn_if_code_repo("kimiyanaito/news-report-bot"), True)
check("大文字小文字を区別しない", report_publisher.warn_if_code_repo("Owner/News-Report-Bot"), True)
check("公開専用リポジトリ → 警告なし", report_publisher.warn_if_code_repo("kimiyanaito/news-report-pages"), False)


# ── モデル移行 (claude-sonnet-5-5) ────────────────────────────
os.environ.pop("CLAUDE_MODEL", None)
check("既定モデルは claude-sonnet-5-5", config.claude_model(), "claude-sonnet-5-5")

captured = []


class CaptureMessages:
    def create(self, **kw):
        captured.append(kw)
        return types_ns.SimpleNamespace(content=[], stop_reason="end_turn")


import types as types_ns  # noqa: E402


class CaptureClient:
    messages = CaptureMessages()


researcher._call_claude(CaptureClient(), "finance", "prompt")
researcher._call_claude(CaptureClient(), "finance", "prompt", is_retry=True)
BANNED = ("tool_choice", "temperature", "top_p", "top_k", "thinking")
for i, label in enumerate(("通常", "再試行")):
    kw = captured[i]
    check(f"{label}: モデルは claude-sonnet-5-5", kw["model"], "claude-sonnet-5-5")
    check(f"{label}: 400 になる設定を送らない", [k for k in BANNED if k in kw], [])
    check(f"{label}: effort を明示", kw["output_config"], {"effort": "medium"})
    check(f"{label}: ツールは web_search のみ", [t["name"] for t in kw["tools"]], ["web_search"])
    check(f"{label}: prefill なし (最後は user)", kw["messages"][-1]["role"], "user")

# 再試行経路 (検索未使用 → 強化プロンプト) でも tool_choice を送らない
calls = []


def fake_response(with_search, text):
    blocks = []
    if with_search:
        blocks += [types_ns.SimpleNamespace(type="server_tool_use"),
                   types_ns.SimpleNamespace(type="web_search_tool_result")]
    blocks.append(types_ns.SimpleNamespace(type="text", text=text))
    return types_ns.SimpleNamespace(content=blocks, stop_reason="end_turn")


GOOD = """```json
[{"title":"t","summary":"s","sources":[{"name":"n","url":"https://example.com/a"}]}]
```"""
queue = [fake_response(False, "検索なし"), fake_response(True, GOOD)]


class RetryMessages:
    def create(self, **kw):
        calls.append(kw)
        return queue.pop(0)


class RetryClient:
    messages = RetryMessages()


with mock.patch.object(researcher, "Anthropic", lambda api_key: RetryClient()), \
        mock.patch.object(researcher, "anthropic_api_key", lambda: "k"), \
        mock.patch("time.sleep", lambda s: None):
    try:
        items = researcher.research_genre(genres[0])
    except Exception as e:  # noqa: BLE001
        items = f"error:{type(e).__name__}:{e}"
check("検索未使用 → 再試行で記事を取得", (len(calls), isinstance(items, list)), (2, True))
check("再試行でも tool_choice を送らない", ["tool_choice" in c for c in calls], [False, False])
check("再試行のプロンプトに web_search の指示", "web_search" in calls[1]["messages"][0]["content"], True)

# max_tokens / refusal の警告
with mock.patch.object(researcher.log, "warning") as warn:
    researcher._warn_if_truncated("finance", types_ns.SimpleNamespace(stop_reason="max_tokens"))
    researcher._warn_if_truncated("finance", types_ns.SimpleNamespace(stop_reason="end_turn"))
    researcher._warn_if_truncated("finance", types_ns.SimpleNamespace(stop_reason="refusal", stop_details=types_ns.SimpleNamespace(category="general_harms")))
check("max_tokens と refusal だけ警告", warn.call_count, 2)

# ── その他 ────────────────────────────────────────────────────
src = open(os.path.join(ROOT, "src", "config.py"), encoding="utf-8").read()
check("load_dotenv は override=False", ("override=False" in src, "override=True" in src), (True, False))
check("メール関連の関数が残っていない", any(w in src for w in ("gmail_", "recipient_email")), False)
check("email_sender.py は存在しない", os.path.exists(os.path.join(ROOT, "src", "email_sender.py")), False)

print()
if failures:
    print(f"FAILED ({len(failures)}): {failures}")
    sys.exit(1)
print("ALL PASSED")
