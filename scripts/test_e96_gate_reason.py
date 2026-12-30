#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E96 回归单测：闸门的 reason 分类**不能**被预检的兜底文案污染。

## 这条测试在防什么（2026-12-30 实测发现）

预检失败时，它会打印**两行**：

```
  ❌ 探测失败：HTTP 500 upstream internal error      ← 细节行：**判别信息在这**
 ❌ 结论：**先别跑** —— 额度不够，跑也是白烧（还会白占几分钟）   ← 结论行：**所有失败模式都一样**
```

而预检的 `else` 兜底分支对**任何未识别的失败**
（500 / 超时 / DNS / 502 / 密钥失效）都打印**和真额度一模一样的结论文案**。

→ 闸门若只抓结论行 → `_classify_reason` 看到「额度」二字 → `reason=quota`
→ 巡检报「该充值了」，而真实原因可能是「上游 500，重试就好」
→ **修复方向完全错**（与 12-28 修的 auth 问题是同一族）。

修法：**分类只用细节行**；没有细节行才退回结论行。

## 为什么测试要 import 真身

E11 的教训：**抄一份判据 = 两份判据会悄悄漂移**。
本测试直接 `import` `scripts/daily_learning_gate.py` 的 `_classify_reason`，
并**复刻闸门抓行的那几行逻辑**（因为它现在是内联在 `run_gate()` 里的，
不是独立函数）—— 见下方 `_gate_reason_from_output()`。

⚠️ **这条复刻是有意的**：它测的是「**闸门抓行 + 分类**」这个**组合行为**，
而不是只测 `_classify_reason` 单个函数。
（如果哪天把抓行逻辑抽成独立函数，这里应改为直接调用那个函数。）
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

WS = Path(__file__).resolve().parent.parent
GATE = WS / "scripts" / "daily_learning_gate.py"

_spec = importlib.util.spec_from_file_location("_gate_e96", GATE)
_gate = importlib.util.module_from_spec(_spec)
try:
    _spec.loader.exec_module(_gate)
except SystemExit:
    pass


def _gate_reason_from_output(out: str) -> tuple[str, str]:
    """复刻闸门 run_gate() 里的「抓行 + 分类」逻辑。

    与 `daily_learning_gate.py` 的实现保持同步 —— 改了那边这里也要改。
    """
    concl = ""
    detail = ""
    for line in out.splitlines():
        s = line.strip()
        if not detail and ("❌" in s or "⚠️" in s) and "结论" not in s and "建议" not in s:
            detail = s.lstrip("❌✅⚠️ ").strip()
        if "结论" in s and not concl:
            concl = s.lstrip("❌✅ ").strip()
    basis = detail or concl or "额度不足（未捕获到细节）"
    return _gate._classify_reason(basis), basis


HEAD = """============================================================
 配额预检
============================================================

【额度探测】（~15000 token 真实负载，不用小请求）
"""

QUOTA_CONCL = """
 ❌ 结论：**先别跑** —— 额度不够，跑也是白烧（还会白占几分钟）
    建议：等额度恢复，或改用更省的任务 / 手动写笔记
"""


def _cases():
    """(名字, 预检输出, 期望 reason)"""
    return [
        (
            "真·额度耗尽（429 + Token Plan）",
            HEAD + '  ❌ 额度不足：HTTP 429 {"base_resp":{"status_code":1008,"status_msg":"Token Plan 用量上限"}}'
            + QUOTA_CONCL,
            "quota",
        ),
        (
            "真·额度耗尽（402）",
            HEAD + "  ❌ 额度不足：HTTP 402 insufficient balance" + QUOTA_CONCL,
            "quota",
        ),
        (
            "真·上游 500（兜底文案污染）",
            HEAD + "  ❌ 探测失败：HTTP 500 upstream internal error" + QUOTA_CONCL,
            "unknown",
        ),
        (
            "真·探测超时（兜底文案污染）",
            HEAD + "  ❌ 探测失败：TimeoutError timed out" + QUOTA_CONCL,
            "unknown",
        ),
        (
            "真·DNS 失败（兜底文案污染）",
            HEAD + "  ❌ 探测失败：gaierror name resolution" + QUOTA_CONCL,
            "unknown",
        ),
        (
            "真·502（兜底文案污染）",
            HEAD + "  ❌ 探测失败：HTTP 502 Bad Gateway" + QUOTA_CONCL,
            "unknown",
        ),
        (
            "真·密钥失效 1004",
            HEAD + "  ❌ 密钥无效：1004 login fail (认证失败，不是额度问题)" + QUOTA_CONCL,
            "auth_failed",
        ),
        (
            "真·密钥失效 unauthorized",
            HEAD + "  ❌ 密钥无效：HTTP 401 unauthorized" + QUOTA_CONCL,
            "auth_failed",
        ),
        (
            "真·上游过载 529",
            HEAD + "  ❌ 上游繁忙：HTTP 529（overloaded，瞬时可恢复，非额度问题）\n"
            "\n ❌ 结论：**上游瞬时过载**（不是额度问题）—— 重试后仍不通\n"
            "    建议：等 1-5 分钟上游恢复再跑；这不是充值能解决的问题",
            "upstream_busy",
        ),
        (
            "真·普通限流 429",
            HEAD + "  ❌ 探测失败：HTTP 429（普通限流，非额度耗尽）rate limit reached\n"
            "\n ❌ 结论：**先别跑** —— 上游普通限流（非额度耗尽），等一会儿再试\n"
            "    建议：等 1-2 分钟重试；额度是好的，不用充值",
            "rate_limited",
        ),
    ]


def main() -> int:
    fails = []
    passed = 0

    def check(name, cond, detail=""):
        nonlocal passed
        if cond:
            passed += 1
        else:
            fails.append(f"{name} → {detail}")

    # 1) 全部失败模式的分类都必须符合期望
    for name, out, expected in _cases():
        got, basis = _gate_reason_from_output(out)
        check(f"分类 {name}", got == expected, f"期望 {expected} 实得 {got}（basis={basis!r}）")

    # 2) 关键回归点：**兜底文案污染**必须被挡住
    #    （旧实现只抓结论行 → 500/超时/DNS 全被打成 quota）
    polluted = [
        ("上游 500", HEAD + "  ❌ 探测失败：HTTP 500 upstream internal error" + QUOTA_CONCL),
        ("超时", HEAD + "  ❌ 探测失败：TimeoutError timed out" + QUOTA_CONCL),
        ("DNS", HEAD + "  ❌ 探测失败：gaierror name resolution" + QUOTA_CONCL),
    ]
    for name, out in polluted:
        got, _ = _gate_reason_from_output(out)
        check(f"兜底文案污染不误判为 quota（{name}）", got != "quota", f"被打成 {got}")

    # 3) 反向保护：**真·额度耗尽必须仍然被报成 quota**
    #    （防「修分类时把判据改弱」—— 那样真故障反而被藏起来）
    quota_out = (
        HEAD + '  ❌ 额度不足：HTTP 429 {"base_resp":{"status_code":1008,"status_msg":"Token Plan 用量上限"}}'
        + QUOTA_CONCL
    )
    got, _ = _gate_reason_from_output(quota_out)
    check("反向保护：真额度耗尽仍报 quota", got == "quota", f"实得 {got}")

    # 4) 无细节行时，必须退回结论行（不能变成空）
    only_concl = "\n ❌ 结论：**先别跑** —— 额度不够，跑也是白烧（还会白占几分钟）\n"
    got, basis = _gate_reason_from_output(only_concl)
    check("无细节行时退回结论行", got == "quota" and basis != "", f"got={got} basis={basis!r}")

    # 5) 空的预检输出 → 兜底成额度不足（不能崩，也不能分类成别的）
    got, _ = _gate_reason_from_output("")
    check("空输出兜底为 quota", got == "quota", f"实得 {got}")

    print(f"__SELF_TEST_PASSED__={passed}")
    print(f"__SELF_TEST_FAILED__={len(fails)}")
    for f in fails:
        print(f"FAIL {f}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
