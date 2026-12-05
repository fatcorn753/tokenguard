#!/usr/bin/env python3
"""UserPromptSubmit hook: 週の使用上限の消費がペースより先行していたら、節約寄りに動くよう Claude に伝える。

ペース = 週の使用率 ÷ 週の経過率(経過率 = 1 − リセットまでの時間 ÷ 7 日)。
- 1.0 以上: 委任の基準を下げ、別件では /clear を勧めるよう伝える
- 1.2 以上(または使用率 95% 以上): 加えて、モデルや effort を下げること、重い作業をリセット後に回すことを提案させる
同じ会話では段階が上がったときだけ伝える(毎回差し込むと、その分だけ文脈が増えるため)。

使用率は Claude Code 本体と同じ /api/oauth/usage から取る。hook の入力にも、デスクトップアプリでは
statusLine にも使用率が来ないため(2.1.319 で確認)。公開されていない API なので、失敗したら何もしない。
ログイン情報は macOS の Keychain(Claude Code-credentials)から読み、Anthropic にだけ送る。期限切れなら `claude auth status` を 1 回走らせて
本体に更新させ、読み直す(refreshToken は使わない)。取得結果は 10 分保存して、呼び出しを抑える。

TOKENGUARD_USAGE_PACE=off で無効。TOKENGUARD_STATE で状態の置き場を変えられる。
TOKENGUARD_USAGE_FILE に API 応答の JSON ファイルを渡すと、取得の代わりにそれを使う(テスト用)。

API から取り直すたびに、使用率を usage_log.jsonl に 1 行足す(時刻・週と 5 時間の使用率)。
会話ログの呼び出し(モデルごとの重み付きトークン)と時刻で突き合わせ、モデルごとの 1 トークンあたりの枠の減り方を
あとで比べるための記録。取得は 10 分おきなので粒度は粗い。
"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

STATE = Path(os.environ.get("TOKENGUARD_STATE", Path.home() / ".cache" / "tokenguard"))
CACHE = STATE / "usage.json"
SEEN = STATE / "usage_pace_seen.json"
LOG = STATE / "usage_log.jsonl"
URL = "https://api.anthropic.com/api/oauth/usage"
TTL = 600
WEEK = 7 * 86400
# 週の初めは経過率が小さく、比が暴れる。使用率が経過率より 5 ポイント以上多いときだけ先行とみなす
MIN_GAP = 5.0


def credential() -> dict:
    r = subprocess.run(["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                       capture_output=True, text=True, timeout=5)
    return (json.loads(r.stdout).get("claudeAiOauth") or {}) if r.returncode == 0 else {}


def valid(o: dict) -> bool:
    return bool(o.get("accessToken")) and o.get("expiresAt", 0) / 1000 >= time.time() + 60


def token() -> str | None:
    o = credential()
    if not valid(o) and o:
        # 期限切れ: 公式 CLI に更新させる(`claude auth status` が実行時に更新する。2026-12-05 実測)。
        # refreshToken を自分で使うと回転して本体のログインを壊しうるので、更新は必ず本体に任せる
        exe = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
        try:
            subprocess.run([exe, "auth", "status"], capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        o = credential()
    return o.get("accessToken") if valid(o) else None


def fetch() -> dict | None:
    fake = os.environ.get("TOKENGUARD_USAGE_FILE")
    if fake:
        return json.loads(Path(fake).read_text())
    try:
        c = json.loads(CACHE.read_text())
        if time.time() - c["fetched_at"] < TTL:
            return c["usage"]
    except (OSError, ValueError, KeyError):
        pass
    t = token()
    if not t:
        return None
    req = urllib.request.Request(URL, headers={"Authorization": f"Bearer {t}", "anthropic-beta": "oauth-2025-04-20",
                                               "User-Agent": "tokenguard"})
    with urllib.request.urlopen(req, timeout=5) as r:
        usage = json.load(r)
    STATE.mkdir(parents=True, exist_ok=True)
    now = time.time()
    CACHE.write_text(json.dumps({"fetched_at": now, "usage": usage}))
    log(now, usage)
    return usage


def log(now: float, usage: dict) -> None:
    row = {"ts": round(now)}
    for key, name in (("seven_day", "week"), ("five_hour", "h5")):
        w = usage.get(key) or {}
        if w.get("utilization") is not None:
            row[name] = w.get("utilization_precise") or w["utilization"]
            row[name + "_reset"] = w.get("resets_at")
    with LOG.open("a") as f:
        f.write(json.dumps(row) + "\n")


def level(used: float, elapsed: float) -> int:
    if used >= 95:
        return 2
    if used - elapsed * 100 < MIN_GAP:
        return 0
    pace = used / max(elapsed * 100, 1e-9)
    return 2 if pace >= 1.2 else 1 if pace >= 1.0 else 0


def message(lv: int, used: float, elapsed: float, reset: float) -> str:
    when = datetime.fromtimestamp(reset).strftime("%m-%d %H:%M")
    head = (f"[tokenguard] 週の使用量がペースより先行しています(使用 {used:.0f}% / 経過 {elapsed * 100:.0f}%、"
            f"ペース {used / max(elapsed * 100, 1e-9):.2f}、リセット {when})。")
    body = ("この会話では委任の基準を下げる: 初見 2 ファイル以上の下調べも delegate survey、"
            "100 行未満のログ・資料も delegate summarize に任せる。長い会話で別件に移るときは /clear を勧める。")
    if lv >= 2:
        body += "加えて、Sonnet か effort を下げること、bench など重い作業をリセット後に回すことをユーザーに一言提案する。"
    return head + body


def main() -> None:
    if os.environ.get("TOKENGUARD_USAGE_PACE", "on").lower() in ("off", "0", "false"):
        return
    data = json.load(sys.stdin)
    if (data.get("prompt") or "").lstrip().startswith("<"):  # 自動の差し込みでは API を呼ばない
        return
    wk = (fetch() or {}).get("seven_day") or {}
    if wk.get("utilization") is None or not wk.get("resets_at"):
        return
    used = float(wk.get("utilization_precise") or wk["utilization"])
    reset = datetime.fromisoformat(wk["resets_at"]).timestamp()
    elapsed = min(max(1 - (reset - time.time()) / WEEK, 0.0), 1.0)
    lv = level(used, elapsed)
    sid = data.get("session_id") or ""
    try:
        seen = json.loads(SEEN.read_text())
    except (OSError, ValueError):
        seen = {}
    prev = seen.get(sid, 0)
    seen[sid] = lv
    STATE.mkdir(parents=True, exist_ok=True)
    SEEN.write_text(json.dumps(dict(list(seen.items())[-200:])))
    if lv <= prev:
        return
    msg = message(lv, used, elapsed, reset)
    print(json.dumps({"systemMessage": msg.split("。")[0] + "。",
                      "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": msg}},
                     ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # 取得や解析の失敗で依頼を止めない
