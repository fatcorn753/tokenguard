#!/usr/bin/env python3
"""`delegate edit`(1〜2 ファイルの機械的な編集)の正確さを、正解判定つきの 10 題で測る。

各題は、小さな Python プロジェクトを作った git リポジトリに、機械的な編集を 1 つ頼み、
(1) 既存テストが通る (2) その題の合否検査を満たす (3) 触ってよいファイルの外を触っていない、
の 3 つがそろえば合格とする。モデルが答えをごまかしても通らないよう、検査は結果のコードを直接見る。

使い方: python3 bench/edit_bench.py --models gemini-4-hydrogen-high,gemini-4-neon-medium --reps 2
結果: ~/.cache/tokenguard/bench/exp1204/edit.jsonl に 1 試行 1 行で追記する。
agy は作業ディレクトリの外に書けず、テストを実行できない(delegate の edit の仕様)。
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# pytest の入った Python(既定は casino-bot の venv。BENCH_PY で変える)
PY = os.environ.get("BENCH_PY", str(Path.home() / "artistme/python/casino-bot/.venv/bin/python"))
OUT = Path.home() / ".cache" / "tokenguard" / "bench" / "exp1204" / "edit.jsonl"

FILES = {
    "shop/pricing.py": '''TAX = 0.1


def calc_total(prices, discount):
    total = 0
    for p in prices:
        total = total + p
    return total * (1 - discount) * (1 + TAX)


def apply_coupon(total, code):
    if code == "HALF":
        return total * 0.5
    return total


def label(name, qty):
    return "%s x%d" % (name, qty)
''',
    "shop/cart.py": '''import os
import sys

from shop.pricing import calc_total, label


class Cart:
    def __init__(self):
        self.items = {}

    def add(self, name, price, qty=1):
        self.items[name] = (price, qty)

    def total(self, discount=0):
        prices = []
        for name, (price, qty) in self.items.items():
            prices.append(price * qty)
        return calc_total(prices, discount)

    def lines(self):
        return [label(n, q) for n, (p, q) in self.items.items()]
''',
    "shop/cli.py": '''import argparse

from shop.cart import Cart


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("price", type=float)
    args = ap.parse_args(argv)
    c = Cart()
    c.add(args.name, args.price)
    print(round(c.total(), 2))
    return 0
''',
    "shop/__init__.py": "",
    "tests/test_shop.py": '''from shop.cart import Cart
from shop.pricing import apply_coupon, calc_total, label


def test_total():
    assert abs(calc_total([100, 100], 0.5) - 110) < 1e-9


def test_coupon():
    assert apply_coupon(100, "HALF") == 50
    assert apply_coupon(100, "X") == 100


def test_label():
    assert label("a", 2) == "a x2"


def test_cart():
    c = Cart()
    c.add("a", 100, 2)
    assert abs(c.total(0.5) - 110) < 1e-9
    assert c.lines() == ["a x2"]
''',
    "README.md": "# shop\\n\\nデフォルトの税率は 10% です。\\n",
}


def read(root: Path, rel: str) -> str:
    return (root / rel).read_text()


def funcs(src: str, public_only=False):
    out = []
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not (public_only and n.name.startswith("_")):
            out.append(n)
    return out


def run_cli(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([PY, "-c", "import sys;from shop.cli import main;sys.exit(main(sys.argv[1:]))", *args],
                          cwd=root, capture_output=True, text=True, timeout=30)


# 題: (id, 依頼文, 触ってよいファイル, 合否検査(root -> 失敗理由 or None))
def t_rename(root):
    allsrc = "".join(read(root, f) for f in ("shop/pricing.py", "shop/cart.py", "tests/test_shop.py"))
    if "calc_total" in allsrc:
        return "旧名が残っている"
    return None if "compute_total" in read(root, "shop/pricing.py") else "新名がない"


def t_hints(root):
    bad = [f.name for f in funcs(read(root, "shop/pricing.py")) if f.returns is None or any(a.annotation is None for a in f.args.args)]
    return f"型注釈のない関数: {bad}" if bad else None


def t_doc(root):
    bad = [f.name for f in funcs(read(root, "shop/pricing.py"), True) if not ast.get_docstring(f)]
    return f"docstring のない関数: {bad}" if bad else None


def t_const(root):
    src = read(root, "shop/pricing.py")
    if re.search(r"return total \* 0\.5", src):
        return "0.5 が残っている"
    return None if re.search(r"^[A-Z_]+\s*=\s*0\.5", src, re.M) else "定数がない"


def t_fstring(root):
    src = read(root, "shop/pricing.py")
    return "% 書式が残っている" if re.search(r'"\s*%\s*\(?\w', src) else None


def t_unused(root):
    src = read(root, "shop/cart.py")
    return "未使用の import が残っている" if re.search(r"^import (os|sys)$", src, re.M) else None


def t_listcomp(root):
    for n in ast.walk(ast.parse(read(root, "shop/cart.py"))):
        if isinstance(n, ast.FunctionDef) and n.name == "total":
            if any(isinstance(x, ast.For) for x in ast.walk(n)):
                return "for ループが残っている"
            return None if any(isinstance(x, (ast.ListComp, ast.GeneratorExp)) for x in ast.walk(n)) else "内包表記がない"
    return "total がない"


def t_flag(root):
    r = run_cli(root, "a", "100", "--quiet")
    return None if r.returncode == 0 and r.stdout.strip() == "" else f"--quiet が効かない: rc={r.returncode} out={r.stdout!r} err={r.stderr[-120:]!r}"


def t_test(root):
    p = root / "tests" / "test_cart_more.py"
    if not p.exists():
        return "テストファイルがない"
    r = subprocess.run([PY, "-m", "pytest", "-q", str(p)], cwd=root, capture_output=True, text=True, timeout=60)
    n = len(re.findall(r"^def test_", p.read_text(), re.M))
    return None if r.returncode == 0 and n >= 2 else f"テスト不合格か 2 本未満: rc={r.returncode} n={n}"


def t_readme(root):
    r = read(root, "README.md")
    return None if "10%" in r and "0.1" in r else "README に 0.1 の言及がない"


TASKS = [
    ("rename", "shop/pricing.py の関数 calc_total を compute_total に改名し、呼び出し側(shop/cart.py と tests/test_shop.py)も直す。", {"shop/pricing.py", "shop/cart.py", "tests/test_shop.py"}, t_rename),
    ("hints", "shop/pricing.py のすべての関数の引数と戻り値に型注釈を付ける。振る舞いは変えない。", {"shop/pricing.py"}, t_hints),
    ("doc", "shop/pricing.py の公開関数すべてに 1 行の日本語 docstring を付ける。", {"shop/pricing.py"}, t_doc),
    ("const", "shop/pricing.py の apply_coupon にある半額の係数 0.5 を、モジュール先頭の定数 HALF_RATE に置き換える。", {"shop/pricing.py"}, t_const),
    ("fstring", "shop/pricing.py の % 書式の文字列を f 文字列に直す。", {"shop/pricing.py"}, t_fstring),
    ("unused", "shop/cart.py の未使用の import を削除する。", {"shop/cart.py"}, t_unused),
    ("listcomp", "shop/cart.py の Cart.total の for ループを内包表記に置き換える。結果は変えない。", {"shop/cart.py"}, t_listcomp),
    ("flag", "shop/cli.py に --quiet フラグを足す。指定したときは合計を表示しない。", {"shop/cli.py"}, t_flag),
    ("test", "tests/test_cart_more.py を新しく作り、Cart の add と lines のテストを 2 本以上書く(pytest 形式)。", {"tests/test_cart_more.py"}, t_test),
    ("readme", "README.md の税率の説明に、コード上の値 0.1 も併記する(「10%(0.1)」の形)。", {"README.md"}, t_readme),
]


def git(root: Path, *a: str) -> str:
    return subprocess.run(["git", "-c", "user.email=b@b", "-c", "user.name=b", *a], cwd=root, capture_output=True, text=True).stdout


def trial(model: str, tid: str, prompt: str, allowed: set[str], check, rep: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="editbench-") as d:
        root = Path(d)
        for rel, body in FILES.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(body.replace("\\n", "\n"))
        git(root, "init", "-q")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "base")
        t0 = time.time()
        r = subprocess.run(["delegate", "edit", "--backend", "agy", "--no-fallback", "--model", model, "--timeout", "600",
                            "-C", str(root), prompt], capture_output=True, text=True, timeout=700)
        sec = time.time() - t0
        git(root, "add", "-A")
        changed = {p for p in git(root, "diff", "--cached", "--name-only", "base").split() if p}
        tests = subprocess.run([PY, "-m", "pytest", "-q", "-x", "tests/test_shop.py"], cwd=root,
                               capture_output=True, text=True, timeout=60)
        why = None
        if r.returncode != 0:
            why = f"delegate 失敗 rc={r.returncode}: {(r.stderr or '')[-160:]}"
        elif changed - allowed:
            why = f"範囲外のファイルを触った: {sorted(changed - allowed)}"
        elif tests.returncode != 0:
            why = f"既存テストが落ちた: {tests.stdout[-160:]}"
        else:
            try:
                why = check(root)
            except Exception as e:  # 結果のコードが壊れていて検査自体が失敗した
                why = f"検査が例外: {type(e).__name__}: {e}"
        return {"ts": time.time(), "model": model, "task": tid, "rep": rep, "ok": why is None, "why": why,
                "seconds": round(sec, 1), "changed": sorted(changed)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", required=True)
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--jobs", type=int, default=3)
    a = ap.parse_args()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    jobs = [(m, *t, rep) for m in a.models.split(",") for t in TASKS for rep in range(a.reps)]

    def run(j):
        m, tid, prompt, allowed, check, rep = j
        res = trial(m, tid, prompt, allowed, check, rep)
        with OUT.open("a") as f:
            f.write(json.dumps(res, ensure_ascii=False) + "\n")
        print(f"{m} {tid}#{rep}: {'OK' if res['ok'] else 'NG ' + str(res['why'])[:100]} ({res['seconds']}s)", flush=True)

    with ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(run, jobs))


if __name__ == "__main__":
    main()
