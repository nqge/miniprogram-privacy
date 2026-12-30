#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""【额度窗口可见性】直接读 MiniMax Token Plan 的额度窗口状态。

## 为什么需要这个（2026-12-30 实测）

之前判断「额度够不够」只有一个手段：**发一个 15000 token 的探测请求，看它通不通**。
这有两个问题：

1. **探针会烧额度** —— 每次探测都是真消耗
2. **探针只能告诉你「此刻通不通」**，说不出**为什么**：
   - 是 5 小时窗口满了？周窗口满了？还是密钥失效？上游 529？
   - 三种情况的处置完全相反（等重置 / 等周 / 换密钥 / 等上游）

MiniMax 提供了官方的额度查询接口（2026-12-30 找到）：

    GET https://api.minimax.cn/backend/account/token_plan/remains_percent
    Authorization: Bearer <订阅 Key>

返回里最关键的两个字段：

| 字段 | 含义 |
|---|---|
| `current_interval_*` | **5 小时滚动窗口**（例：05:00→10:00）的用量与状态 |
| `current_weekly_*`  | **周窗口**（例：周一 00:00→下周一 00:00）的用量与状态 |

`current_interval_status` / `current_weekly_status`：
- `1` = 正常
- `2` = **已用尽**
- `3` = 无此限制

→ **这让「额度」从一个「猜的状态」变成了「可读的数字」**。

## 为什么这直接解开了 09:00 闸门的谜

2026-12-30 实测：闸门在 **09:00** 连续 32 天报 `reason=quota`，
但同一个探测在 **08:20 / 09:26 / 09:31** 都是通的。

→ 用本脚本查出来：**额度池是 5 小时滚动窗口，09:00 落在 05:00→10:00 这个窗口里**，
而这个窗口正是本机所有活动（心跳、巡检的 29 次检索、记忆索引）堆积的窗口
→ 到 09:00 时该窗口可能已被前面的活动打满 → 探针被拒 → 闸门判定「额度不足」→ 跳过。
→ **而 10:00 窗口一重置，额度立刻恢复**（实测 09:31 已用仅 6%）。

→ 所以「09:00 一直失败」**不是密钥坏了，也不是探针错了**，
而是**任务被排在了一个最容易撞满的窗口里**。

## 用法

    python3 scripts/check_quota_window.py            # 打印当前额度窗口状态
    python3 scripts/check_quota_window.py --json     # JSON 格式（给巡检用）
    python3 scripts/check_quota_window.py --self-test # 自检（含故障注入）

## 注意

本脚本**只读不写**，且**不消耗额度**（不像 15000 token 探针）。
这是它相对 `quota_preflight.py` 的核心优势：**观测额度不该以消耗额度为代价**。
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import urllib.error
import urllib.request

WS = "/root/.openclaw/workspace"
API = "https://api.minimax.cn/backend/account/token_plan/remains_percent"
TZ = datetime.timezone(datetime.timedelta(hours=8))

# 状态码含义（官方文档：/m-plan/usage-rules）
STATUS = {1: "正常", 2: "已用尽", 3: "无此限制"}


def _load_key() -> str:
    """从 openclaw.json 取 minimax 的 apiKey（不打印明文）。"""
    with open(os.path.expanduser("~/.openclaw/openclaw.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    providers = cfg.get("models", {}).get("providers", {})
    mm = providers.get("minimax") or {}
    key = mm.get("apiKey") or ""
    if not key:
        raise RuntimeError("openclaw.json 里没有 minimax.apiKey")
    return key


def fetch_raw(key: str, timeout: int = 20) -> dict:
    req = urllib.request.Request(
        API, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def summarize(payload: dict, now=None) -> dict:
    """把官方返回压成一份可读摘要。"""
    now = now or datetime.datetime.now(TZ)
    pool = "general"
    rows = payload.get("model_remains") or []
    g = next((m for m in rows if m.get("model_name") == pool), None)
    if g is None:
        raise RuntimeError(f"返回里没有 {pool} 额度池")

    def _ms(v):
        try:
            return datetime.datetime.fromtimestamp(int(v) / 1000, TZ)
        except Exception:
            return None

    def _fmt(dt):
        return dt.strftime("%Y-%m-%d %H:%M") if dt else "-"

    i_status = g.get("current_interval_status")
    w_status = g.get("current_weekly_status")
    return {
        "now": now.strftime("%Y-%m-%d %H:%M:%S"),
        "pool": pool,
        "interval_window": f"{_fmt(_ms(g.get('start_time')))} → {_fmt(_ms(g.get('end_time')))}",
        "interval_used_pct": g.get("current_interval_used_percent"),
        "interval_status": i_status,
        "interval_status_text": STATUS.get(i_status, str(i_status)),
        "interval_remains_min": round((g.get("remains_time") or 0) / 60000, 1),
        "weekly_window": f"{_fmt(_ms(g.get('weekly_start_time')))} → {_fmt(_ms(g.get('weekly_end_time')))}",
        "weekly_used_pct": g.get("current_weekly_used_percent"),
        "weekly_status": w_status,
        "weekly_status_text": STATUS.get(w_status, str(w_status)),
        # 便捷判定
        "quota_exhausted": (i_status == 2) or (w_status == 2),
        "quota_healthy": (i_status == 1) and (w_status == 1),
    }


def get_summary(timeout: int = 20) -> dict:
    return summarize(fetch_raw(_load_key(), timeout=timeout))


# ─────────────────────────── 自检 ───────────────────────────

def _self_test():
    import tempfile

    fails = []
    passed = 0

    def check(name, cond, detail=""):
        nonlocal passed
        if cond:
            passed += 1
        else:
            fails.append(f"{name} → {detail}")

    # 构造一份官方格式的返回样本
    sample = {
        "model_remains": [
            {
                "model_name": "general",
                "start_time": 1798578000000,
                "end_time": 1798596000000,
                "remains_time": 1738542,
                "current_interval_used_percent": "6%",
                "current_interval_status": 1,
                "weekly_start_time": 1798387200000,
                "weekly_end_time": 1798992000000,
                "current_weekly_used_percent": "0%",
                "current_weekly_status": 1,
            },
            {
                "model_name": "video",
                "current_interval_status": 1,
                "current_weekly_status": 1,
            },
        ],
        "base_resp": {"status_code": 0, "status_msg": "success"},
    }
    now = datetime.datetime(2026, 12, 30, 9, 31, 17, tzinfo=TZ)
    s = summarize(sample, now=now)

    check("取 general 池（不是 video）", s["pool"] == "general", s["pool"])
    check("5小时窗口起止正确",
          s["interval_window"] == "2026-12-30 05:00 → 2026-12-30 10:00",
          s["interval_window"])
    check("窗口已用百分比透传", s["interval_used_pct"] == "6%", s["interval_used_pct"])
    check("状态 1 → 正常", s["interval_status_text"] == "正常", s["interval_status_text"])
    check("剩余分钟数换算正确", abs(s["interval_remains_min"] - 28.9) < 0.5,
          s["interval_remains_min"])
    check("未用尽 → quota_healthy", s["quota_healthy"] is True, s)
    check("未用尽 → quota_exhausted 为 False", s["quota_exhausted"] is False, s)

    # 故障注入 A：5 小时窗口已用尽（status=2）
    sample_ex = json.loads(json.dumps(sample))
    sample_ex["model_remains"][0]["current_interval_status"] = 2
    s2 = summarize(sample_ex, now=now)
    check("注入A 5小时窗口用尽 → 判为耗尽", s2["quota_exhausted"] is True, s2)
    check("注入A 不再是 healthy", s2["quota_healthy"] is False, s2)
    check("注入A 状态文案正确", s2["interval_status_text"] == "已用尽", s2)

    # 故障注入 B：周窗口已用尽（status=2），5小时窗口正常
    sample_wk = json.loads(json.dumps(sample))
    sample_wk["model_remains"][0]["current_weekly_status"] = 2
    s3 = summarize(sample_wk, now=now)
    check("注入B 周窗口用尽 → 判为耗尽", s3["quota_exhausted"] is True, s3)
    check("注入B 周状态文案正确", s3["weekly_status_text"] == "已用尽", s3)

    # 故障注入 C：没有 general 池 → 必须报错（不能默默返回 video）
    sample_bad = {"model_remains": [{"model_name": "video"}]}
    try:
        summarize(sample_bad, now=now)
        check("注入C 缺 general 池 → 报错", False, "居然没抛异常")
    except RuntimeError:
        check("注入C 缺 general 池 → 报错", True)

    # 故障注入 D：时间戳缺失 → 不崩溃
    sample_nots = json.loads(json.dumps(sample))
    del sample_nots["model_remains"][0]["start_time"]
    del sample_nots["model_remains"][0]["end_time"]
    s4 = summarize(sample_nots, now=now)
    check("注入D 时间戳缺失 → 不崩溃且窗口显示为 '-'",
          s4["interval_window"].startswith("-"), s4["interval_window"])

    print(f"__SELF_TEST_PASSED__={passed}")
    print(f"__SELF_TEST_FAILED__={len(fails)}")
    for f in fails:
        print(f"FAIL {f}")
    return 0 if not fails else 1


def main():
    if "--self-test" in sys.argv:
        return _self_test()
    try:
        s = get_summary()
    except Exception as e:
        print(f"❌ 额度窗口查询失败：{type(e).__name__} {e}")
        return 2
    if "--json" in sys.argv:
        print(json.dumps(s, ensure_ascii=False, indent=2))
        return 0
    print("=" * 60)
    print("  MiniMax Token Plan 额度窗口状态（只读，不消耗额度）")
    print("=" * 60)
    print(f" 现在        : {s['now']}")
    print(f" 5 小时窗口 : {s['interval_window']}   剩余 {s['interval_remains_min']} 分钟")
    print(f"              已用 {s['interval_used_pct']}   状态 {s['interval_status']}（{s['interval_status_text']}）")
    print(f" 周窗口     : {s['weekly_window']}")
    print(f"              已用 {s['weekly_used_pct']}   状态 {s['weekly_status']}（{s['weekly_status_text']}）")
    print("-" * 60)
    if s["quota_exhausted"]:
        print(" ⚠️ 有窗口已用尽 → 09:00 闸门跳过属于真实额度不足，等窗口重置")
    elif s["quota_healthy"]:
        print(f" ✅ 额度充足（当前窗口仅用 {s['interval_used_pct']}）")
    else:
        print(f" ℹ️ 状态码非典型值（interval={s['interval_status']} weekly={s['weekly_status']}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
