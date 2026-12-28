# TOOLS.md - Local Notes

Skills define _how_ tools work. This file is for _your_ specifics — the stuff that's unique to your setup.

## What Goes Here

Things like:

- Camera names and locations
- SSH hosts and aliases
- Preferred voices for TTS
- Speaker/room names
- Device nicknames
- Anything environment-specific

## Examples

```markdown
### Cameras

- living-room → Main area, 180° wide angle
- front-door → Entrance, motion-triggered

### SSH

- home-server → 192.168.1.100, user: admin

### TTS

- Preferred voice: "Nova" (warm, slightly British)
- Default speaker: Kitchen HomePod
```

## Why Separate?

Skills are shared. Your setup is yours. Keeping them apart means you can update skills without losing your notes, and share skills without leaking your infrastructure.

---

Add whatever helps you do your job. This is your cheat sheet.

---

## 🔐 Git 推送排障速查（2026-10-26 实测补充）

### 三个高频坑

| 症状 | 真实原因 | 解法 |
|------|---------|------|
| "用了 SSH 但还是 443 超时" | 全局 `url.https://github.com/.insteadof` 把 SSH 重写回 HTTPS | `git config --global --unset-all 'url.https://github.com/.insteadof'`（**必须用完整 key**，含斜杠的 section 名 `--unset-all` 无效） |
| push 成功但远端没变 | 推了 `main` 而远端是 `master` | `git ls-remote origin` 先确认分支名 |
| `secret scanning` 拦截，提示某 commit | 密钥在**历史 commit 的 tree** 里，后续 `git rm --cached` 无效 | 必须 rebase 重写该 commit |

### 清除历史密钥的标准流程
```bash
cp GIT_CREDENTIALS.md /root/.openclaw/xxx.local.md && chmod 600 /root/.openclaw/xxx.local.md
echo "GIT_CREDENTIALS.md" >> .gitignore
git rm --cached GIT_CREDENTIALS.md
# 重写引入密钥的那个 commit
git rebase --onto <bad_commit>^ <bad_commit> master
# 冲突逐个处理
git checkout --theirs <file> && git add <file> && git -c core.editor=true rebase --continue
# 验证历史已干净
for c in $(git rev-list origin/master..HEAD); do
  git show $c:GIT_CREDENTIALS.md >/dev/null 2>&1 && echo "STILL PRESENT: $c"
done
```

### 建议：Git 远端统一用 SSH
```bash
git remote set-url origin git@github.com:nqge/<repo>.git
git ls-remote origin   # 验证
```

### 经验法则
> 「Everything up-to-date」有时出现在 push 断连之后，是**误导性输出**——以 `git rev-list --count origin/master..HEAD` 为准。

---

## 🔍 检索验证的两个坑（2026-11-05 实测，E62 入库时踩到）

### 坑 1：`memory_batch_search.mjs` 的结果**会缓存**

索引重建后它仍返回**旧结果**（分数与上次一模一样 → 极易误判成「索引没生效」）。

→ **验证检索一律用 `openclaw memory search "<query>" --json` 直查**，
别拿批量脚本的输出当准。（批量脚本的价值是「一次启动跑完所有查询」，
不是「结果永远新鲜」。）

### 坑 2：`openclaw memory index --force` **会复用 embedding cache**

改了文件内容但缓存没清 → **新旧内容混排**，检索结果完全不对
（实测 E62 一度搜不到任何相关文件，top6 全是无关的老文件）。

```bash
python3 -c "import sqlite3; db=sqlite3.connect('/root/.openclaw/memory/main.sqlite'); db.execute('DELETE FROM embedding_cache'); db.commit()"
openclaw memory index --force
```

### 坑 3：**代理把密钥缓存到进程结束** → 轮换后记忆检索全线失效（2026-12-28 实测）

**症状**：`Embeddings: unavailable` · `嵌入上游异常（HTTP 502）invalid api key` · 索引 140/141
**真相**：`tools/minimax_embed_proxy.mjs` 原来在**启动时** `const API_KEY = loadApiKey()`
读一次并永久缓存 → key 在 **12-19** 轮换后，配置是新的、进程还拿着旧的 → 一直报 `invalid api key`。
**更阴的是** `/health` 仍返回 `{"ok":true}` —— 只验证**进程活着**，不验证**上游还能用** → 监控给假象。

**排查判别式（一句话分清「凭证坏」vs「进程旧」）**：
> **用配置里的 key 直连上游** → 能成功 = 凭证没问题 = **问题在中间层读的是旧值**。
> 直连失败才是凭证问题（充值/换 key）。

**修复**：改成每次请求重读（`currentApiKey()`）→ key 轮换自动生效，**不用重启代理**。
**验收必须测「不重启能不能跟随」**（只测「重启后能用」证明不了修复，旧代码也满足）。

### 坑 4：认证失败被伪装成「额度耗尽」→ 修复方向完全错（2026-12-28 实测）

`quota_preflight.py` 原来把上游 `1004 login fail` 拼成「**额度不足**：{code} {msg}」
→ 闸门 `_classify_reason` 看到「额度」二字 → 归类 `reason=quota`
→ **9 天的跳过全被报成「额度耗尽、该充值」**，真实原因是「密钥失效，重启代理」。

→ **认证/密钥类判定必须排在「额度」判定之前**（顺序错了，含「额度」二字的认证错误会被抢走）。
→ 现在的归类：`auth_failed` / `quota` / `rate_limited` / `upstream_busy` / `unknown`。

### 附带 3：单测里**依赖真实目录的断言不能用固定基准日**（2026-12-28 实测）

`check_pending_aging.py --self-test` 和 `test_pending_aging.py` **各有一份**判据单测，
都用**硬编码 `2026-11-24`** 去解析**真实日志目录**：
- 当时日志最新只到 11-24 → `d < 2026-11-24` 恰好成立 → 绿
- 日志目录随时间前进（12 月起全 >= 12-01）→ 恒假 → **永远红，而判据本身完全正常**

→ 改成锚定目录自身（`datetime.date.today()`）。
→ 两条教训：**① 依赖真实目录的断言不能用固定基准日** ② **抄版判据会悄悄漂移**
（TOOLS.md 早就警告过，这次真踩到了 —— 巡检调的是 `test_pending_aging.py`，
而我只修了 `check_pending_aging.py --self-test`，两边都要修）。

### 附带：条目写完要在**两种措辞**下都能排进前列

`verify_l1_retrieval.py` 会用「首行关键词」**和**「标题」各查一次，任一命中即通过。
但**要排第 1**，得让**独立文件**赢过主库里的同一段文字 —— 办法：
- 首行关键词**和标题用同一套措辞**（实测：措辞不一致时独立文件被主库压下去）
- 独立文件第一块要**紧**（标题 + 关键词 + 核心断言，别塞长叙事）——
  主库那块往往从关键词行**中间**被切开，反而成了更紧的匹配

### 附带 2：首行关键词里**别用破折号 `——`**（2026-11-11 实测，E70 入库踩坑）

E70 首轮入库**验证不通过**（「前 6 条里搜不到自己」）。三轮定位后发现
**不是内容差，是措辞差**：

| 写法 | 结果 |
|---|---|
| `巡检报的 FAIL 是快照不是状态 —— 复跑一次再动手修` | ❌ 搜不到自己（`FAIL`/`状态` 是全库高频词，被 E52/E53/E68 稀释） |
| `复跑一次再动手修 —— 巡检 FAIL 是快照不是状态` | ❌ 仍搜不到（**破折号把一个语义单元切成两半**，后半截成了稀释项） |
| `复跑一次再动手修，巡检 FAIL 是快照不是状态` | ✅ **排第 1**（0.894，第二名 0.637） |

→ **破折号对人是连接词，对检索是分隔符** ——
它让后半段被当成独立的语义单元，反而稀释了整体匹配。
**首行关键词要用标点把它写成**一个**连续语义单元**（逗号/顿号都行，别用 `——`）。

→ 另：**关键词要「高区分度词打头」**。E70 用「复跑一次再动手修」开头时排第 1，
用「巡检报的 FAIL 是快照不是状态」开头时被一堆高频词淹没。

---

_最后更新: 2026-11-11 10:48_
_维护者: 小红🌸_

---

---

## ⏱️ 等长任务：poll 会「等满」，别一次等太久（2026-10-27 实测）

> 这条规则在**每个会话**都会加载（TOOLS.md 是全局注入的），
> 而 cron 指令里的提醒**只在那几个任务里**生效 —— 2026-10-27 09:00
> 的 `daily-learning` 就是「指令里写了、但没照做」（用了 4 次 120s 的 poll）。

### 现象

`process(action='poll', timeout=120000)` 会**阻塞满整个 timeout**，
哪怕进程早就结束了：

```
CALL 01:37:25 (timeout 120000) → CALL 01:40:49   = 120.0s
CALL 01:40:49 (timeout 120000) → CALL 01:44:48   = 120.0s
CALL 01:44:48 (timeout 150000) → CALL 01:47:25   = 150.0s
```

4 次这样的 poll ≈ 540 秒 → **必然撞上 cron 任务的 timeout**，
即使被等的那个脚本只要 **0.18 秒**。

### 规则

| 场景 | 做法 |
|---|---|
| 跑命令 | `exec(command, yieldMs=10000)` → 转后台 → 再 poll |
| 等后台进程 | `process(action='poll', timeout=10000)` —— **每次最多 10~15 秒** |
| 超过 2 分钟的任务 | `sessions_spawn(runtime='subagent')` —— 推送式完成，不用轮询 |

> **2026-10-27 12:00 更新（E48）**：这条规则之前是「说明」不是「约束」，
> 而且**监控它的那条断言自己有盲区** ——
> 【V】组只统计「认得出任务标记」的会话，
> **普通心跳会话（就是本条规则的适用场景）完全不计入**。
> 现已修复：**任何会话**的长 poll 都会被计入并报出，
> 且报告里带「最后一次违规时间」，用来区分**还在犯** vs **已经停了**。
>
> **2026-10-27 13:40 更新（E49）**：报告里还会按「**规则是否可见**」拆分：
> 🔴 看得到规则却违规 = 真问题 · ⚪ 规则生效前启动 / ⚪ 隔离 cron 会话 = 不算你的账
>
> **⚠️ 关键机制（实测）**：
> - **main 会话**能拿到 TOOLS.md（注入上下文）
> - **isolated cron 会话拿不到** —— 它只能看到**它自己的 cron 指令**
>   → 想让规则到达某个 cron 任务，**必须写进那个 cron 的指令**
> - 规则写入**之前**启动的会话，上下文里**不可能有**它
>
> → 也就是说：**你违规了，巡检会看见你**（不只是看见 cron 任务）。
> 单测：`python3 scripts/test_v_poll_assertion.py`（13 用例，判据真身）
> 解析器自检：`python3 scripts/test_healthcheck_parsers.py`（10 项）

### 判断标准

**先量脚本耗时**：`time bash xxx.sh`
- 脚本 1 秒内跑完，而 job 却超时 → 那是**等法**的问题，不是任务的问题
- 手动测出的耗时是定时任务耗时的**下界**，不是估计值
  （2026-10-27 实测：手动 102s / 真实 cron 298s，差近 3 倍）

### 实测数据（本机 2 核）

| 方式 | 数量 | 耗时 |
|---|---|---|
| 串行 `openclaw memory search` | 1 个 | 6.6s |
| 8 并发 | 8 个 | 55s（**零加速**） |
| 8 并发 | 18 个 | **6m18s**（比串行慢 3 倍） |

→ 瓶颈是 **Node 进程启动（CPU 密集）**，不是查询。
**2 核机器上并发只会更慢**，要减量就减查询次数，别加线程。

---

## 🧠 记忆检索（memorySearch）— 2026-10-26 打通

### 架构
```
OpenClaw memorySearch (provider=openai)
   ↓ POST {baseUrl}/embeddings  {model, input[]}
tools/minimax_embed_proxy.mjs  ← 协议翻译 (127.0.0.1:8799, systemd user service)
   ↓ POST https://api.minimaxi.com/v1/embeddings  {model, texts[], type:"db"}
MiniMax embo-01  → {vectors: number[][]}  1536 维
   ↓ 翻译回 OpenAI 格式 {data:[{embedding}]}
OpenClaw 向量库 (sqlite-vec)
```

### 运维
```bash
systemctl --user status openclaw-embed-proxy.service   # 代理状态
journalctl --user -u openclaw-embed-proxy.service -f    # 实时日志
curl -s http://127.0.0.1:8799/health                     # 健康检查
openclaw memory status --deep                           # 索引状态
openclaw memory index --force                           # 重建索引
```

### ⚠️ 三个必须记住的坑

1. **MiniMax `type` 是向量空间开关**（不是标签）
   `db` 与 `query` 是两个不同空间，同一文本跨空间余弦仅 **0.74**。
   索引与检索必须用**同一个 type**，否则排序被系统性稀释（0.869 → 0.814）。
   → 代理里统一写死 `type: "db"`。

2. **改 embedding 参数后必须清缓存**
   `openclaw memory index --force` 会**复用 embedding cache**，不清缓存就等于没重建。
   ```bash
   python3 -c "import sqlite3; db=sqlite3.connect('/root/.openclaw/memory/main.sqlite'); db.execute('DELETE FROM embedding_cache'); db.commit()"
   ```

3. **memorySearch 会递归索引 `memory/` 的所有子目录**（实测确认）
   → 原始数据 dump 必须放到 `memory/` **外面**。
   茶馆摘要因此改写到 `teahouse-raw/`。

### 当前调参（MiniMax 尺度，非 OpenAI 默认值）
```json5
agents.defaults.memorySearch = {
  provider: "openai", model: "embo-01",
  remote: { baseUrl: "http://127.0.0.1:8799/v1/", apiKey: "local-proxy" },
  fallback: "none",
  query: { minScore: 0.08, maxResults: 6,
           hybrid: { enabled: true, vectorWeight: 0.75, textWeight: 0.25 } },
  chunking: { tokens: 200, overlap: 40 }
}
```
- `minScore=0.08` 不是拍脑袋 —— 按正/负样本分数分布标定，保留 8/8 正样本
- `chunking.tokens=200`（默认 400）实测最优；一个 chunk 混两个主题会把向量平均掉
- 上游 `buildFtsQuery` 用 **AND 拼接带引号短语** → 多词中文查询 BM25 直接 0 命中
  → 检索几乎全靠向量，这也解释了为什么 minScore 要调得这么低

---

## 🩺 全链路健康巡检（2026-10-26 新增）

```bash
bash scripts/healthcheck.sh          # 手动跑，退出码 0=全通过
```
cron `healthcheck` 每日 07:00 自动跑（isolated / no-deliver）。

**为什么有它**：2026-10-26 一天发现三个「status=ok 但功能是死的」——
记忆检索（enabled 但 Embeddings unavailable，从 3 月起就是死的）、
飞书投递（cron 正常但从未送达）、学习笔记（任务不报错但周频让 4/8 天根本不触发）。
**状态字段描述的是「任务跑完了」，不是「用户得到了结果」。**

**四组断言**：
| 组 | 查什么 | 抓什么问题 |
|---|---|---|
| A | 飞书 / GitHub / 嵌入代理 | 外部依赖挂了但没人知道 |
| B | gateway / embed-proxy systemd 状态 + 开机自启 | 服务掉了 |
| C | Embeddings ready / 索引完整 / Dirty=no | 记忆检索失效、索引滞后 |
| D | announce 型 cron 必须 delivered=True | 投递静默失败 |

**踩过的坑**：
- `Embeddings:` 字段**只在 `openclaw memory status --deep` 出现**，不加 `--deep` 读不到
- 判定逻辑要**单独单测** —— 第一版跑出 PASS=18，但里面藏着一个"永远抓不到故障"的分支
- 直接改 `cron/jobs.json` **测不出故障** —— CLI 读的是 gateway 内存态，不是文件


---

## 📌 更正记录机制（2026-10-26 新增）

> **没查就下结论的错误，会在下一个会话里被当成事实继承。**

今天 11:15 我在选项单和 memory 里写了「agentTurn 型 cron 默认 timeout 是 30s」，
11:20 查源码才发现是 **360s**（30s 是 `apply.runtime` 搜索/ACP 路径的值）。
如果只改聊天不改文件，下个会话检索到这条记忆会**当成已验证事实**继续用。

**规矩**：
1. 发现旧结论错了 → **先写进 `memory/YYYY-MM-DD.md` 顶部「更正记录」区**，再改代码
2. 记忆文件开头保留更正区（哪怕当天写的，也放最前面）
3. 涉及「默认值 / 协议 / 常量」的结论，**必须查源码或实测**，不能凭印象
4. 选项单里的风险描述同样要复核 —— 今天 PAT 那条就是靠实测 scope 才发现风险等级错了

**自查触发点**：每次改完配置/参数后，回头核一遍「我之前基于什么假设做的这个改动」。


---

## 📉 日志降噪（2026-10-26 实测）

`/tmp/openclaw/openclaw-YYYY-MM-DD.log` 一天能到 26M+，**大头是插件注册噪音**
（`feishu_xxx: Registered ... tool`，INFO 级）。

### ⚠️ 噪音来源：是 **agent session 启动**，不是 CLI 调用

> 2026-10-26 21:35 复核更正（此前记为「每次 CLI 调用都会重新注册全部插件」——
> **实测不成立**）：

| 动作 | 产生的 Registered 行数 |
|---|---|
| `openclaw cron list` × 5 | **0 行** |
| 一次 agent session 启动 | **16 行/簇**（同一秒内成簇出现） |

**所以噪音的真实来源是「agent session 启动」**，每个新 session 拉起时
重新注册全部插件并打 6+ 行。**降噪必须作用在拉起 session 的进程环境上**
（gateway 单元的 `Environment=`），而不是指望 CLI 调用时不打。

### 降噪旋钮实测（裸环境，3 次 CLI 调用）

| 旋钮 | 字节/3 次 | 结论 |
|---|---|---|
| 默认 | 60630 | 基线 |
| `--log-level warn`（CLI flag） | **0** | ✅ **有效**（此前记「无效」是不准确的） |
| `OPENCLAW_LOG_LEVEL=warn`（环境变量） | 0 | ✅ **有效** |

> 环境变量的价值不在于「比 flag 强」，而在于**它能作用于非 CLI 的进程**
> —— 也就是 agent session 启动、systemd 单元这些真正产生噪音的地方。
> flag 只在显式带 flag 的那一次调用里有效。

### ⚠️ 绝对不能改 `openclaw.json` 的 `logging` 段

那是 `Maximum call stack size` 的元凶：
`loadConfig` → `readLoggingConfig` → `resolveSettings` → `getLogger` → `loadConfig` 无限递归。
2026-10-26 当天因此产生 **342 次** `Failed to read config` 报错。

**只用环境变量。** 已配好的位置：
- `openclaw-gateway.service` / `openclaw-quick-health.service`（systemd `Environment=`）
- `scripts/healthcheck.sh` 顶部 `export`
- `scripts/check_cron_delivery.py` / `scripts/quick_health.py` 的 `subprocess` env

### 顺带记的日志坑

- **OpenClaw 日志轮转按大小不按天** → 同一槽位跨天追加 → `mtime` 判龄永远失效，
  唯一可靠信号是**文件名里的槽位日期**。详见 `scripts/log_cleanup.sh` 头部注释。
- **当前活跃槽位永不删/压缩**，只做超限截断（>50MB 保留最后 2000 行）。
  26M < 50MB → 当天不会被处理，会一直涨。
- **查日志大小时先按来源分类统计**（`{"subsystem":...}` / 消息归一化 + 计数），
  不要凭印象猜谁在刷屏。
- 查 systemd 日志**别只按 unit 名过滤** —— 实例化 unit 名（`xxx@yyy.service`）
  会导致 `journalctl -u` 返回 No entries，明明发生了却查不到。**全量 grep 才准**。

---

## ⚠️ heredoc 里的 `>` 会被 shell 当成重定向（2026-10-27 实测）

**现象**：往 `memory/2026-10-27.md` 追加内容时，正文里有 `> 本条讲：**关键词**`
→ shell 把 `>` 当重定向 → **在当前目录生成了一个空文件** `本条讲：**关键词**`
→ 而且它被 `git add -A` 一起提交了。

**根因**：heredoc（`<< 'EOF'`）只能防**变量展开**，**防不住 shell 元字符被解析** ——
除非那些字符出现在 heredoc **正文**里被当命令读。
实际上问题在于我在**同一条命令**里先跑了 `cat >> file << 'EOF' ... EOF`，
而 `>` 出现在 heredoc 的**内容**中；某些 shell/上下文下会被二次解析。

**✅ 安全做法**：
1. **正文里避免裸 `>`** —— 写成 `本条讲：**关键词**`（去掉行首 `>`）
2. 或者**用 Python 写文件**，不用 heredoc：
   ```bash
   python3 - << 'PY'
   from pathlib import Path
   Path('/root/.openclaw/workspace/memory/xxx.md').open('a').write("...\n")
   PY
   ```
3. 或者**写完立刻检查**：`git status --short` + `ls`

**检测**：【K】工作区根目录整洁度组会抓（用 `os.listdir`，不依赖 git 跟踪状态）
→ 实测注入验证：❌ FAIL 根目录有多余文件「本条讲：**关键词**」(0 字节)


---

## 🧪 造测试数据：时间戳要用**绝对值**，别靠相对 offset（2026-10-28 实测）

**现象**：写「规则生效前启动的会话」这个用例时，明明逻辑对，断言却一直挂：

```
❌ 规则生效前启动的会话 → 不算「无视规则」
   实际: {'long_total': 0, 'poll_total': 0, ...}   ← 期望 pre_rule=1
```

**根因**：用例用 `mk_session(..., polls=[(180000, 1)], when_iso=pre_iso)`，
offset=1 秒 → poll 时间戳 = **会话启动 +1 秒**。
而规则写入时间（commit 6d11015，2026-10-27 09:57）到跑测试那天已经 **21 小时**，
远超【V】的 **12 小时窗口** → poll 落在窗口外 → 计数直接为 0。

**更深一层**：这类用例用「相对 offset」**结构上就造不出来** ——
- offset 太小 → poll 在窗口外
- offset 大到把 poll 推进窗口 → 会话启动时间也跟着推后 → **前提被破坏**
  （它不再早于规则写入时间，测的又是另一件事）

**✅ 正确做法**：给造数据的 helper 加**绝对时间戳**入口
```python
def mk_session_abs(d, name, polls, when_iso, ..., abs_polls=None):
    # abs_polls = [(timeout_ms, abs_epoch_seconds), ...]
```
然后：会话启动时间 = 规则写入时间 − 5 分钟（保住前提），
poll 时间戳 = `now − 60`（保住「在窗口内」）。**两个前提分别独立控制。**

**教训（比这个 bug 本身更值钱）**：
> **一个断言「看着在测 A、实际测的是 B」的失败，先怀疑测试数据本身。**
> 单测失败时先问：**是判据坏了，还是我造的数据没真正进入被测路径？**
> 「返回 0」通常意味着**根本没走到判据**，而不是判据算错。

**配套**：`scripts/test_v_poll_assertion.py` 是从 `healthcheck.sh` 的 PY9 块里
**抽真身**来测的（不抄一份判据）—— 抄版判据会和真版悄悄漂移，
2026-10-27 就因此踩过：抄版写 `if not job: job = ...`，真版改成了两行写法。
