#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
【L1 经验入库器】—— 加一条经验时，把**所有**该改的地方一次改完。

**为什么需要这个脚本**（2026-10-27 20:45 实测）：
我加了 E51 之后，巡检 FAIL 从 3 直接涨到 **9**，9 个失败**全部**指向同一件事：
「新增经验只写了独立文件，没同步主库和声明」。

涉及 4 个地方，漏一个就会触发一组 FAIL：
  ① memory/L1-entries/E{n}.md 首行格式
     `### E{n}：{标题}`  +  `> 本条讲：**{关键词}**`
  ② memory/L1-experience-library.md 追加 `### E{n}：{标题}` 条目
  ③ memory/L1-experience-library.md 头部「当前条目数：N 条（E1–E{n}）」
  ④ MEMORY.md 两处声明（「N 条，E1–E{n}」和「检索自检（必须 N/N）」）

**用法**：
    python3 scripts/add_l1_entry.py --id E52 --title "标题" --keyword "关键词" \
        --file memory/L1-entries/E52.md
    # 或从已有文件自动提取标题/关键词：
    python3 scripts/add_l1_entry.py --id E52 --file memory/L1-entries/E52.md

**它做什么**：
  1. 校验/修正独立文件的首行格式
  2. 把条目追加进主库（若已在主库则替换，不重复追加）
  3. 同步主库头部声明
  4. 同步 MEMORY.md 两处声明
  5. 跑一遍 verify_l1_retrieval.py 验证

**它不会做什么**：不改正文内容。只做「格式 + 索引」的同步。
"""


import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

WS = Path("/root/.openclaw/workspace")
ENTRIES = WS / "memory/L1-entries"
MAIN_LIB = WS / "memory/L1-experience-library.md"
MEMORY = WS / "MEMORY.md"
VERIFY = WS / "scripts/verify_l1_retrieval.py"


def eid_of(n: int) -> str:
    return f"E{n}"


def peel_body(text: str, eid: str) -> tuple[str, str | None]:
    """从独立文件里剥出「正文」（不含标题行和「本条讲」行）。

    ⚠️ 2026-11-04 修复（E61）：旧实现只剥掉**标题后紧邻的那一行**「本条讲」，
    作者若写了第二行（E60 就是这样），第二行会残留进 body，
    再叠加 `sync_main_lib` 的无条件注入 → 主库出现 3 行「本条讲」。

    修法：剥完标题行后，把**所有**「本条讲」行一次性清掉（无论有几行）。

    ⚠️ 第二处修正（同日）：**关键词不能被剥掉后丢失** ——
    旧流程是「先剥 → 再组装」，剥掉的关键词没传给组装函数，
    组装时只能退回用标题 → **作者原话被标题覆盖**（E58 实测被改写）。
    → 改成返回 (body, kw)，把剥下来的关键词**传下去**。

    返回：(正文, 剥下来的第一行关键词 或 None)
    """
    # 1) 剥标题行（容忍中间任意空白）
    body = re.sub(rf"^###\s*{re.escape(eid)}[：:].*$\n+", "", text, flags=re.M)
    # 2) 剥**所有**「本条讲」行（含空行），但记住第一行内容
    #
    # ⚠️ 2026-12-30 修正（E97 连带发现）：**只认粗体形式**会漏掉手写形式。
    #   实测：独立文件里作者可能写 `> 本条讲：xxx`（**不加粗体**）
    #   → 旧正则 `^>\s*本条讲：\*\*(.+?)\*\*\s*$` 匹配不到 → 这行**残留进 body**
    #   → 再叠加 build_block 的无条件注入 → 主库出现**两行**「本条讲」。
    #   （E96 实测踩到：独立文件首行是粗体形式、第二行是手写形式 → 主库两行）
    #   → 修法：**剥**要同时覆盖两种形式；**取关键词**优先粗体（作者刻意标记的），
    #     没有粗体才退到手写形式。
    found_bold = re.findall(r"^>\s*本条讲：\*\*(.+?)\*\*\s*$", body, flags=re.M)
    found_plain = re.findall(r"^>\s*本条讲：(?!\*\*)(.+?)\s*$", body, flags=re.M)
    # 剥两种形式（粗体形式要先剥，否则手写形式的行尾会被粗体正则吃掉一部分）
    body = re.sub(r"^>\s*本条讲：\*\*.*?\*\*\s*$\n*", "", body, flags=re.M)
    body = re.sub(r"^>\s*本条讲：(?!\*\*).*?\s*$\n*", "", body, flags=re.M)
    kw = (found_bold[0].strip() if found_bold else
          (found_plain[0].strip() if found_plain else None))
    return body.strip(), kw


def build_block(eid: str, title: str, entry_body: str | None,
                keyword: str | None = None) -> str:
    """组装主库条目块 —— 保证**恰好一行**「本条讲」。

    ⚠️ 2026-11-04 修复（E61）：旧实现无条件前置 `> 本条讲：**{title}**`，
    而 body 里往往已经有一行作者的「本条讲」→ 主库变成 2~3 行。

    修法：
    1. 优先用 `keyword`（从独立文件剥下来的**作者原话**）
    2. body 里残留的「本条讲」行也剥掉（兜底，正常路径已剥干净）
    3. 一行都没拿到 → 才用标题补一行
    """
    heading = f"### {eid}：{title}"
    body = (entry_body or "").strip()
    # 兜底：剥掉 body 里可能残留的「本条讲」行
    # ⚠️ 2026-12-30：同 peel_body —— **粗体形式与手写形式都要剥**
    #   （E96 实测：手写形式残留 → 主库两行「本条讲」）
    found = re.findall(r"^>\s*本条讲：\*\*(.+?)\*\*\s*$", body, flags=re.M)
    if not found:
        found = re.findall(r"^>\s*本条讲：(?!\*\*)(.+?)\s*$", body, flags=re.M)
    body = re.sub(r"^>\s*本条讲：\*\*.*?\*\*\s*$\n*", "", body, flags=re.M)
    body = re.sub(r"^>\s*本条讲：(?!\*\*).*?\s*$\n*", "", body, flags=re.M).strip()
    kw = (keyword or "").strip() or (found[0].strip() if found else "") or title.strip()
    body = f"> 本条讲：**{kw}**\n\n{body}" if body else f"> 本条讲：**{kw}**"
    return f"{heading}\n\n{body}\n"


def extract_title_kw(text: str):
    """从正文里提取标题和关键词。优先用已有的规范格式；没有就退化到首个 H1/H2。"""
    m = re.search(r"^###\s*E\d+[：:]\s*(.+)$", text, re.M)
    title = m.group(1).strip() if m else None

    m = re.search(r"本条讲：\*\*(.+?)\*\*", text)
    kw = m.group(1).strip() if m else None

    if title is None:
        m = re.search(r"^#{1,2}\s*(?:E\d+[：:]\s*)?(.+)$", text, re.M)
        title = m.group(1).strip() if m else None

    return title, kw


def ensure_entry_file(path: Path, eid: str, title: str, kw: str) -> bool:
    """确保独立文件首行是规范格式。返回是否改动过。"""
    if not path.exists():
        print(f"❌ 文件不存在: {path}")
        return False
    text = path.read_text(encoding="utf-8")
    orig = text

    # 规范化标题行
    want_title_line = f"### {eid}：{title}"
    m = re.search(r"^#{1,3}\s*E\d+[：:].*$", text, re.M)
    if m:
        if m.group(0).strip() != want_title_line:
            text = text[:m.start()] + want_title_line + text[m.end():]
    else:
        # 没有标题行 → 在最前面加
        text = want_title_line + "\n\n" + text

    # 规范化「本条讲」行
    want_kw_line = f"> 本条讲：**{kw}**"
    m2 = re.search(r"^> 本条讲：\*\*.+?\*\*\s*$", text, re.M)
    if m2:
        if m2.group(0).strip() != want_kw_line:
            text = text[:m2.start()] + want_kw_line + text[m2.end():]
    else:
        # 插到标题行之后
        lines = text.split("\n")
        # 找到标题行位置
        idx = next((i for i, l in enumerate(lines) if l.startswith(f"### {eid}")), -1)
        insert_at = idx + 1 if idx >= 0 else 0
        lines.insert(insert_at, "")
        lines.insert(insert_at + 1, want_kw_line)
        text = "\n".join(lines)

    # ⚠️ 2026-10-29：标题行与「本条讲」行之间若有空行 → 见 main() 里的踩坑说明。
    #    统一压成「标题行紧跟本条讲行」，两行之间不空行。
    text = re.sub(rf"(^###\s*{re.escape(eid)}[：:].*$)\n+(^> 本条讲：\*\*.+?\*\*\s*$)",
                  r"\1\n\2", text, flags=re.M)

    if text != orig:
        path.write_text(text, encoding="utf-8")
        return True
    return False


def sync_main_lib(eid: str, title: str, entry_body: str | None,
                  keyword: str | None = None) -> bool:
    """把条目同步进主库 + 更新头部声明。"""
    if not MAIN_LIB.exists():
        print(f"❌ 主库不存在: {MAIN_LIB}")
        return False
    text = MAIN_LIB.read_text(encoding="utf-8")
    orig = text

    heading = f"### {eid}：{title}"
    # ⚠️ 2026-11-04（E61）：改用 build_block —— 保证恰好一行「本条讲」，
    #    并把作者原话关键词传下去（不被标题覆盖）
    block = build_block(eid, title, entry_body, keyword)

    # 若主库已有该条目 → 替换；否则追加
    pat = re.compile(rf"^###\s*{re.escape(eid)}[：:].*?(?=^###\s*E\d+[：:]|\Z)",
                     re.M | re.S)
    if pat.search(text):
        text = pat.sub(block + "\n", text, count=1)
    else:
        text = text.rstrip() + "\n\n" + block

    # 更新头部声明「当前条目数：N 条（E1–E{max}）」
    n_files = len(list(ENTRIES.glob("E*.md")))
    max_e = max((int(p.stem[1:]) for p in ENTRIES.glob("E*.md")), default=0)
    text = re.sub(r"当前条目数\*\*[：:]\s*\d+\s*条[（(]E1[–\-]E\d+[）)]",
                  f"当前条目数**：{n_files} 条（E1–E{max_e}）", text)

    # 更新头部「检索自检」行 → 必须 N/N 可被检索
    # ⚠️ 2026-11-26 加（E89）：这一行**原来从来没被脚本同步过** ——
    #   实测 11-25 手工加 E88 后，主库「当前条目数」=88，
    #   但主库这行还写着 77/77（更早的历史遗留），MEMORY.md 两处还写着 87。
    #   → 一条经验入库要改的计数是 **4 处**，不是 3 处。
    #   → 少同步一处，那处就会静默烂掉（没有任何断言覆盖它）。
    # ⚠️ 正则要跨过中间的 `code` 反引号：
    #   实际行是「**检索自检**：`python3 scripts/verify_l1_retrieval.py` → 必须 89/89 可被检索」
    #   所以不能用 [^`] 排除反引号，要用「不跨行」+ 允许任意字符。
    text = re.sub(r"(检索自检[^\n]*?必须\s*)\d+/\d+",
                  rf"\g<1>{n_files}/{n_files}", text)

    if text != orig:
        MAIN_LIB.write_text(text, encoding="utf-8")
        return True
    return False


def sync_memory(n_files: int, max_e: int) -> bool:
    """同步 MEMORY.md 的两处声明。"""
    if not MEMORY.exists():
        return False
    text = MEMORY.read_text(encoding="utf-8")
    orig = text
    text = re.sub(r"[（(]\d+\s*条[，,]E1[–\-]E\d+[）)]",
                  f"（{n_files} 条，E1–E{max_e}）", text)
    text = re.sub(r"检索自检[（(]必须\s*\d+/\d+[）)]",
                  f"检索自检（必须 {n_files}/{n_files}）", text)
    if text != orig:
        MEMORY.write_text(text, encoding="utf-8")
        return True
    return False


def main():
    ap = argparse.ArgumentParser(description="L1 经验入库器（自动同步索引）")
    ap.add_argument("--id", required=True, help="条目编号，如 E52")
    ap.add_argument("--title", help="标题（不给则从文件提取）")
    ap.add_argument("--keyword", help="首行关键词（不给则从文件提取）")
    ap.add_argument("--file", help="独立文件路径")
    ap.add_argument("--no-verify", action="store_true", help="跳过验证")
    args = ap.parse_args()

    eid = args.id.upper()
    n = int(eid[1:])
    path = Path(args.file) if args.file else ENTRIES / f"{eid}.md"
    if not path.is_absolute():
        path = WS / path

    if not path.exists():
        print(f"❌ 找不到独立文件: {path}")
        sys.exit(1)

    text = path.read_text(encoding="utf-8")
    f_title, f_kw = extract_title_kw(text)
    title = args.title or f_title
    kw = args.keyword or f_kw
    if not title:
        print("❌ 无法确定标题：请用 --title 指定")
        sys.exit(1)
    if not kw:
        # 用标题做关键词（必须和标题略有区分度才能检索到）
        kw = title

    print(f"【L1 入库】{eid}")
    print(f"  标题: {title}")
    print(f"  关键词: {kw}")
    print(f"  文件: {path}")

    changed = []
    if ensure_entry_file(path, eid, title, kw):
        changed.append("独立文件首行")

    # 正文（去掉首行格式部分，作为主库条目正文）
    # ⚠️ 2026-10-29 实测踩坑：标题行与「本条讲」行之间**可能有空行**。
    #    原正则要求两者相邻（\n? 只容 0-1 个换行 + 无空行）→ 匹配失败 →
    #    **标题行残留在 body 里** → 主库出现嵌套 `### E<n>：` →
    #    下次 sync 的替换正则按「下一个 E\d+ 标题」截断 → **一条变三条**。
    #    修法：显式允许任意空白；并额外校验 body 里不应再出现同级标题。
    # ⚠️ 2026-11-04（E61）：改用 peel_body —— 剥掉**所有**「本条讲」行，
    #    不再只剥标题后紧邻的那一行（E60 主库因此出现 3 行）。
    body, kw = peel_body(text, eid)
    if re.search(rf"^###\s*E\d+[：:]", body, re.M):
        print(f"❌ 正文里仍残留条目标题行，终止（避免主库产生重复条目）")
        sys.exit(1)
    if sync_main_lib(eid, title, body, kw):
        changed.append("主库条目 + 头部声明")

    n_files = len(list(ENTRIES.glob("E*.md")))
    max_e = max((int(p.stem[1:]) for p in ENTRIES.glob("E*.md")), default=0)
    if sync_memory(n_files, max_e):
        changed.append("MEMORY.md 声明")

    if changed:
        print(f"  ✅ 已同步: {', '.join(changed)}")
    else:
        print("  ℹ️  无需改动（已是最新）")

    if not args.no_verify:
        print("\n【验证】跑 verify_l1_retrieval.py …")
        env = dict(os.environ)
        env["OPENCLAW_LOG_LEVEL"] = "warn"
        r = subprocess.run([sys.executable, str(VERIFY)],
                           capture_output=True, text=True, env=env, timeout=300)
        for line in (r.stdout or "").splitlines():
            if "结果:" in line or "FAIL" in line:
                print("  " + line.strip())
        if r.returncode != 0:
            print(f"  ⚠️  验证未通过（退出码 {r.returncode}）")
            sys.exit(r.returncode)
        print("  ✅ 验证通过")


if __name__ == "__main__":
    main()
