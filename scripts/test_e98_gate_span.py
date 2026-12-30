#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E98 回归单测：闸门「跳过跨度」的算与判，必须经得起真实时间戳格式。

## 这条测试在防什么（2026-12-30 实测发现）

2026-12-30 之前的现场：

- 额度闸门从 **11-29 起连续 30 天**在 09:00 被跳过（真实额度枯竭）
- 但巡检【G2】报的是：
  `连续 40 次被跳过，但跨度仅 0.0 小时 / 0 个自然日 → 这是一次事故的重试（不占额度告警名额）`
- → **真·持续枯竭被降级成 WARN** → 「该充值」这句话**从来没被说出口**

根因（不是数据问题，是判据装死）：

    E85 把 gate-history 的时间戳统一成了 UTC 带 Z：`2026-11-29T01:00:37Z`
    → `_norm_ts` 归一后变成 `2026-11-29-010037Z` → **长度 18**
    → 而 `_ts_to_epoch` 硬性要求 `len(t) != 17 → return None`
    → **每一个时间戳都返回 None** → 跨度恒为 0.0 小时
    → **E78 的跨度闸门从 11-24 起就完全失效**（它一直在算，只是算出来永远是 0）

修法：容忍尾部 Z（长度 17 或 18 都接受），再按固定格式解析。

## 为什么必须有这条测试

**判据装死的样子和判据报错的样子完全一样** —— 都是「报出 0 跨度」。
区别只在于：装死的那个**从不报错**，所以没有任何东西会提醒你它坏了。
→ 唯一能抓住它的办法是**给它造一份真实格式的输入，看它算得出非零跨度**。

本测试的两个方向：

- **真阳性**：真实格式（带 Z）→ 必须算出**非零**跨度
- **反向保护**：跨度算出来后，**必须**能区分「持续枯竭」与「一次事故的重试」
  （否则修好了跨度，闸门可能反而把 27 分钟的重试也报成「该充值」→ 反向误报）

## import 真身，不抄判据（E11 的教训）

抄一份 `_ts_to_epoch` 到测试里，两份判据会悄悄漂移 ——
2026-10-27 就因此踩过（`if not job: job = ...` 真身改成两行，抄版没跟上）。
本测试直接 `import` `scripts/check_gate_skips.py`。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

WS = Path(__file__).resolve().parent.parent
TARGET = WS / "scripts" / "check_gate_skips.py"

_spec = importlib.util.spec_from_file_location("_gate_skips_e98", TARGET)
_mod = importlib.util.module_from_spec(_spec)
try:
    _spec.loader.exec_module(_mod)
except SystemExit:
    pass


def main() -> int:
    fails = []
    passed = 0

    def check(name, cond, detail=""):
        nonlocal passed
        if cond:
            passed += 1
        else:
            fails.append(f"{name} → {detail}")

    # ── 1) 真实格式（带 Z）必须能算出非零跨度 ──────────────────
    #   E85 统一过基准之后，真实历史里的 ts 就是带 Z 的：
    import datetime as _dt

    ts_z = "2026-11-29-010037Z"
    e_z = _mod._ts_to_epoch(ts_z)
    check("带 Z 的时间戳能解析出 epoch", e_z is not None, f"got {e_z!r}")
    if e_z is not None:
        # ⚠️ 期望值**从时间戳本身推导**，不写死数字
        #   （写死基准 = TOOLS.md 记的「依赖真实目录的断言不能用固定基准日」同一族坑）
        expect = _dt.datetime(2026, 11, 29, 1, 0, 37,
                               tzinfo=_dt.timezone.utc).timestamp()
        check("带 Z 的 epoch 与该时刻一致（容 2 秒）",
              abs(e_z - expect) < 2, f"got {e_z} expect {expect}")

    #   不带 Z 的旧格式也必须继续能用（向后兼容）
    ts_plain = "2026-11-29-010037"
    e_plain = _mod._ts_to_epoch(ts_plain)
    check("不带 Z 的时间戳仍能解析", e_plain is not None, f"got {e_plain!r}")
    if e_z is not None and e_plain is not None:
        # ⚠️ 带 Z 与不带 Z **故意不等**：它们是**两个不同数据源的时区基准**
        #   （历史=UTC 带 Z，日志文件名=本地 CST）→ 差值 = 本机 UTC 偏移
        #   → **这正是必须分开解析的原因**（合并解析会把同一次决策的差值放大 8 小时，
        #     跨源 5 分钟去重永远不触发）
        offset = abs(e_z - e_plain)
        check("带 Z 与不带 Z 的差 = 本机 UTC 偏移（8 小时 = 28800 秒）",
              offset == 28800, f"got {offset}（若为 0 说明两者被当成同一基准）")

    # ── 1b) 跨源去重必须真的能触发（这是 E98 连带发现 2 的核心）────────
    #   同一次决策：日志文件名（本地 CST 09:00:32）vs 历史（UTC Z 01:01:06）
    #   真实差 ~34 秒 → 必须落进 300 秒去重窗口
    e_log = _mod._ts_to_epoch(_mod._norm_ts("2026-12-30-090032"))
    e_hist = _mod._ts_to_epoch(_mod._norm_ts("2026-12-30T01:01:06Z"))
    check("跨源：日志与历史的 epoch 都能算出",
          e_log is not None and e_hist is not None, f"{e_log} {e_hist}")
    if e_log is not None and e_hist is not None:
        gap = abs(e_hist - e_log)
        check("跨源同一次决策的差 ≈34 秒（不是 8 小时）",
              0 < gap < 120, f"got {gap}")
        check("跨源差落进 300 秒去重窗口 → 合并会触发",
              gap <= 300, f"got {gap}")

    # ── 2) 真阳性：跨 30 天的真实序列必须算出非零跨度 ──────────
    #   直接用真身 collect_history + judge 走一遍，
    #   但喂给它的文件是临时造的（不碰真实历史）。
    import json
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        hist = tmp / "gate-history.jsonl"
        rows = []
        # 30 天连续跳过（09:00 UTC 附近），带真实 Z 格式
        for d in range(1, 31):
            rows.append({
                "ts": f"2026-11-{29 - d:02d}T01:00:37Z" if d < 29 else "2026-11-29T01:00:37Z",
                "ts_end": f"2026-11-{29 - d:02d}T01:00:37Z" if d < 29 else "2026-11-29T01:00:37Z",
                "job": "daily-learning",
                "result": "skipped",
                "reason": "quota",
            })
        # 修正日期：用 datetime 生成，避免手写跨月出错
        import datetime
        rows = []
        start = datetime.datetime(2026, 11, 29, 1, 0, 37, tzinfo=datetime.timezone.utc)
        for d in range(30):
            ts = (start - datetime.timedelta(days=29 - d)).strftime("%Y-%m-%dT%H:%M:%SZ")
            rows.append({
                "ts": ts, "ts_end": ts,
                "job": "daily-learning", "result": "skipped", "reason": "quota",
            })
        hist.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows),
                        encoding="utf-8")

        logs = _mod.collect_history(hist)
        probs, warns, detail = _mod.judge(logs)
        d = detail.get("daily-learning-gate", {})

        check("30 天连续跳过被识别为 best_streak=30",
              d.get("best_streak") == 30, f"got {d.get('best_streak')}")
        check("跨度小时数 > 0（修复前恒为 0.0）",
              (d.get("streak_span_hours") or 0) > 0, f"got {d.get('streak_span_hours')}")
        check("跨度天数 >= 29",
              (d.get("streak_span_days") or 0) >= 29, f"got {d.get('streak_span_days')}")
        check("span_ok 为真（跨度闸门不再被架空）",
              d.get("span_ok") is True, f"got {d.get('span_ok')}")
        check("sustained 为真（真·持续枯竭不再被降级成 WARN）",
              d.get("sustained") is True, f"got {d.get('sustained')}")
        check("retry_only 为假（没有误判成一次事故的重试）",
              d.get("retry_only") is False, f"got {d.get('retry_only')}")
        check("产出了 problem（该充值这句话说出口了）",
              any("daily-learning-gate" in p for p in probs), f"probs={probs}")

    # ── 3) 反向保护：一次事故的重试（跨度很小）必须仍判为 retry_only ──
    #   否则「修好跨度」可能反过来把 27 分钟的 529 重试报成「该充值」→ 反向误报
    with tempfile.TemporaryDirectory() as td2:
        tmp2 = Path(td2)
        hist2 = tmp2 / "gate-history.jsonl"
        base = datetime.datetime(2026, 12, 28, 1, 0, 37, tzinfo=datetime.timezone.utc)
        rows2 = []
        for i in range(5):          # 同一天内 5 次重试，跨度 ~20 分钟
            ts = (base + datetime.timedelta(minutes=4 * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            rows2.append({
                "ts": ts, "ts_end": ts,
                "job": "daily-learning", "result": "skipped", "reason": "upstream_busy",
            })
        hist2.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows2),
                         encoding="utf-8")
        logs2 = _mod.collect_history(hist2)
        probs2, warns2, detail2 = _mod.judge(logs2)
        d2 = detail2.get("daily-learning-gate", {})

        check("同日 5 次重试仍算出一段 streak",
              (d2.get("best_streak") or 0) >= 5, f"got {d2.get('best_streak')}")
        check("同日重试的跨度 < 1 小时（跨度算对了）",
              (d2.get("streak_span_hours") or 0) < 1.0, f"got {d2.get('streak_span_hours')}")
        check("反向保护：同日重试仍判 retry_only（不报该充值）",
              d2.get("retry_only") is True, f"got {d2.get('retry_only')}")
        check("反向保护：同日重试不 sustained",
              d2.get("sustained") is False, f"got {d2.get('sustained')}")

    # ── 4) 坏输入不能崩（空/None/乱码）────────────────────────
    for bad in ("", None, "xx", "2026-13-99-999999Z", "2026-11-29-010037ZZ"):
        try:
            _mod._ts_to_epoch(bad)
            passed += 1
        except Exception as e:
            fails.append(f"坏输入 {bad!r} 崩溃 → {type(e).__name__} {e}")

    # ── 5) 跨源合并后必须按 epoch 排序（E98 连带发现 3）────────────
    #   两个源的 ts 归一后**字面格式不同**：
    #     · 日志文件名 → `2026-12-27-070032`（本地 CST，无 Z）
    #     · 历史文件   → `2026-12-26-230040Z`（UTC，带 Z）
    #   → 字符串排序把两者当两套日历交错排（'0' < '2'）
    #   → 连续段首末顺序颠倒 → `e1 >= e0` 不成立 → 跨度恒 0.0 小时
    #   → 又一次「跨度闸门被架空」
    with tempfile.TemporaryDirectory() as td3:
        tmp3 = Path(td3)
        # ⚠️ 造数据的要点：**字符串顺序必须与 epoch 顺序不一致**，
        #   否则字符串排序和 epoch 排序结果一样 → 测试**测不出差别** → 等于没测。
        #   真实世界的样本就是这个形状：
        #     日志文件名（本地 CST）`2026-12-27-070032`
        #     历史     （UTC 带 Z）`2026-12-26-230040Z`
        #   → 字符串上 '2026-12-27' > '2026-12-26'，但 epoch 上后者才是**更早**的
        #   → 混在同一批里，字符串排序会把先后顺序排反。
        hist3 = tmp3 / "mixed.jsonl"
        rows3 = []
        # ⚠️ 判别样本：**一个源内部混着两种格式**（E85 改造前后的真实过渡形状）：
        #   本地无 Z：`2026-11-20-230000` → epoch 1795186800（= 11-20T15:00Z）
        #   UTC 带 Z：`2026-11-21-010000Z` → epoch 1795222800（= 11-21T01:00Z）
        #   字符串比较：`'2026-11-20-230000' < '2026-11-21-010000Z'` → **本地那条在前**
        #   epoch 比较：1795186800 < 1795222800            → **UTC 那条在前**
        #   → **两种排序顺序相反** → 才能测出排序规则的差别。
        #
        #   （真实世界里这正是 E85 改造的过渡期：
        #    历史文件里 11-24 之前是本地无 Z、之后是 UTC 带 Z → 同一个文件里混着两种。）
        stamps = [
            "2026-11-18-230000",     # 本地无 Z
            "2026-11-19-010000Z",    # UTC 带 Z
            "2026-11-20-230000",     # 本地无 Z  ← 与下一条构成「排反对」
            "2026-11-21-010000Z",    # UTC 带 Z
            "2026-11-22-230000",
            "2026-11-23-010000Z",
        ]
        for ts in stamps:
            rows3.append({"ts": ts, "ts_end": ts, "job": "daily-learning",
                           "result": "skipped", "reason": "quota"})
        hist3.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows3),
                         encoding="utf-8")

        logs3 = _mod.collect_history(hist3)
        # ⚠️ 必须走**真身**的合并+排序路径，不能在测试里复刻一份。
        #   （E11 的教训：抄一份判据 = 两份判据悄悄漂移。
        #    上一版测试在这里复刻了排序 → **把真身改回字符串排序，测试依然全绿**
        #    → 那个测试等于没测。）
        #
        # ⚠️ 判别样本（**真实世界的形状**，实测确认两种排序在这里相反）：
        #   UTC 带 Z：`2026-11-20-230040Z` → epoch 1795215640（= 11-21 07:00:40 本地）
        #   本地无 Z：`2026-11-21-070032`  → epoch 1795215632（= 11-20 23:00:32 本地）
        #   （这正是同一次决策的跨源两条记录：本地 07:00:32 与 UTC 23:00:40Z）
        #
        #   字符串排序：`'2026-11-20-230040Z' < '2026-11-21-070032'` → **UTC 在前**
        #   epoch 排序：1795215632 < 1795215640             → **本地在前**
        #   → **两种排序顺序相反** → 只有这个形状才能测出排序规则的差别。
        raw_mixed = [
            ("daily-learning-gate", "2026-11-20-230040Z", "skipped", "quota"),
            ("daily-learning-gate", "2026-11-21-070032", "skipped", "quota"),
            ("daily-learning-gate", "2026-11-27-230042Z", "skipped", "quota"),
            ("daily-learning-gate", "2026-11-28-070042", "skipped", "quota"),
        ]
        # 先证明这个样本**能区分**两种排序规则（否则后面测什么都不算数）
        by_str = sorted([r[1] for r in raw_mixed], key=lambda s: s)
        by_epoch = sorted([r[1] for r in raw_mixed], key=lambda s: _mod._ts_to_epoch(s) or 0)
        check("样本能区分字符串排序与 epoch 排序（两者顺序不同）",
              by_str != by_epoch, f"str={by_str}\n            epoch={by_epoch}")

        merged3 = _mod.merge_sources(raw_mixed, [])
        eps = [_mod._ts_to_epoch(r[1]) for r in merged3]
        check("混合两种格式的记录按 epoch 升序（不为 None）",
              all(e is not None for e in eps), f"{eps}")
        if all(e is not None for e in eps):
            check("合并后 epoch 序列严格非递减（字符串排序会排反）",
                  all(eps[i] <= eps[i + 1] for i in range(len(eps) - 1)), f"{eps}")
            # 跨度：11-20 23:00 本地 → 11-28 07:00 本地 ≈ 7 天 8 小时
            if len(eps) >= 2:
                span_days = (eps[-1] - eps[0]) / 86400.0
                check("混合格式下跨度算出来 ≈7.3 天（字符串排序会排反 → 算成 0）",
                      7.0 < span_days < 7.6, f"got {span_days}")

    # ── 6) **真实混合数据**上，合并结果的 epoch 序列必须非递减 ──────
    #   这一条才是真正测住「排序规则」的那一条：
    #   前面用小样本构造时，两层去重会把「交织」消掉 → 排序规则改了也测不出来；
    #   而**真实数据**里两种格式大量共存（实测 UTC 50 条 + 本地 14 条）
    #   → epoch 排序与字符串排序**给出不同的顺序**（实测 11 处差异）
    #   → 断言「合并结果的 epoch 序列非递减」就能真正锁住排序规则。
    try:
        real_logs = _mod.collect_logs()
        real_hist = _mod.collect_history()
    except Exception as e:
        fails.append(f"读真实数据失败 → {type(e).__name__} {e}")
        real_logs = real_hist = []

    if real_logs or real_hist:
        merged_real = _mod.merge_sources(real_logs, real_hist)
        eps_real = [_mod._ts_to_epoch(r[1]) for r in merged_real]
        check("真实混合数据：所有时间戳都能解析出 epoch",
              all(e is not None for e in eps_real), f"{eps_real}")
        if all(e is not None for e in eps_real):
            check("真实混合数据：合并结果的 epoch 序列非递减（字符串排序会排反）",
                  all(eps_real[i] <= eps_real[i + 1]
                      for i in range(len(eps_real) - 1)),
                  f"{eps_real}")
            # 并且：字符串排序与 epoch 排序在真实数据上**确实给出不同顺序**
            #   （若相同 → 这个断言测不出差别 → 需要换样本）
            by_str_real = sorted([r[1] for r in merged_real], key=lambda s: s)
            by_epoch_real = sorted([r[1] for r in merged_real],
                                   key=lambda s: _mod._ts_to_epoch(s) or 0)
            check("真实数据能区分两种排序规则（否则该断言形同虚设）",
                  by_str_real != by_epoch_real,
                  f"两者顺序相同 → 排序规则的差异测不出来")

    print(f"__SELF_TEST_PASSED__={passed}")
    print(f"__SELF_TEST_FAILED__={len(fails)}")
    for f in fails:
        print(f"FAIL {f}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
