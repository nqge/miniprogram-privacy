#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""【G】组判据真身 —— 额度闸门的「跳过」信号有没有人接住。

2026-11-16 (E74) 新增。

## 为什么需要这一组

2026-11-16 上了**额度闸门架构**：systemd timer → `daily_learning_gate.py`（纯脚本，
不烧模型额度）→ 预检通过才 `openclaw cron run` 触发 agentTurn。
闸门把「额度耗尽」从「跑 300s 空转、零产出」变成「秒级跳过、不启动 agent」。

**但闸门太安静了**：它把 `GATE_RESULT=skipped reason=quota` 写进
`memory/healthcheck-logs/<name>-gate-*.txt`，**而巡检从来不读那些文件**。

→ 于是：如果额度**长期**枯竭，闸门会一天一天地跳过，
**巡检一条都不会提** —— 这正是 E71 那个坑的翻版：
「信号算出来了、写进日志了，但没接到『该修』的那根线上」。
E71 是「连续失败被判成 WARN」，本条是「**连续跳过连日志都没人读**」。

→ 判据：读闸门日志，统计**最近连续跳过次数**，
连续 ≥3 次 → FAIL（额度枯竭，需要牛哥哥充值）；
只有 1-2 次 → 正常波动（WARN 或不报）。

## 判据细节

- 日志文件名：`memory/healthcheck-logs/{daily-learning,daily-reflection}-gate-YYYY-MM-DD-HHMMSS.txt`
- 每份日志里有一行 `GATE_RESULT=<ok|skipped|blocked|triggered|error> ...`
- **按时间升序**读（文件名里的时间戳），只取**最新 N 份**（默认 14）
- 「连续跳过」= 从最新一份往回数，连续是 `skipped` 的份数
  （中间断一个 `ok`/`triggered` 就停 —— 跟 E71 的「连续失败」同口径）
- **没有日志** → 不报（闸门还没跑过，不是故障）

## 用法

    python3 scripts/check_gate_skips.py            # 判据
    python3 scripts/check_gate_skips.py --self-test # 自检
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

LOG_DIR = Path("/root/.openclaw/workspace/memory/healthcheck-logs")
# 连续跳过多少次算「需要有人管」
# ⚠️ 单位要说清楚：**3 条记录**，不是 3 天。
#    阈值语义其实是「连续枯竭 3 天」—— 但只看条数会把
#    「同一起事故被重试 3 遍」误判成「枯竭 3 天」（E78）。
#    → 真正的判定还要过 SPAN_MIN_DAYS / SPAN_MIN_HOURS 两道跨度下限。
FAIL_CONSECUTIVE = 3
# ---- E78：跨度下限（把「次数」还原成「时长」）----
# 连续跳过那一段必须**跨 ≥2 个自然日**，或首末条间隔 **>6 小时**，
# 才算「持续枯竭」（可以占用额度告警名额）。
# 同一天内的多次跳过 = 上游过载重试 → 只报 WARN，不占额度名额。
SPAN_MIN_DAYS = 2
SPAN_MIN_HOURS = 6
# 最多读最近多少份日志
MAX_LOGS = 14
# 认哪些闸门（文件名前缀）
GATE_NAMES = ("daily-learning-gate", "daily-reflection-gate")

# ⚠️ 不能用 `^GATE_RESULT=` —— 真实日志行是
#    `[daily-learning-gate] GATE_RESULT=skipped reason=quota`
#    行首是前缀，不是 GATE_RESULT。
#    2026-11-16 写第一版时用了 `^` + re.M → 故障注入时判据**装死**
#    （注入 3 份 skipped 日志，判据仍报「尚未运行过」）→ 当场抓到。
_RE_RESULT = re.compile(r"GATE_RESULT=(\S+)")
# ⚠️ 2026-11-16 加：reason 也要抓出来。
#   跳过有**三种原因**（quota / upstream_busy / rate_limited），
#   处置完全不同：quota 要充值，upstream_busy 等 1-5 分钟就好。
#   只看 result → 529 过载连续 3 次也会被报成「额度长期枯竭，需要充值」
#   = 把「上游抖」误报成「牛哥哥该掏钱」（E66 假警报）。
_RE_REASON = re.compile(r"reason=(\S+)")


def _norm_ts(ts: str) -> str:
    """把两种时间戳格式归一成**可比较**的同一形式。

    ⚠️ 2026-11-16 实测 bug：两个数据源的 ts 格式**不同**：
        日志文件名：  2026-11-16-174715      （'-' 分隔时分秒）
        历史 jsonl：  2026-11-16T18:09:12    （'T' 分隔）
    直接按字符串排序会**交错错位** ——
    因为 ASCII 里 '-' (0x2D) < 'T' (0x54)，
    所以 `2026-11-16-174715` 排在 `2026-11-16T09:00:00` **前面**，
    而实际上 17:47 比 09:00 **晚**。
    → 结果：「连续跳过」的计数建立在**错误的顺序**上，
      一次真实的跳过可能被后面的成功记录「挤掉」→ **漏报**。

    修法：统一转成 `YYYY-MM-DD-HHMMSS`（定长、可字典序比较）。
    """
    t = (ts or "").strip()
    if not t:
        return ""
    t = t.replace("T", " ")
    # 2026-11-16 18:09:12 → 2026-11-16-180912
    t = t.replace(":", "").replace(" ", "-")
    # 已经是 2026-11-16-174715 的形态则原样
    return t


# 结构化 reason 标签（与闸门侧 daily_learning_gate._classify_reason 同规则）
_STRUCTURED_REASONS = ("quota", "upstream_busy", "rate_limited", "unknown")


def _classify_reason_text(reason: str) -> str:
    """把原始预检结论文本归一成结构化 reason 标签。

    ⚠️ 规则**必须和闸门侧一致**（daily_learning_gate._classify_reason），
    否则「旧记录说 upstream_busy、判据说 quota」→ 措辞自相矛盾。
    → 这里不 import 闸门模块（判据要能独立跑），而是**复制同一套规则**，
      并用单测断言两者一致（见 test_gate_skip_reasons.py）。
    """
    r = (reason or "").strip()
    if not r:
        # 与闸门侧一致：空 reason → "unknown"（**不是** quota）
        # ⚠️ 空 reason 绝不能当成 quota —— 那是凭空指控「该充值」（E74/E66）
        return "unknown"
    if r in _STRUCTURED_REASONS:
        return r
    low = r.lower()
    if "529" in low or "过载" in low or "繁忙" in low or "overload" in low:
        return "upstream_busy"
    if "普通限流" in low or "rate limit" in low or "限流" in low:
        return "rate_limited"
    if "额度" in low or "quota" in low or "token plan" in low:
        return "quota"
    return "unknown"


def _ts_to_epoch(ts: str):
    """把 ts 转成 epoch 秒；解析不了返回 None。

    用于跨源去重时比较「两条记录是不是同一次决策」，以及算跨度。

    ⚠️ 2026-12-30 修正（E98 连带发现）：**尾部带 Z 的时间戳必须容忍**。
      真实历史里的 ts 是 UTC 带 Z（`2026-11-29T01:00:37Z`，E85 统一过基准），
      经 `_norm_ts` 归一后变成 `2026-11-29-010037Z` → **长度 18**。
      而旧代码硬性要求 `len(t) != 17 → return None`
      → **每一个时间戳都返回 None** → 跨度恒为 0.0 小时 / 0 个自然日
      → **E78 的跨度闸门从 11-24（E85 改 UTC 基准）起就完全失效**：
        30 天的中断被报成「跨度仅 0.0 小时 → 一次事故的重试」
      → 真·持续枯竭被降级成 WARN，**永远不占额度告警名额**。
      → 修法：容忍尾部 Z（长度 17 或 18 都接受），再按固定格式解析。

    ⚠️ 2026-12-31 修正（第三次踩同一个坑）：**别在这里自己写解析**。
      这个函数上一版用「长度白名单（17/18）」当格式判据 →
      遇到 `2026-11-16T09:00:00`（ISO 带 T，19 字符）就 **返回 None** →
      跨度又变成 0.0 小时 / 0 个自然日 → **真枯竭又被降级成 WARN**。
      ⚠️ **危险的形状**：解析失败**不报错**，只是「跨度算不出来」
        → 上层把「算不出来」当成「跨度很短」→ **静默降级告警**。
      → 修法：**复用 `quota_ts.parse_ts`**（E85 的统一解析器，支持全部 ISO 形态），
        只额外处理它不认的 `YYYY-MM-DD-HHMMSS`（闸门日志文件名的格式）。
        → **判据不抄一份**（TOOLS.md 铁律：抄版判据会悄悄漂移）。
    """
    t = (ts or "").strip()
    if not t:
        return None

    # 优先走**统一解析器**（支持 ISO 带 T / 带 Z / 带偏移 / 带空格 / 裸 ISO）
    dt = None
    try:
        from quota_ts import parse_ts
        dt = parse_ts(t, naive_is_local=True)
    except Exception:
        dt = None

    if dt is None:
        # 兜底：`YYYY-MM-DD-HHMMSS`（闸门日志文件名格式，本地时间）
        #   ⚠️ 带 Z 的是 UTC，不带的是本地 —— 两个数据源基准不同（E98 连带发现 2）
        try:
            import datetime
            is_utc = t.endswith("Z")
            core = t[:-1] if is_utc else t
            if len(core) != 17:
                return None
            dt = datetime.datetime.strptime(core, "%Y-%m-%d-%H%M%S")
            if is_utc:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            else:
                dt = dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        except Exception:
            return None
    return dt.timestamp()


def parse_result(text: str) -> str | None:
    """从一份闸门日志里取 GATE_RESULT 的值；取不到返回 None。"""
    m = _RE_RESULT.search(text or "")
    return m.group(1) if m else None


def parse_reason(text: str) -> str | None:
    """从一份闸门日志里取 reason=xxx 的值；取不到返回 None。

    ⚠️ 老日志（本次修复之前写的）**没有**结构化 reason → 返回 None。
    → 判据必须能处理 None（当成「原因未知」），不能崩，也不能当成 quota。
    """
    m = _RE_REASON.search(text or "")
    return m.group(1) if m else None


def collect_logs(log_dir: Path = LOG_DIR, names=GATE_NAMES, limit: int = MAX_LOGS):
    """返回 [(闸门名, 时间戳字符串, GATE_RESULT), ...]，按时间升序。

    ⚠️ 第一位是**闸门名**（如 `daily-learning-gate`），不是文件名 ——
    分组要按「哪个闸门」而不是「哪份日志」，
    否则每份日志自成一组，「连续跳过」永远算成 1 次
    （2026-11-16 写第一版时踩了这个坑，自检当场抓住）。

    时间戳取文件名里的 `YYYY-MM-DD-HHMMSS`（TOOLS.md 已记：
    日志轮转按大小不按天，mtime 判龄不可靠 → 只信文件名里的槽位日期）。
    """
    out = []
    if not log_dir.exists():
        return out
    for p in log_dir.iterdir():
        if not p.is_file():
            continue
        fname = p.name
        gate = None
        for n in names:
            if fname.startswith(n + "-"):
                gate = n
                break
        if gate is None:
            continue
        m = re.search(r"-(\d{4}-\d{2}-\d{2}-\d{6})\.txt$", fname)
        if not m:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        res = parse_result(text)
        if res is None:
            continue
        out.append((gate, _norm_ts(m.group(1)), res, parse_reason(text), False))
    out.sort(key=lambda x: x[1])  # 按时间升序（已归一化，可字典序比较）
    return out[-limit:]


def collect_history(path: Path = None, limit: int = 200):
    """读持久化的闸门历史 `memory/gate-history.jsonl`。

    为什么要有这个：闸门日志在 `memory/healthcheck-logs/` 下，
    那个目录**在 .gitignore 里**（日志不是源码）且只保留 30 天
    → 机器重建或清理会把闸门历史抹掉，而【G2】要「连续 3 次跳过」才报警
    → 3 次 = 3 天，期间丢一次就再也攒不出来。

    → 闸门另存一份精简的结构化记录（日期 + result + reason），可进 git。

    返回 [(闸门名, ts字符串, result, reason, check_only), ...]，按时间升序。

    ⚠️ 2026-12-30 修正（E98）：**带上 `check_only` 标记**。
      闸门的 `--check` 模式（只跑额度预检、不触发任务）**照样往正式历史写一行**
      `result=ok reason=gate_passed`，并带 `check_only: true`。
      → 这行与「真通过」**同形**，而旧版读取方只取 (名称,时间,结果,原因)
        → **`check_only` 被丢掉** → 手动探测行成了替罪羊：
        **一条诊断记录把整段连续中断切断**，30 天的枯竭被洗成 2 天 + 「现已恢复」。
      → 实测：历史里所有 `ok` **全是 `check_only=True`**，从来没一次是真通过。
      → 现在把标记带出来，让 `judge()` 能把「诊断型 ok」排除在「恢复」判定之外。
      （另一条修法是让 `--check` 根本不写正式历史 —— 但那会**改变历史数据的形状**，
        存量文件里的旧行仍带 check_only；**读端过滤对存量同样有效**，更稳。）
    """
    if path is None:
        path = Path("/root/.openclaw/workspace/memory/gate-history.jsonl")
    out = []
    if not path.exists():
        return out
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            job = r.get("job")
            res = r.get("result")
            ts = r.get("ts") or ""
            if not job or not res or not ts:
                continue
            # 闸门名统一成 daily-learning-gate / daily-reflection-gate
            gate = job if job.endswith("-gate") else f"{job}-gate"
            out.append((gate, _norm_ts(ts), res, r.get("reason") or "",
                        bool(r.get("check_only"))))
    except Exception:
        return out
    out.sort(key=lambda x: x[1])
    return out[-limit:]


def judge(logs):
    """判定闸门跳过情况。

    logs: [(name, ts, result), ...]（时间升序）
    返回 (problems, warns, detail)
    """
    problems = []
    warns = []
    detail = {}

    # 按闸门名字分别统计「最近一段连续跳过」
    #
    # ⚠️ 2026-12-30 修正（E98）：**诊断型记录要「透明」**。
    #   闸门的 `--check` 模式（只探额度、不触发任务）也会往正式历史写一行
    #   `result=ok reason=gate_passed check_only=true`。
    #   → 它**既不是一次跳过，也不是一次真通过** → 它不该**切断**连续跳过。
    #   → 旧版把它当普通 `ok` 处理 → **一条手动探测行就把整段连续中断切断**
    #     → 30 天的枯竭被洗成 2 天 + 「现已恢复」（实测：历史里所有 `ok`
    #        全是 `check_only=True`，从来没一次是真通过）。
    #   → 修法：**check_only 的行在连续段统计里直接跳过**（transparent）——
    #     既不计入 skipped，也不打断 streak，也不算「恢复」。
    #
    #   注：判据的**其它**用途（比如「最近一次运行的结果」）仍然看这些行，
    #     因为它们确实发生过 —— 只是它们**不构成「闸门让任务跑起来了」的证据**。
    by_name: dict[str, list] = {}
    for row in logs:
        name, ts, res = row[0], row[1], row[2]
        reason = row[3] if len(row) > 3 else None
        check_only = bool(row[4]) if len(row) > 4 else False
        by_name.setdefault(name, []).append((ts, res, reason, check_only))

    for name, rows in sorted(by_name.items()):
        # ⚠️ 2026-11-17 修正：**同一次闸门决策可能留下两条记录**
        #   （旧版闸门一次失败会写 `blocked` + `skipped` 两条，时间戳相同）。
        #   → 序列变成 skipped, blocked, skipped, blocked, ...
        #   → 「连续跳过」被 blocked 打断 → 真实的 3 次连跳被算成 1 次 → **漏报**。
        #   → 判据层也要能读**历史遗留**的旧记录：
        #     把 `blocked` 归一化成 `skipped`（两者都表示「闸门没让 agentTurn 跑」）。
        #     闸门侧已改成「一次决策一条记录」，但旧历史还在，归一化让两者都算对。
        # rows 里每条是 (ts, res, reason, check_only)
        #
        # 归一化 + **去重**：
        #   旧版闸门一次失败写两条（同时间戳）：
        #     blocked (原始预检文本) + skipped (分类后的 reason)
        #   两者都表示「闸门没让 agentTurn 跑」→ 都算 skipped，
        #   但**同一次决策只能算一次** → 同时间戳的重复要合并。
        #   合并时**优先保留 skipped 那条**（它的 reason 是分类过的，
        #   比 blocked 的原始预检文本干净 —— 原始文本会污染措辞）。
        _by_ts: dict = {}
        _order: list = []
        for (ts, res, reason, check_only) in rows:
            if res == "blocked":
                res = "skipped"
                # 旧版 blocked 记录里的 reason 是**原始预检结论文本**
                # （如「结论：**上游瞬时过载**（不是额度问题）—— 重试后仍不通」），
                # 措辞很脏。→ 用**同一套分类规则**归一成结构化标签。
                reason = _classify_reason_text(reason)
            if ts in _by_ts:
                # 同时间戳已有一条 → 合并（保留有 reason 的那条）
                prev_res, prev_reason, prev_co = _by_ts[ts]
                if not prev_reason and reason:
                    _by_ts[ts] = (res, reason, prev_co or check_only)
                continue
            _by_ts[ts] = (res, reason, check_only)
            _order.append(ts)
        rows = [(ts, _by_ts[ts][0], _by_ts[ts][1], _by_ts[ts][2]) for ts in _order]

        # ⚠️ 2026-12-30（E98）：**诊断型记录（check_only）在连续段统计里透明**。
        #   它既不是一次跳过，也不是一次真通过 → 既不计入 streak，也不打断 streak。
        #   （否则一条手动探测行就把整段连续中断切断 —— 30 天枯竭被洗成 2 天。）
        streak_rows = [r for r in rows if not r[3]]

        # ⚠️ 2027-01-01 修：**按时间戳排序**再去算连续段和跨度。
        #   契约上 judge 收的是「时间升序」，但**真实数据不保证升序** ——
        #   实测合并后的 70 条里有 **5 处乱序**（全是 check_only 诊断行
        #   被插在了比它早的位置，例如 12-28 05:43 排在 12-28 09:00 之后）。
        #
        #   乱序的代价不是「多报」，是**算错**：
        #   跨度计算要求 `e1 >= e0`（末 ≥ 首），乱序时首 > 末 →
        #   → `streak_span_hours = 0` → `span_ok = False` →
        #   → **持续枯竭被误判成「一次事故的重试」**（retry_only）→ 只给 WARN
        #   → 真·长期枯竭被降级（2027-01-01 写单测时踩到）。
        #
        #   → 判据自己**不假设输入有序**：先排序，再算。
        def _ts_key(_r):
            return re.sub(r"[TZ:-]", "", str(_r[0]))[:14]
        streak_rows.sort(key=_ts_key)

        # 从最新往回数连续 skipped（**当前**还在跳的这段）
        consecutive = 0
        reasons: list[str] = []
        for _ts, res, reason, _co in reversed(streak_rows):
            if res == "skipped":
                consecutive += 1
                if reason:
                    reasons.append(reason)
            else:
                break

        # ⚠️ 2026-11-16 18:25 补（关键修正）：
        #   上面那段只覆盖「**现在还在跳**」的情况。
        #   但闸门连跳 3 天、**第 4 天恢复了**的形态更常见 ——
        #   而那时 `consecutive` = 0 → **完全不报** →
        #   「额度枯竭了 3 天」这件事被恢复**掩盖**了。
        #
        #   这正是我 09:15 自己犯过的那个 bug（`_outage_span_days` 用
        #   「最新一次运行 − 最后一次成功」当跨度 → 任务一恢复，
        #   6 天的中断被缩成 1 天，正好抹掉最该留痕的那段）。
        #   → **连续段必须独立地找，不能只从最新一条往回数。**
        #
        #   判据：扫**整段历史**，找**最近的一段**连续 skipped（长度 ≥ 阈值即报），
        #   并区分「还在跳」和「已恢复」两种措辞。
        best_streak = 0          # 窗口内最近的一段连续跳过长度
        best_end_idx = -1        # 那段的结束下标（最新那条在最后）
        cur = 0
        # ⚠️ E98：在 **streak_rows**（已剔除诊断型行）上找连续段，
        #   否则一条 `check_only` 的 ok 会把整段连续中断切断。
        for i, (_ts, res, _r, _co) in enumerate(streak_rows):
            if res == "skipped":
                cur += 1
            else:
                cur = 0
            if cur >= best_streak:
                best_streak = cur
                best_end_idx = i
        # 该段里的原因
        streak_reasons: list[str] = []
        if best_streak > 0:
            for (_ts, res, reason, _co) in streak_rows[best_end_idx - best_streak + 1: best_end_idx + 1]:
                if res == "skipped" and reason:
                    streak_reasons.append(reason)
        recovered = best_streak >= FAIL_CONSECUTIVE and consecutive < FAIL_CONSECUTIVE

        # ⚠️ 2027-01-01 修（假告警 · 「还在跳」误判）：
        #   `consecutive` 是**从最新一条往回数**的连续 skipped。
        #   但 `streak_rows` 过滤掉了 check_only 诊断行 →
        #   **最新的真实记录**可能是一条很久以前的 skipped，
        #   而那之后只有诊断型 ok → `consecutive` 仍 = 那一段的条数
        #   → 判据以为「**现在还在跳**」→ 措辞写「需要充值」
        #   → **实际闸门早就通了**（daily-reflection 最后一次真实跳过
        #     是 2026-12-26，之后只有 check_only 的 ok）→ 制造无用动作。
        #
        #   修法：判断「还在跳」不能只看**条数**，还要看**这段跳过结束到现在过了多久**。
        #   → 连续段结束已超过 GRACE 天 → 即使 consecutive >= 阈值，也按「已恢复」措辞。
        #   （保留 FAIL 级别：历史枯竭值得留痕，只是不该催人现在去充值）
        _GRACE_DAYS = 2
        _streak_end_dt = None
        try:
            import datetime as _dt_mod
            _raw_end = streak_rows[best_end_idx][0] if best_end_idx >= 0 else None
            if _raw_end:
                _core = re.sub(r"[TZ:-]", "", str(_raw_end))[:14]
                _streak_end_dt = _dt_mod.datetime.strptime(_core, "%Y%m%d%H%M%S")
        except Exception:
            _streak_end_dt = None

        _days_since_streak_end = None
        if _streak_end_dt is not None:
            try:
                _now = _dt_mod.datetime.now(_streak_end_dt.tzinfo)
                _days_since_streak_end = (_now - _streak_end_dt).total_seconds() / 86400.0
            except Exception:
                _days_since_streak_end = None

        _stale_streak = (
            _days_since_streak_end is not None
            and _days_since_streak_end > _GRACE_DAYS
        )
        if _stale_streak:
            recovered = True

        # ⚠️ 2026-11-18（E78）：**次数必须换算成时长**。
        #   只数条数 → 「同一起上游 529 被 timer 重试 3 遍」= 27 分钟，
        #   却被当成「连续 3 天枯竭」→ 占用「该充值」的告警名额 → 信号稀释。
        #   → 这里算出那段连续跳过的**首末时间戳 + 跨度**，
        #     供下面判断「是持续枯竭，还是一次事故的重试」。
        streak_span_days = 0
        streak_span_hours = 0.0
        streak_start_ts = None
        streak_end_ts = None
        if best_streak > 0 and best_end_idx >= 0:
            seg = streak_rows[best_end_idx - best_streak + 1: best_end_idx + 1]
            streak_start_ts = seg[0][0]
            streak_end_ts = seg[-1][0]
            e0 = _ts_to_epoch(streak_start_ts)
            e1 = _ts_to_epoch(streak_end_ts)
            if e0 is not None and e1 is not None and e1 >= e0:
                streak_span_hours = (e1 - e0) / 3600.0
                # 自然日跨度：首末日期不同则至少跨 1 天；
                # 要「≥2 个自然日」需要首末日期差 ≥1 天（end_date - start_date ≥ 1）
                # ⚠️ ts 格式是 `YYYY-MM-DD-HHMMSS`（带连字符），不是 YYYYMMDD
                d0 = streak_start_ts[:10].replace("-", "")   # YYYYMMDD
                d1 = streak_end_ts[:10].replace("-", "")
                try:
                    import datetime
                    dd0 = datetime.datetime.strptime(d0, "%Y%m%d").date()
                    dd1 = datetime.datetime.strptime(d1, "%Y%m%d").date()
                    streak_span_days = (dd1 - dd0).days + 1
                except Exception:
                    streak_span_days = 0

        # 达到条数阈值 **且** 跨度够长 → 才是「持续枯竭」
        span_ok = (streak_span_days >= SPAN_MIN_DAYS) or (streak_span_hours > SPAN_MIN_HOURS)
        sustained = best_streak >= FAIL_CONSECUTIVE and span_ok
        # 条数够但跨度不够 → 一次事故的重试，不是持续枯竭
        retry_only = best_streak >= FAIL_CONSECUTIVE and not span_ok

        detail[name] = {
            "n_logs": len(rows),
            "consecutive_skipped": consecutive,
            "best_streak": best_streak,
            "best_streak_end_ts": streak_rows[best_end_idx][0] if best_end_idx >= 0 else None,
            "best_streak_start_ts": streak_start_ts,
            "streak_span_days": streak_span_days,
            "streak_span_hours": round(streak_span_hours, 2),
            "span_ok": span_ok,
            "sustained": sustained,
            "retry_only": retry_only,
            "recovered": recovered,
            "days_since_streak_end": _days_since_streak_end,
            "stale_streak": _stale_streak,
            "last_result": rows[-1][1],
            "last_ts": rows[-1][0],
            # 最近一条**真**（非诊断）运行的结果 —— 诊断型 ok 不构成「跑起来了」的证据
            "last_real_result": (streak_rows[-1][1] if streak_rows else None),
            "reasons": sorted(set(reasons)),
            "streak_reasons": sorted(set(streak_reasons)),
        }

        # ⚠️ 2026-11-16：措辞必须**忠实反映跳过原因**。
        #   三种原因的处置完全不同：
        #     · quota         → 需要牛哥哥充值（长期枯竭）
        #     · upstream_busy → 上游过载，等 1-5 分钟就恢复（不是充值问题）
        #     · rate_limited  → 普通限流，等一会就好（不是充值问题）
        #   全写成「额度不足 → 需要充值」= 把上游抖动误报成要掏钱（E66 假警报）。
        #   → **全部是 quota** 才说「需要充值」；否则说「上游侧原因」。
        # ⚠️ 老日志（修复前写的）没有结构化 reason → reasons 为空。
        #   **不能**当成 quota（那是凭空指控「该充值」），也不能说成「上游侧」（那是凭空归因）。
        #   → 老实说「原因未记录」。
        uniq = sorted(set(streak_reasons or reasons))
        all_quota = bool(uniq) and all(r == "quota" for r in uniq)
        any_quota = "quota" in uniq
        if sustained:
            if all_quota:
                why = "额度长期枯竭，需要充值（E74）"
            elif any_quota:
                why = f"原因混合（额度 + 其他：{','.join(uniq)}），其中含额度不足（E74）"
            elif not uniq:
                why = ("跳过原因**未记录**（旧格式日志没有结构化 reason）"
                       "→ 不能据此断言该充值，请先看预检结论（E74）")
            elif uniq == ["unknown"]:
                why = "跳过原因**未知**（reason=unknown）→ 先看预检结论，暂不判充值（E74）"
            else:
                # ⚠️ 措辞要**自证分类**（2026-11-17 实测踩到）：
                #   这条 FAIL 会被 healthcheck 的 is_waiting() 分栏。
                #   原来只写「不用充值，先看上游是否恢复」→
                #   既不含「Token Plan」也不含「额度耗尽」→ 被归进「**可处理**」→
                #   但上游过载**谁都不用做什么**（等 1-5 分钟就好，而且已经恢复了）→
                #   → 长期性假警报。
                #   → 明确写「**无需处理**」，并让 is_waiting() 能认出来。
                why = (f"跳过原因**不是额度**（上游侧：{','.join(uniq)}）"
                       "→ 不用充值，先看上游是否恢复（E74）"
                       "；**上游瞬时过载，无需处理**，等上游恢复即可")
            if recovered:
                # 措辞要区分：**已经恢复了**，但历史里有一段连续跳过
                #
                # ⚠️ 2027-01-01 修（假告警）：
                #   `why` 里写死「额度长期枯竭，需要充值（E74）」→
                #   但**已恢复**意味着现在闸门是通的、额度是够的 →
                #   这句话会让人**现在去充值**（实际不需要）→ 主动制造无用动作。
                #   → 「已恢复」和「仍在枯竭」是**两种不同状态**，措辞必须不同：
                #     · 已恢复 → 说明历史 + 明确「**当前无需处理**」
                #     · 仍在枯竭 → 才提充值
                #   （保留 FAIL 级别：历史枯竭值得知道，见下方自测 12/13）
                if all_quota:
                    why = ("额度长期枯竭**（历史）**，但**现已恢复** → "
                           "**当前无需充值**（E74）；"
                           "若再次连续跳过并持续到今天，再考虑充值")
                else:
                    why = f"{why}（**现已恢复，当前无需处理**）"
                problems.append(
                    f"{name} 最近曾连续 {best_streak} 次被闸门跳过"
                    f"（{streak_start_ts} → {streak_end_ts}，"
                    f"跨 {streak_span_days} 天/{streak_span_hours}小时，"
                    f"截至 {detail[name]['best_streak_end_ts']}，现已恢复）"
                    f" -- {why}")
            else:
                # ⚠️ 2026-12-31 修：这里的「最后一次」**不能**用 `rows[-1][0]`。
                #   `rows` 含**诊断型行**（check_only）→ 一条手动 `--check` 探测
                #   （result=ok）会排在最后 → 措辞变成
                #   「最后一次 2026-12-31-005828Z，已连续跳过 6 次」，
                #   而那一次其实**根本没跳**（是成功的诊断探测）→
                #   **读的人会被误导成「今天还在跳」**。
                #   → 必须取**连续跳过段的最后一个 skipped 行** = `streak_end_ts`
                #     （这段的结束点必然是 skipped，因为段是连续的）。
                #   → 同时把「诊断型行」的存在说明白，避免读者困惑
                #     「我刚测过是好的，为什么还报」。
                diag_note = ""
                _last_raw = rows[-1] if rows else None
                if _last_raw and _last_raw[3]:      # 第 4 个字段 = check_only
                    diag_note = ("；注意：最新一条是**诊断型探测**（check_only，"
                                 "不是真实运行），已从连续段统计中剔除")
                problems.append(
                    f"{name} 最近连续 {consecutive} 次被闸门跳过"
                    f"-- 最后一次**真实跳过** {streak_end_ts}，"
                    f"已连续跳过 {consecutive} 次；{why}{diag_note}"
                )
        elif retry_only:
            # ⚠️ E78：条数够但**跨度不够** → 这不是持续枯竭，
            #   是一次事故被 timer 重试了 N 遍 → 只报 WARN，**不占用额度告警名额**。
            #   措辞必须把**首末时间戳**打出来（E78 教训③），
            #   让读的人一眼看出这是「27 分钟」还是「3 天」。
            rs = ",".join(sorted(set(streak_reasons)))
            span_desc = (f"{streak_start_ts} → {streak_end_ts}"
                         f"（仅 {round(streak_span_hours, 2)} 小时 / "
                         f"{streak_span_days} 个自然日）")
            warns.append(
                f"{name} 曾连续 {best_streak} 次被闸门跳过，但**跨度仅 {span_desc}**"
                f" → 这是**一次事故的重试**，不是持续枯竭，不占用额度告警名额（E78）"
                + (f"；原因 {rs}" if rs else "")
            )
        elif best_streak >= 2:
            # 曾经连续跳过 2 次（不到阈值），但**已经恢复** → 值得提一句
            rs = ",".join(sorted(set(streak_reasons))) if streak_reasons else "未记录"
            warns.append(
                f"{name} 最近曾连续 {best_streak} 次被闸门跳过（原因 {rs}），现已恢复"
            )
        elif consecutive >= 1:
            rs = ",".join(sorted(set(reasons))) if reasons else "未记录"
            warns.append(
                f"{name} 最近一次被闸门跳过（原因 {rs}），连续 {consecutive} 次"
            )

    return problems, warns, detail


def self_test() -> int:
    """自检：确保判据没被改坏。返回 0 = 通过。"""
    # 1) 解析 GATE_RESULT
    assert parse_result("foo\nGATE_RESULT=skipped reason=quota\n") == "skipped"
    assert parse_result("GATE_RESULT=ok reason=gate_passed") == "ok"
    assert parse_result("nothing here") is None

    # 2) 连续 3 次跳过 → FAIL
    logs = [
        ("daily-learning-gate", "2026-11-16-090000", "skipped"),
        ("daily-learning-gate", "2026-11-17-090000", "skipped"),
        ("daily-learning-gate", "2026-11-18-090000", "skipped"),
    ]
    p, w, d = judge(logs)
    assert p, "连续 3 次跳过应 FAIL"
    assert "连续 3 次" in p[0], p[0]
    # E78：这条必须是「持续枯竭」（跨度够）而不是「一次事故的重试」
    dd = d["daily-learning-gate"]
    assert dd["sustained"] is True, dd
    assert dd["span_ok"] is True, dd
    assert dd["streak_span_days"] >= SPAN_MIN_DAYS, dd

    # 2b) ⚠️ **E78 核心用例**：条数够但跨度不够 → 只报 WARN，**不占额度名额**
    #     这三条是**同一天早上、27 分钟内**的 3 次重试（真实翻车数据）。
    #     旧实现会把它当成「连续 3 天枯竭」→ 占用额度告警名额。
    logs_retry = [
        ("daily-learning-gate", "2026-11-17-090152", "skipped"),
        ("daily-learning-gate", "2026-11-17-092039", "skipped"),
        ("daily-learning-gate", "2026-11-17-092823", "skipped"),
    ]
    pr, wr, dr = judge(logs_retry)
    assert not pr, f"27 分钟内的 3 次重试**不应**占用额度告警名额: {pr}"
    assert wr, "同一天内的重试应给 WARN"
    drr = dr["daily-learning-gate"]
    assert drr["best_streak"] == 3, drr
    assert drr["sustained"] is False, drr
    assert drr["retry_only"] is True, drr
    assert drr["span_ok"] is False, drr
    # 措辞必须把首末时间戳打出来（E78 教训③）
    assert "2026-11-17-090152" in wr[0] and "2026-11-17-092823" in wr[0], wr[0]
    assert "E78" in wr[0], wr[0]

    # 2c) 跨度刚过 6 小时线 → 算持续（阈值另一条路径）
    logs_span_ok = [
        ("daily-learning-gate", "2026-11-16-090000", "skipped"),
        ("daily-learning-gate", "2026-11-16-160000", "skipped"),
        ("daily-learning-gate", "2026-11-16-170000", "skipped"),
    ]
    ps, ws, ds = judge(logs_span_ok)
    assert ps, f"首末间隔 >6 小时应算持续枯竭: {ps}"
    assert ds["daily-learning-gate"]["span_ok"] is True, ds

    # 3) 中间断一个 ok → 不算连续 → 不 FAIL
    logs2 = [
        ("daily-learning-gate", "2026-11-16-090000", "skipped"),
        ("daily-learning-gate", "2026-11-17-090000", "ok"),
        ("daily-learning-gate", "2026-11-18-090000", "skipped"),
    ]
    p2, w2, d2 = judge(logs2)
    assert not p2, f"断了就不算连续: {p2}"
    assert d2["daily-learning-gate"]["consecutive_skipped"] == 1

    # 4) 只有 1-2 次 → 不 FAIL
    logs3 = [
        ("daily-learning-gate", "2026-11-17-090000", "skipped"),
        ("daily-learning-gate", "2026-11-18-090000", "skipped"),
    ]
    p3, w3, _ = judge(logs3)
    assert not p3, p3
    assert w3, "1-2 次跳过应给 WARN"

    # 5) 完全没有跳过 → 不报
    logs4 = [
        ("daily-learning-gate", "2026-11-16-090000", "triggered"),
        ("daily-learning-gate", "2026-11-17-090000", "ok"),
    ]
    p4, w4, _ = judge(logs4)
    assert not p4 and not w4, (p4, w4)

    # 6) 两个闸门分开统计（互不干扰）
    logs5 = [
        ("daily-learning-gate", "2026-11-16-090000", "skipped"),
        ("daily-reflection-gate", "2026-11-16-090000", "triggered"),
    ]
    p5, w5, d5 = judge(logs5)
    assert not p5, p5
    assert d5["daily-learning-gate"]["consecutive_skipped"] == 1
    assert d5["daily-reflection-gate"]["consecutive_skipped"] == 0

    # 7) collect_logs 对不存在的目录不炸
    assert collect_logs(Path("/nonexistent/dir")) == []

    # 8) ⚠️ **故障注入**：造真的日志文件，验证 collect_logs + judge 全链路能认出来
    #    （2026-11-16 第一版的 bug：正则用了 `^GATE_RESULT=` + re.M，
    #     而真实行是 `[daily-learning-gate] GATE_RESULT=skipped ...` → 行首有前缀，
    #     `^` 匹配不上 → **注入 3 份 skipped 日志，判据仍报「尚未运行过」= 装死**。
    #     这个用例就是为了防止它再装死。）
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for d in ("2026-11-16", "2026-11-17", "2026-11-18"):
            (tmp / f"daily-learning-gate-{d}-090000.txt").write_text(
                f"===== daily-learning-gate {d} 09:00:00 =====\n"
                f"[daily-learning-gate] GATE_RESULT=skipped reason=quota\n"
                f"EXIT=0\n",
                encoding="utf-8")
        got = collect_logs(log_dir=tmp)
        assert len(got) == 3, f"应读到 3 份日志，实际 {got}"
        assert all(g[2] == "skipped" for g in got), got
        pp, ww, dd = judge(got)
        assert pp, "注入的连续跳过必须被认出来（否则断言装死）"
        assert dd["daily-learning-gate"]["consecutive_skipped"] == 3, dd

    # 9) 同样注入但只有 2 次 → 不 FAIL（阈值 3）
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for d in ("2026-11-17", "2026-11-18"):
            (tmp / f"daily-learning-gate-{d}-090000.txt").write_text(
                f"[daily-learning-gate] GATE_RESULT=skipped reason=quota\n", encoding="utf-8")
        pp, ww, dd = judge(collect_logs(log_dir=tmp))
        assert not pp, pp
        assert ww, "2 次跳过应给 WARN"

    # 10) 持久化历史：能读出来 + 名字归一 + 坏行不炸
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        hp = Path(td) / "gate-history.jsonl"
        hp.write_text(
            '{"ts": "2026-11-16T09:00:00", "job": "daily-learning", "result": "skipped", "reason": "quota"}\n'
            '{"ts": "2026-11-17T09:00:00", "job": "daily-learning", "result": "skipped", "reason": "quota"}\n'
            '{"ts": "2026-11-18T09:00:00", "job": "daily-learning", "result": "skipped", "reason": "quota"}\n'
            '这行是坏的\n'
            '{"ts": "2026-11-19T09:00:00", "job": "daily-reflection", "result": "triggered"}\n',
            encoding="utf-8")
        h = collect_history(path=hp)
        assert len(h) == 4, f"坏行应被跳过，应读到 4 条，实际 {len(h)}"
        assert h[0][0] == "daily-learning-gate", h[0]
        assert h[0][2] == "skipped" and h[0][3] == "quota", h[0]
        assert h[3][0] == "daily-reflection-gate", h[3]
        assert h[3][3] == "", h[3]
        # 连续 3 次跳过 → FAIL（和日志来源同口径）
        pp, ww, dd = judge(h)
        assert pp, "历史里的连续 3 次跳过也必须被认出来"
        assert dd["daily-learning-gate"]["consecutive_skipped"] == 3, dd

    # 11) 不存在的历史文件不炸
    assert collect_history(path=Path("/nonexistent/gate-history.jsonl")) == []

    # 12) ⚠️ 关键回归：**连跳 N 次后恢复**，不能因为恢复就不报
    #   这正是我 09:15 自己犯过的 bug（`_outage_span_days` 用
    #   「最新一次 − 最后一次成功」当跨度 → 任务一恢复，6 天的中断被缩成 1 天，
    #   正好抹掉最该留痕的那段）。
    #   → 连续段必须**独立地扫整段历史**找出来，不能只从最新一条往回数。
    rows_recover = [
        ("daily-learning-gate", "2026-11-17-090000", "skipped", "quota"),
        ("daily-learning-gate", "2026-11-18-090000", "skipped", "quota"),
        ("daily-learning-gate", "2026-11-19-090000", "skipped", "quota"),
        ("daily-learning-gate", "2026-11-20-090000", "ok", "gate_passed"),
    ]
    pr, wr, dr = judge(rows_recover)
    assert pr, f"连跳 3 次后恢复也必须报（别让恢复掩盖中断）: {pr} {wr}"
    assert "现已恢复" in pr[0], pr[0]
    assert dr["daily-learning-gate"]["best_streak"] == 3, dr
    assert dr["daily-learning-gate"]["recovered"] is True, dr
    assert dr["daily-learning-gate"]["consecutive_skipped"] == 0, dr

    # 13) 恢复后的措辞不能指控充值，除非 reason 确实是 quota
    rows_busy = [
        ("daily-learning-gate", "2026-11-17-090000", "skipped", "upstream_busy"),
        ("daily-learning-gate", "2026-11-18-090000", "skipped", "upstream_busy"),
        ("daily-learning-gate", "2026-11-19-090000", "skipped", "upstream_busy"),
        ("daily-learning-gate", "2026-11-20-090000", "ok", "gate_passed"),
    ]
    pb, wb, _ = judge(rows_busy)
    assert pb, "连跳 3 次（上游原因）也要报"
    assert "不用充值" in pb[0] or "不是额度" in pb[0], pb[0]
    assert "需要充值" not in pb[0], f"上游原因不该指控充值: {pb[0]}"

    # 14) 连跳 2 次后恢复 → 不到阈值 → WARN 而不是 FAIL
    rows_two = [
        ("daily-learning-gate", "2026-11-19-090000", "skipped", "quota"),
        ("daily-learning-gate", "2026-11-20-090000", "skipped", "quota"),
        ("daily-learning-gate", "2026-11-21-090000", "ok", "gate_passed"),
    ]
    p2, w2, d2 = judge(rows_two)
    assert not p2, f"2 次不到阈值不该 FAIL: {p2}"
    assert w2, "2 次连跳后恢复应给 WARN"

    # 15) ⚠️ 2027-01-01（假告警修复）反向保护：
    #     「连续段结束已久」→ 措辞必须说**当前无需充值**，
    #     但**绝不能**因此把这段历史从 FAIL 里抹掉（要留痕）。
    #
    #     现场：daily-reflection 最后一次**真实**跳过是 2026-12-26，
    #     之后只有 check_only 诊断行（被过滤掉）→ consecutive 仍 = 6
    #     → 判据以为「现在还在跳」→ 写「需要充值」→ 但闸门早通了。
    import datetime as _dt
    _today = _dt.datetime.now(_dt.timezone.utc)
    # ⚠️ 测试数据有**两个**必须同时满足的条件（2027-01-01 实测连踩两次）：
    #   ① 时间戳**各不相同** —— judge 按 (闸门名, ts, result) 去重，
    #      三条同一时刻会被压成 1 条 → 算成「连续 1 次」→ 不到阈值。
    #   ② 必须**跨天**（E78）—— 同一���内的连跳算「一次事故被重试」
    #      → 判为 WARN 而非 FAIL。跨度不够 → 根本进不了 FAIL 分支。
    #   （两次失败时一度以为是实现错了 —— 其实是**测试数据自己**不合格。）
    _old = [(_today - _dt.timedelta(days=30 + i)).strftime("%Y-%m-%d-%H%M%S")
            for i in range(3)]
    _recent = [(_today - _dt.timedelta(days=i)).strftime("%Y-%m-%d-%H%M%S")
               for i in range(3)]
    rows_stale = [
        ("daily-learning-gate", _old[0], "skipped", "quota"),
        ("daily-learning-gate", _old[1], "skipped", "quota"),
        ("daily-learning-gate", _old[2], "skipped", "quota"),
    ]
    ps, ws, ds = judge(rows_stale)
    assert ps, "久远的连续跳过仍要留痕（不能因为「已恢复」就不报）"
    assert "无需充值" in ps[0], f"应明确写当前无需充值: {ps[0]}"
    assert ds["daily-learning-gate"].get("stale_streak") is True, ds

    # 15b) ⚠️ **反向保护**：连续段是**当前**的（最近 3 天）→
    #      必须**仍然**指控充值，不能被「已恢复」逻辑放过。
    rows_live = [
        ("daily-learning-gate", _recent[0], "skipped", "quota"),
        ("daily-learning-gate", _recent[1], "skipped", "quota"),
        ("daily-learning-gate", _recent[2], "skipped", "quota"),
    ]
    pl, wl, dl = judge(rows_live)
    assert pl, "**当前**正在连续跳过必须报出来（真故障不能放过）"
    assert "需要充值" in pl[0], f"当前枯竭就该提示充值: {pl[0]}"
    assert "无需充值" not in pl[0], f"当前枯竭不该说无需充值: {pl[0]}"
    assert dl["daily-learning-gate"].get("stale_streak") is False, dl

    print("【G】闸门跳过判据自检: ✅ 全部通过")
    return 0


def merge_sources(logs, hist):
    """合并两个数据源（闸门日志 + 持久化历史），去重并按 epoch 排序。

    ## 为什么要有这个函数（E98 连带发现 3）

    合并逻辑原本**内联在 `main()` 里** → 单测想验证它只能**复刻一份**，
    而 E11 的教训就是「**抄一份判据 = 两份判据悄悄漂移**」：
    实测复刻出来的测试，**把真身改回字符串排序后依然全绿** → 那个测试等于没测。
    → 抽成独立函数，让单测能**直接调真身**。

    ## 三层去重 / 排序

    1. **同源同 ts 去重**：key = (闸门名, 归一化 ts)，**不带 result**
       （旧版闸门一次失败写 blocked + skipped 两条）→ 一次决策只算一次
    2. **跨源去重**：同一闸门、同一「未放行」结果、且相隔 < 5 分钟 → 同一次决策
       （旧历史用「写入时刻」，日志文件名用「启动时刻」，预检跑 ~80s → 差 ~80 秒）
    3. **排序**：**按 epoch**，不能按字符串
       （两个源的 ts 归一后字面格式仍不同：本地 `...-070032` vs UTC `...-230040Z`
        → 字符串排序会把两者当两套日历交错排 → 连续段首末颠倒 → 跨度恒 0.0 小时）
    """
    # 去重 key = (闸门名, 归一化后的 ts)
    # ⚠️ **不带 result** —— 同一个决策可能在两个源里各留一条
    #   （旧版闸门一次失败写 blocked + skipped 两条）。
    #   → 只按 (name, ts) 去重，才不会把**一次决策数成两次**。
    #   → 合并时优先保留 reason 更「干净」的那条（skipped 的分类 reason，
    #     比 blocked 的原始预检文本好用）。
    _by_key: dict = {}
    _order: list = []
    for row in list(logs) + list(hist):
        key = (row[0], row[1])
        reason = row[3] if len(row) > 3 else None
        # ⚠️ E98：`check_only` 必须**穿过合并**传下去，
        #   否则合并阶段就把「这是诊断型记录」这个信息弄丢了。
        check_only = bool(row[4]) if len(row) > 4 else False
        if key in _by_key:
            prev = _by_key[key]
            # 优先保留「有 reason 且 reason 不是原始预检文本」的那条
            if not prev[3] and reason:
                _by_key[key] = (prev[0], prev[1], prev[2], reason, prev[4] or check_only)
            continue
        _by_key[key] = (row[0], row[1], row[2], reason, check_only)
        _order.append(key)
    merged = [_by_key[k] for k in _order]

    # ⚠️ 2026-11-17：**跨源**的同一决策去重（旧历史遗留）。
    #   旧版闸门的历史记录用「**写入时刻**」，日志文件名用「**启动时刻**」，
    #   预检跑 ~80s → 同一个决策在两个源里差 ~80 秒 → 上面按 ts 去重**去不掉**
    #   → 一次决策被数成两次（今天实测：日志 09:00:32 vs 历史 09:01:52）。
    #   → 闸门侧已改成统一用启动时刻；但**旧记录还在**，
    #     所以判据侧再加一层：**同一闸门、同一「未放行」结果、且相隔 < 5 分钟**
    #     的两条记录 → 判为同一次决策，合并。
    #     （5 分钟：够覆盖一次预检的耗时，又不至于把连续几天的跳过误合并）
    _DEDUP_WINDOW_SEC = 300
    _merged2: list = []
    for row in merged:
        g, ts, res, reason = row[0], row[1], row[2], (row[3] if len(row) > 3 else None)
        check_only = bool(row[4]) if len(row) > 4 else False
        folded = False
        for i, prev in enumerate(_merged2):
            if prev[0] != g or prev[2] != res:
                continue
            # 前一条也是「未放行」类结果才需要合并
            if prev[2] not in ("skipped", "blocked", "error"):
                continue
            try:
                a = _ts_to_epoch(prev[1])
                b = _ts_to_epoch(ts)
            except Exception:
                continue
            if a is None or b is None:
                continue
            if abs(b - a) <= _DEDUP_WINDOW_SEC:
                # 合并：保留 reason 更干净的那条（check_only 一并传下去）
                if not prev[3] and reason:
                    _merged2[i] = (g, prev[1], prev[2], reason,
                                   prev[4] if len(prev) > 4 else False)
                folded = True
                break
        if not folded:
            _merged2.append((g, ts, res, reason, check_only))
    merged = _merged2
    # ⚠️ 排序必须用**归一化后**的 ts —— 两个数据源原本格式不同，
    #    直接字符串排序会交错错位（见 _norm_ts 的注释）。
    #
    # ⚠️ 2026-12-30 修正（E98 连带发现 3）：**排序要按 epoch，不是按字符串**。
    #   两个源的 ts 归一后仍**字面格式不同**：
    #     · 闸门日志文件名 → `2026-12-27-070032`（本地 CST，无 Z）
    #     · 历史文件       → `2026-12-26-230040Z`（UTC，带 Z）
    #   → 字符串排序把「本地格式」和「UTC 格式」**当成两套日历**交错排
    #     （`...-070032` 排在 `...-230039Z` 前面，因为 '0' < '2'）
    #   → 连续段的首末**顺序颠倒** → `e1 >= e0` 不成立 → 跨度恒为 0.0 小时
    #   → 又一次「跨度闸门被架空」→ 真·持续枯竭继续被降级成 WARN。
    #   → 修法：**按 epoch 排序**（epoch 已经正确区分了 UTC 与本地两个基准）。
    merged.sort(key=lambda x: (_ts_to_epoch(x[1]) is None, _ts_to_epoch(x[1]) or 0))
    return merged


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        raise SystemExit(self_test())
    logs = collect_logs()
    # 合并**持久化历史**（memory/gate-history.jsonl）：
    #   日志目录在 .gitignore 里 + 只留 30 天 → 机器重建/清理会丢历史，
    #   而「连续 3 次跳过」= 3 天，丢一次就再也攒不出来。
    #   → 两个来源**合并去重**（按 闸门名+ts+result）后一起判。
    hist = collect_history()
    merged = merge_sources(logs, hist)

    problems, warns, detail = judge(merged)
    for p in problems:
        print(f"FAIL {p}")
    for w in warns:
        print(f"WARN {w}")
    if not problems and not warns:
        if merged:
            src = f"（{len(logs)} 条日志 + {len(hist)} 条历史）"
            print(f"PASS 闸门最近 {len(merged)} 次运行无连续跳过{src}（额度正常）")
        else:
            print("PASS 闸门尚未运行过（无日志），无可判定内容")
    print(f"__G_FAILED__={1 if problems else 0}")
    print(f"__G_WARNED__={1 if warns else 0}")
