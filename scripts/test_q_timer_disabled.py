#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""【Q】判据单测：巡检 timer 被停用时不应报 FAIL，但真故障仍要被抓到。

背景（2027-01-01 实测）：
  牛哥哥 2026-12-28 有意停用了 openclaw-healthcheck.timer（7 个 timer 全停）。
  但【Q】判据硬要求「当天必须有 timer 产出的巡检日志」→ 之后每天报一次假 FAIL：
      FAIL 今日(2027-01-01)巡检日志未产出 - systemd timer 没跑或跑失败
  → 这是典型的「判据过期」故障：判据在期待一个被**有意**停掉的东西。

修法：判据先问「timer 是不是有意停的」
  - timer disabled → PASS（非故障），提示改为心跳手动跑
  - timer enabled  → 保持 FAIL（真故障：该跑没跑）
  - 查不到状态    → 保持 FAIL（未知不等于没事）

本单测同时验证**反向保护**：真故障仍然 FAIL，不能被这次修复放过。

用法：
  python3 scripts/test_q_timer_disabled.py          # 跑单测
  python3 scripts/test_q_timer_disabled.py --self-test
"""
import re
import sys
from pathlib import Path

WS = Path('/root/.openclaw/workspace')
SH = WS / 'scripts' / 'healthcheck.sh'

FAILURES = []
CHECKS = 0


def check(name, cond, detail=''):
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ✅ PASS  {name}")
    else:
        print(f"  ❌ FAIL  {name}" + (f" — {detail}" if detail else ''))
        FAILURES.append(name)


def extract_block():
    """从 healthcheck.sh 里抽出【Q】的 PY4 块（真身，不抄一份判据）。"""
    src = SH.read_text(encoding='utf-8')
    m = re.search(
        r"inst_report=\$\(python3 - << 'PY4' 2>/dev/null\n(.*?)\nPY4", src, re.S)
    if not m:
        return None
    return m.group(1)


def run_block_with_timer_state(state):
    """把【Q】块里的 _timer_enabled 换成返回固定 state，跑一遍拿输出。

    state 取值：'enabled' / 'disabled' / None(查不到)

    ⚠️ 注意：**桩必须返回布尔值**，不能返回状态字符串。
       判据里写的是 `if _timer_state is False:` —— **身份比较**。
       返回字符串 'disabled' → `'disabled' is False` 为 False → 走进 FAIL 分支
       → 单测会误报「disabled 分支不报 FAIL」失败（2027-01-01 实测踩到）。
       所以这里按真实函数语义映射：enabled→True，disabled→False，查不到→None。
    """
    body = extract_block()
    if body is None:
        return None
    # 映射成真实函数的返回类型（bool / None）
    _ret = {'enabled': True, 'disabled': False}.get(state, None)
    stub = (
        "def _timer_enabled(name):\n"
        f"    return {_ret!r}\n"
    )
    body = re.sub(r"def _timer_enabled\(name\):\n(?:    .*\n)+", stub, body, count=1)
    ns = {'__name__': '__q_block__'}
    import io
    import contextlib
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            exec(compile(body, '<q_block>', 'exec'), ns)
    except SystemExit as e:
        # ⚠️ 判据块结尾是 `raise SystemExit(rc)` —— 这是**正常**的退出路径
        #    （rc=0 成功 / rc=1 有 FAIL），不是执行错误。
        #    2027-01-01 实测踩到：把它当 Exception 捕获 → 误判成「分支不可执行」。
        pass
    except Exception as e:
        return f'__ERROR__:{type(e).__name__}:{e}'
    return buf.getvalue()


def main():
    print("【Q】巡检 timer 停用 → 不应报 FAIL；真故障仍要被抓（2027-01-01 加）\n")

    body = extract_block()
    check("能从 healthcheck.sh 抽出【Q】判据真身", body is not None)
    if body is None:
        print("\n❌ 判据真身抽取失败，无法继续")
        return 1

    # ── 1) 判据里必须有「先问 timer 状态」的逻辑 ──
    check("判据包含 _timer_enabled 查询", '_timer_enabled' in body)
    # ⚠️ 检查「subprocess 被 import」而不是「import subprocess 字面量」——
    #    实际写法是合并形式 `import importlib.util, re, sys, subprocess`
    _imp_lines = [l for l in body.split('\n') if l.startswith('import ') or l.startswith('from ')]
    _has_sub = any(re.search(r'\bsubprocess\b', l) for l in _imp_lines)
    check("判据显式 import subprocess（否则 NameError 被 except 吞掉→静默失效）",
          _has_sub, f"import 行: {_imp_lines}")

    # ── 2) timer disabled → PASS ──
    out = run_block_with_timer_state('disabled')
    if out is None or out.startswith('__ERROR__'):
        check("timer disabled 分支可执行", False, out or 'no output')
    else:
        # ⚠️ 只看**巡检日志那一行**的结论，不能用「输出里没有 FAIL」这种粗判断 ——
        #   同一个块里还有【巡检说明同步】子检查，它的 FAIL 与本判据无关
        #   （2027-01-01 实测踩到：加了 W16 组但没同步说明文件 → 说明组 FAIL
        #    → 粗断言把「巡检日志判据正确」也判成失败）。
        _log_lines = [l for l in out.split('\n')
                      if '巡检日志' in l or '巡检已启动' in l]
        _log_txt = '\n'.join(_log_lines)
        check("timer disabled → 巡检日志判据不报 FAIL",
              _log_lines and all('FAIL' not in l for l in _log_lines),
              _log_txt[:200] or out.strip()[:200])
        check("timer disabled → 报 PASS 且说明是被停用",
              any('PASS' in l and ('停用' in l or 'disabled' in l) for l in _log_lines),
              _log_txt[:200])

    # ── 3) timer enabled + 无日志 → 必须仍然 FAIL（反向保护）──
    out = run_block_with_timer_state('enabled')
    if out is None or out.startswith('__ERROR__'):
        check("timer enabled 分支可执行", False, out or 'no output')
    else:
        _log_lines = [l for l in out.split('\n') if '巡检日志' in l]
        check("timer enabled 且无日志 → 仍然 FAIL（反向保护：真故障不能放过）",
              _log_lines and all('FAIL' in l and '巡检日志未产出' in l
                                 for l in _log_lines),
              '\n'.join(_log_lines)[:200])

    # ── 4) 查不到状态 → 保守起见仍 FAIL ──
    out = run_block_with_timer_state(None)
    if out is None or out.startswith('__ERROR__'):
        check("未知状态分支可执行", False, out or 'no output')
    else:
        _log_lines = [l for l in out.split('\n') if '巡检日志' in l]
        check("查不到 timer 状态 → 仍 FAIL（未知不等于没事）",
              _log_lines and all('FAIL' in l for l in _log_lines),
              '\n'.join(_log_lines)[:200])

    # ── 5) 关键防回归：except 不能把 NameError 吞成 None ──
    check("except 分支不吞异常导致静默放行（应只捕获查询失败）",
          'except Exception' in body and 'return None' in body)

    print(f"\n{'=' * 60}")
    if FAILURES:
        print(f"❌ 失败 {len(FAILURES)}/{CHECKS} 项: {', '.join(FAILURES)}")
        return 1
    print(f"✅ 全部通过（{CHECKS} 项）")
    # 供 healthcheck.sh 【W16】组读取
    print(f"__SELF_TEST_PASSED__={CHECKS}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
