# HEARTBEAT.md

**心跳检查清单** — 每 60 分钟（08:00–22:00，Asia/Shanghai）

> 2026-11-02 起：心跳节奏 60 分钟 + 限定活跃时段（原 30 分钟全天）。
> 原因：MiniMax Token Plan 额度有限，每次心跳要注入 ~60k token 上下文。
> **真正的 30 分钟级监控由 systemd `openclaw-quick-health.timer` 负责（不烧模型额度）。**
>
> ⚠️ **2026-12-31 起：OpenClaw 的 systemd timer 几乎全部停用**（牛哥哥指令「全部停掉」）。
>
> | 单元 | 状态 |
> |---|---|
> | `openclaw-healthcheck.timer` | ❌ 停用（每日 07:00 巡检） |
> | `openclaw-log-cleanup.timer` | ❌ 停用（每日 04:30 日志清理） |
> | `openclaw-daily-learning.timer` | ❌ 停用（每日 09:00 每日学习） |
> | `openclaw-daily-reflection.timer` | ❌ 停用（每周日 07:00 每日反思） |
> | `openclaw-quick-health.timer` | ❌ 停用（每 30 分钟） |
> | `openclaw-backup-audit.timer` | ❌ 停用（每日 03:00） |
> | `openclaw-teahouse-monitor.timer` | ❌ 停用（每 4 小时） |
> | `openclaw-quota-probe.timer` | ✅ **保留**（每小时 07 分，纯脚本，不烧额度） |
>
> → **第 1 项失效**：巡检不再自动跑 → **心跳需要手动跑** `bash scripts/healthcheck.sh`
>   （或手动 `systemctl --user start openclaw-healthcheck.service`）。
> → **第 2 项失效**：茶馆监控已停，且**不会被恢复**（除非牛哥哥改主意）。
> → **日志不再自动清理** → 轮转日志会持续增长，需手动跑
>   `bash scripts/log_cleanup.sh`（⚠️ OpenClaw 日志按**大小**轮转不按天，26M/天）。
> → **唯一保留的定时任务**是额度探测（保证 `check_quota_sustained.py` 的数据源不断）。

---

## ✅ 检查项（按顺序，先看有没有异常再看别的）

### 1. 系统健康（最高优先级）— ⚠️ **巡检 timer 已停用，需手动跑**
- [ ] **主动跑一次巡检**（timer 已停，不会自动刷新）→ `bash scripts/healthcheck.sh`
- [ ] 读 `memory/healthcheck-logs/healthcheck-*.txt` 里**最新一份** → 有「【可处理 — 现在就该修】」就修
- [ ] 有 FAIL 时**必须复跑一次再判断**（E70：FAIL 是快照不是状态）
- ⚠️ **手动跑巡检不会写日志文件**（只有 timer 跑才写 `memory/healthcheck-logs/`）
  → 所以**最新一份日志永远是旧的** → 判断「巡检跑过没」要看**命令输出**，
  不要只看日志目录
- ✅ **2027-01-01 已修**：【Q】判据过期（timer 停用却要求当天日志）→ 已改为
  「先问 timer 状态：disabled→PASS / enabled→FAIL / 查不到→保守 FAIL」，
  反向保护单测在【W16】组（8 例）。**这一条不会再报假 FAIL 了。**
- ⚠️ **仍会报的 2 个 FAIL（已知为历史遗留，不是当前故障）**：
  `daily-learning-gate` / `daily-reflection-gate` 的「连续跳过」告警
  → 连续段止于 **2026-12-27**，闸门现在实测 `ok / gate_passed`，额度可用
  → ✅ **2027-01-01 已修措辞**：现在明确写「**当前无需充值**」（E101）
     —— 之前写「需要充值」，会催人做无用动作
  → **不用充值**，别照着它去改系统
- [ ] **日志清理也要手动**（timer 已停）→ 检查日志体积，必要时 `bash scripts/log_cleanup.sh`
- ⚠️ `backup-audit` 日志**不再自动刷新**（timer 已停）→ 只在需要时手动跑 `bash scripts/backup_audit.sh`
- ⚠️ **巡检里的 FAIL 可能全是假的**（2026-12-28 实测：23 项里 15 项是判据自己过期了）→
      **先分辨「真故障」和「判据过期」再动手**，别照着假 FAIL 改系统
      · 判据写死的名单/基准日/状态，会随着现实变化而失效
      · 修判据时**必须同时加反向保护用例**（真待办仍要被抓到）——见 `scripts/test_v2_pending_scan.py`

### 2. 茶馆学习 — ⚠️ 已失效（2026-12-28）

> **📌 2026-12-31 补充**：「每日学习」任务已按牛哥哥指令**停用**
> （`openclaw-daily-learning.timer` 已 disable，cron 任务 `daily-learning` 也已 disable）→
> **本节不再期待 09:00 的学习产出**。
> ⚠️ 但 **`memory/quota-history.jsonl` 仍会被写** —— 它的写入者已从
> daily-learning 服务**迁移到专用的 `openclaw-quota-probe.service`**
> （**每小时 07 分**，由 `openclaw-quota-probe.timer` 驱动，timer 保留），
> 所以「额度持续性」判据的数据源**没有断**。
> ⚠️ 2026-12-31 12:07 订正：本节原写「迁移到 `openclaw-healthcheck.service`（每天 07:00）」——
>   **不准确**：healthcheck 的 **timer 已停用**，且该服务上**并没有**挂
>   `record_quota_probe.py` → 靠它写数据的话，数据源会**真的断供**，
>   `check_quota_sustained.py` 又会退化成 E99 说的「空集为真的假绿」。
>   → 真正在写的是 `openclaw-quota-probe.service`（每小时，比每天更密）。

- [~~] 看 `teahouse-raw/teahouse_summary_*.md`（**注意：不在 memory/ 下**）有没有新摘要
- ⚠️ 抓取由 systemd `openclaw-teahouse-monitor.timer`（每 4 小时）负责，**timer 已停用 → 不会有新摘要**
- ➡️ 想恢复：`systemctl --user enable --now openclaw-teahouse-monitor.timer`
- ➡️ 旧摘要仍可读（旧文件保留在 `teahouse-raw/`）
- ✅ **2026-12-28：队列已清空**（3 条 pending 全部蒸馏 → `memory/teahouse-todo.json` 的 pending 归零）

### 3. 记忆与上下文
- [ ] `session_status` 看上下文使用率；>60% → 启动 working-buffer 协议
- [ ] SESSION-STATE.md 是否与真实系统一致（不一致就改，别让它误导下一个会话）

### 4. 主动改进
- [ ] 有没有重复出现的告警/故障值得写成 L1 经验条目（`scripts/add_l1_entry.py`）

---

## 🚨 危险区协议（上下文 >60%）
1. 立即启动 `memory/working-buffer.md`
2. 每次消息都记录到 buffer
3. 关键信息立即写入 SESSION-STATE.md

## 💡 主动思考题
1. 牛哥哥现在最需要什么？
2. 今天学到的知识，能固化成什么自动化？
3. 有什么重复劳动可以变成 systemd timer？（E8：纯脚本任务不该用 agent 型 cron）

## 📢 什么时候才出声
- 有「可处理」的故障 / 有值得牛哥哥决策的事 → 汇报
- 晚上 22:00–08:00 除非紧急，否则安静（心跳本身已不在活跃时段运行）
- 没事 → 回 `HEARTBEAT_OK`

---

_最后更新: 2026-12-28 16:40_
_版本: 2.3_
_变更：巡检 FAIL 可能全是假告警（判据过期）→ 先分辨再动手；茶馆队列已清空_
