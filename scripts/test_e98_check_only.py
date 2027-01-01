#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E98 回归单测：诊断型记录（`check_only`）不能切断「连续跳过」。

## 这条测试在防什么（2026-12-30 实测发现）

额度闸门提供 `--check` 模式：**只跑额度预检、不触发任务**。
但它**照样往正式历史** `memory/gate-history.jsonl` 写一行：

    {"ts": "...", "job": "daily-learning", "result": "ok",
     "reason": "gate_passed", "check_only": true}

这行与「真通过」**同形**。而读取方 `collect_history()` 原本只取
`(名称, 时间, 结果, 原因)` 四个字段 → **`check_only` 标记被丢掉**
→ 手动探测行成了替罪羊：

    一条诊断记录 → 把整段连续中断切断 → 30 天的枯竭被洗成 2 天
    → 判据报「现已恢复」→ 「该充值」这句话从来没被说出口

实测：**历史里所有 `ok` 全是 `check_only=True`**，从来没一次是真通过。

## 修法

`collect_history()` 带上 `check_only` → `judge()` 里把它**透明化**：
既不计入 skipped，也不打断 streak，也不算「恢复」。

（另一条修法是让 `--check` 根本不写正式历史 —— 但那会**改变历史数据的形状**，
存量文件里的旧行仍带 check_only；**读端过滤对存量同样有效**，更稳。）

## 双向防护

- **真阳性**：夹一条诊断型 ok → 连续段长度必须**不变**，仍报 FAIL
- **反向保护**：**真**的 `ok`（非诊断）→ **必须**切断连续段
  （否则「把诊断行全当透明」= 判据被改弱 → 真恢复会被误报成仍在枯竭）

## import 真身，不抄判据（E11 的教训）
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

WS = Path(__file__).resolve().parent.parent
TARGET = WS / "scripts" / "check_gate_skips.py"

_spec = importlib.util.spec_from_file_location("_gate_skips_e98_co", TARGET)
_mod = importlib.util.module_from_spec(_spec)
try:
    _spec.loader.exec_module(_mod)
except SystemExit:
    pass


def _ts_days_ago(days_ago, hour=5):
    """days_ago 天前、hour 点的 UTC 时间戳（YYYY-MM-DD-HHMMSSZ）。"""
    import datetime as _dt
    _now = _dt.datetime.now(_dt.timezone.utc)
    _t = _now - _dt.timedelta(days=days_ago)
    return _t.strftime("%Y-%m-%d-%H%M%SZ")


def _rows(check_only_rows=(), real_ok_rows=()):
    """造一段「连续跳过」的序列，可插入诊断型 ok / 真 ok。

    ⚠️ 2027-01-01 修（E101）：日期必须用**动态的最近几天**。
       这个用例的语义是「**当前正在**连续跳过」（断言 recovered = False），
       但原来写死 2026-12-01..05 → 时间一过，那些日期就成了「久远历史」
       → 判据按 E101 归类为「已恢复」→ `recovered` 变 True
       → 断言「recovered is False」**永久红**。
       （同 TOOLS.md 记的坑：依赖真实基准日的断言不能写死日期。）
    """
    import datetime as _dt
    _now = _dt.datetime.now(_dt.timezone.utc)
    rows = []
    for d in range(5, 0, -1):
        ts = (_now - _dt.timedelta(days=d)).strftime("%Y-%m-%d-%H%M%SZ")
        rows.append(("daily-learning-gate", ts, "skipped", "quota", False))
    for ts in check_only_rows:
        rows.append(("daily-learning-gate", ts, "ok", "gate_passed", True))
    for ts in real_ok_rows:
        rows.append(("daily-learning-gate", ts, "ok", "gate_passed", False))
    # 按时间排（诊断行夹在中间）
    rows.sort(key=lambda r: r[1])
    return rows


def main() -> int:
    fails = []
    passed = 0

    def check(name, cond, detail=""):
        nonlocal passed
        if cond:
            passed += 1
        else:
            fails.append(f"{name} → {detail}")

    # ── 1) 基准：没有诊断行时，连续段 = 5 ──────────────────────────
    p0, w0, d0 = _mod.judge(_rows())
    v0 = d0.get("daily-learning-gate", {})
    check("基准：连续段长度 = 5", v0.get("best_streak") == 5, f"got {v0.get('best_streak')}")
    check("基准：consecutive = 5", v0.get("consecutive_skipped") == 5,
          f"got {v0.get('consecutive_skipped')}")
    check("基准：recovered = False", v0.get("recovered") is False, f"got {v0.get('recovered')}")
    check("基准：报 FAIL", any("daily-learning-gate" in x for x in p0), f"probs={p0}")

    # ── 2) 真阳性：夹一条诊断型 ok → 连续段**必须不受影响** ─────────
    p1, w1, d1 = _mod.judge(_rows(check_only_rows=(_ts_days_ago(3, 5)),))
    v1 = d1.get("daily-learning-gate", {})
    check("诊断型 ok 不切断连续段（best_streak 仍 = 5）",
          v1.get("best_streak") == 5, f"got {v1.get('best_streak')}")
    check("诊断型 ok 不把 consecutive 清零",
          v1.get("consecutive_skipped") == 5, f"got {v1.get('consecutive_skipped')}")
    check("诊断型 ok 不算「已恢复」",
          v1.get("recovered") is False, f"got {v1.get('recovered')}")
    check("诊断型 ok 存在时仍报 FAIL", any("daily-learning-gate" in x for x in p1),
          f"probs={p1}")

    # ── 3) 反向保护：**真** ok（非诊断）必须**切断**连续段 ──────────
    #   否则「把诊断行全当透明」= 判据被改弱 → 真恢复会被误报成仍在枯竭
    #
    #   场景选「真 ok 在**末尾**」—— 这正是「任务真的跑起来了」的形状：
    #   → 当前连续段归零（consecutive=0）→ 判为「已恢复」
    #   （若把真 ok 也当透明 → consecutive 仍是 5 → 「仍在枯竭」→ 误报）
    p2, w2, d2 = _mod.judge(_rows(real_ok_rows=(_ts_days_ago(0, 5),)))
    v2 = d2.get("daily-learning-gate", {})
    check("反向保护：真 ok 切断『当前连续段』（consecutive = 0）",
          v2.get("consecutive_skipped") == 0, f"got {v2.get('consecutive_skipped')}")
    check("反向保护：真 ok 之后判为已恢复",
          v2.get("recovered") is True, f"got {v2.get('recovered')}")
    # 但**历史**那段仍应被找到（best_streak 仍 ≥ 5）—— 恢复不该抹掉历史
    check("反向保护：真 ok 不影响历史段的查找",
          v2.get("best_streak") == 5, f"got {v2.get('best_streak')}")

    # ── 4) 诊断型 ok 在**最末尾**时也不能说「已恢复」 ───────────────
    p3, w3, d3 = _mod.judge(_rows(check_only_rows=(_ts_days_ago(0, 5),)))
    v3 = d3.get("daily-learning-gate", {})
    check("末尾的诊断型 ok 也不切断连续段",
          v3.get("best_streak") == 5, f"got {v3.get('best_streak')}")
    check("末尾的诊断型 ok 不算「已恢复」",
          v3.get("recovered") is False, f"got {v3.get('recovered')}")

    # ── 5) collect_history 必须真的带上 check_only ──────────────────
    #   （这是根因所在：读取方丢了这个标记，judge 再怎么改也认不出来）
    import json
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "gate-history.jsonl"
        tmp.write_text("\n".join([
            json.dumps({"ts": "2026-12-01T01:00:00Z", "job": "daily-learning",
                        "result": "skipped", "reason": "quota"}),
            json.dumps({"ts": "2026-12-02T05:00:00Z", "job": "daily-learning",
                        "result": "ok", "reason": "gate_passed", "check_only": True}),
            json.dumps({"ts": "2026-12-03T01:00:00Z", "job": "daily-learning",
                        "result": "ok", "reason": "gate_passed"}),
        ]), encoding="utf-8")
        got = _mod.collect_history(tmp)
        check("collect_history 返回 3 行", len(got) == 3, f"got {len(got)}")
        if len(got) == 3:
            check("collect_history 带出 check_only=True 的那行",
                  any(r[4] is True for r in got), f"{got}")
            check("collect_history 带出 check_only=False 的那行",
                  any(r[4] is False for r in got), f"{got}")
            check("返回元组长度是 5", all(len(r) == 5 for r in got), f"{got}")

    # ── 6) 旧格式兼容：4 元素元组（没有 check_only）不能崩 ─────────
    legacy = [
        ("daily-learning-gate", "2026-12-01-010000Z", "skipped", "quota"),
        ("daily-learning-gate", "2026-12-02-010000Z", "skipped", "quota"),
    ]
    try:
        p6, w6, d6 = _mod.judge(legacy)
        v6 = d6.get("daily-learning-gate", {})
        check("旧格式 4 元素元组仍可用（不崩）",
              v6.get("best_streak") == 2, f"got {v6.get('best_streak')}")
    except Exception as e:
        check("旧格式 4 元素元组仍可用（不崩）", False, f"{type(e).__name__} {e}")

    print(f"__SELF_TEST_PASSED__={passed}")
    print(f"__SELF_TEST_FAILED__={len(fails)}")
    for f in fails:
        print(f"FAIL {f}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
