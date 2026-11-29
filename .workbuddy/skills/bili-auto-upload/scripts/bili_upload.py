#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
arXiv 日报视频 → bilibili 自动投稿工具

设计原则
  1. 默认安全：upload / comment 默认 dry-run，只有显式 --exec 才产生对外副作用。
  2. 不伪造成功：verify 读不到稿件就如实报「未核实」，绝不把「没报错」当成「已发布」。
  3. cookie 绝不入库：启动即校验 .secrets/ 不在 git 版本控制内。
  4. 字段硬限制在生成侧就校验（title 80 / desc 250 / tag 200），不让 B站来报错。

子命令
  check    环境体检（biliup / ffmpeg / cookie / 产物）
  meta     生成投稿元数据 → output/bili_meta_<issue>.json
  cover    抽封面 → output/bili_cover_<issue>.jpg
  upload   投稿（默认 dry-run，--exec 真投）
  verify   对账读回：查 member 稿件列表确认 BV 号与状态
  comment  置顶评论稿（默认打印，--exec 发送并置顶）
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import io
import json
import os
import re
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# 请求 B 站时绕开本机代理，避免回环/代理把请求拦成 502
os.environ.setdefault(
    "NO_PROXY", "bilibili.com,.bilibili.com,127.0.0.1,localhost"
)

from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[4]  # scripts → bili-auto-upload → skills → .workbuddy → arXiv

OUT = ROOT / "output"
SEC = ROOT / ".secrets"
COOKIE = SEC / "bili_cookies.json"
PAPERS = ROOT / "reel" / "src" / "papers.json"

TID = "171"  # 知识·野生技术协会
TITLE_MAX, DESC_MAX, TAG_MAX = 80, 250, 200
# 标题公式：{钩子 ≤18 字}｜arXiv 日报 #MMDD
# 前半段是「给人看的理由」，后半段是「系列锚点」。期号用 MMDD 而不是 YYYYMMDD，
# 是因为移动端信息流只显示前 20 来个字，日期占位越长，钩子越容易被截掉。
TITLE_TAG = "｜arXiv 日报 #"
TITLE_TAG_TREND = "｜arXiv 周报 #"
HOOK_MAX = 18
# B站封面推荐尺寸（16:9 显示，实际像素 1146×717）
COVER_W, COVER_H = 1146, 717
COVER_BG = (11, 18, 32)
COVER_FG = (248, 250, 252)
COVER_SUB = (148, 163, 184)
COVER_ACCENT = (34, 211, 238)
BASE_TAGS = ["arXiv", "论文速递", "计算机科学", "论文解读"]
# 分类 → 标题/标签里的短名。标题与标签**必须由当期入选论文的分类推出来**：
# 2026-10-22 这期十篇全是 cs.SE / math.OC / cs.CL / cs.CR / cs.AI，
# 而旧实现把「DB·分布式·形式化」写死在 build_title 里，标题与内容不符（公开可见的错误）。
CAT_SHORT = {
    "cs.DB": "数据库", "cs.DC": "分布式", "cs.FL": "形式化方法", "cs.LO": "逻辑",
    "cs.PL": "程序语言", "cs.SE": "软件工程", "cs.CR": "系统安全", "cs.LG": "机器学习",
    "cs.AI": "人工智能", "cs.CL": "自然语言处理", "cs.CV": "计算机视觉",
    "cs.AR": "体系结构", "cs.NI": "网络", "cs.PF": "性能", "cs.DS": "算法",
    "math.OC": "优化", "math.LO": "数理逻辑", "eess.SY": "系统与控制",
    "cs.RO": "机器人", "cs.IR": "信息检索", "cs.HC": "人机交互",
}

# member API 的稿件状态码（依据 bilibili-API-collect 稿件状态表）
STATE_TEXT = {
    "0": "已发布 / 开放浏览",
    "-1": "待审",
    "-2": "被打回（审核不通过）",
    "-4": "被锁定",
    "-9": "管理员锁定",
    "-16": "被禁止",
    "-30": "创建已提交（排队审核/转码中）",
    "-40": "定时发布中",
    "-60": "审核中（已通过转码，等待审核）",
    "1": "仅自己可见",
}


def ok(msg: str) -> None:
    print(f"[ok]   {msg}")


def warn(msg: str) -> None:
    print(f"[warn] {msg}")


def bad(msg: str) -> None:
    print(f"[FAIL] {msg}")


def info(msg: str) -> None:
    print(f"       {msg}")


def _is_pe(p: str) -> bool:
    """是否是可执行的 Windows PE（MZ 头且非空）。

    winget 偶尔会在 %LOCALAPPDATA%\\Microsoft\\WinGet\\Links\\ 留下 0 字节的 biliup.exe 空壳
    （未开开发者模式时符号链接创建失败所致）。这种文件 shutil.which 照样能找到，
    但 CreateProcess 会报「不是此 OS 平台的有效应用」。所以命中 PATH 前必须验一遍。
    """
    try:
        with open(p, "rb") as fh:
            return fh.read(2) == b"MZ"
    except OSError:
        return False


def repair_winget_link() -> str | None:
    """修复 winget Links 目录下的 0 字节 biliup.exe 空壳。

    winget 未开「开发者模式」时创建符号链接失败，会在
    %LOCALAPPDATA%\\Microsoft\\WinGet\\Links\\biliup.exe 留下 0 字节文件；
    而该目录在用户 PATH 里优先级最高，于是 PowerShell 直接报
    「Program 'biliup.exe' failed to run: 不是此 OS 平台的有效应用」。
    这里只把真实二进制复制覆盖这一个空壳文件，不删除任何东西。
    """
    import shutil

    link = Path(os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\biliup.exe"))
    good = find_biliup()
    if not link.exists() or not good or _is_pe(str(link)):
        return None
    if os.path.abspath(str(link)) == os.path.abspath(good):
        return None
    try:
        shutil.copy(good, link)
    except OSError as e:
        return f"空壳修复失败（可手动复制）：{e}"
    return f"已修复 PATH 上的 0 字节空壳 biliup.exe → {link}（用 {good} 覆盖）"


def find_biliup() -> str | None:
    """biliup 二进制：环境变量 > PATH > WinGet 包目录。

    winget 装完后会改用户 PATH，但已运行的 shell 读不到新 PATH，所以必须兜底到包目录。
    每一级都要过 _is_pe()，否则会拿到 Links 目录下的 0 字节空壳。
    """
    env = os.environ.get("BILIUP")
    if env and Path(env).is_file() and _is_pe(env):
        return env
    import shutil

    for name in ("biliup", "biliup.exe"):
        hit = shutil.which(name)
        if hit and _is_pe(hit):
            return hit
    base = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages")
    for p in glob.glob(os.path.join(base, "ForgQi.biliup-rs*", "**", "biliup.exe"), recursive=True):
        if _is_pe(p):
            return p
    return None


def find_ffmpeg() -> str | None:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    import shutil

    return shutil.which("ffmpeg")


TREND_DATA = ROOT / "reel" / "src" / "trend.json"


def kind_of(a) -> str:
    """当前子命令跑的是日报（daily）还是周报（trend）。"""
    return getattr(a, "kind", "daily") or "daily"


def paths_for(issue: str, kind: str = "daily") -> dict:
    """一期视频的全部产物路径。

    周报用 `bili_trend_*` 前缀：同一天可能既有日报又有周报，共用 `bili_meta_<期号>.json`
    会互相覆盖 —— 而这一组文件是投稿对账的唯一依据。
    """
    if kind == "trend":
        return {
            "video": OUT / ("arxiv_trend_%s.mp4" % issue),
            "meta": OUT / ("bili_trend_meta_%s.json" % issue),
            "cover": OUT / ("bili_trend_cover_%s.jpg" % issue),
            "cover_manifest": OUT / ("bili_trend_cover_%s.json" % issue),
            "comment": OUT / ("bili_trend_comment_%s.txt" % issue),
            "published": OUT / ("bili_trend_published_%s.json" % issue),
        }
    return {
        "video": OUT / ("arxiv_weekly_%s.mp4" % issue),
        "meta": OUT / ("bili_meta_%s.json" % issue),
        "cover": OUT / ("bili_cover_%s.jpg" % issue),
        "cover_manifest": OUT / ("bili_cover_%s.json" % issue),
        "comment": OUT / ("bili_comment_%s.txt" % issue),
        "published": OUT / ("bili_published_%s.json" % issue),
    }


def load_papers(kind: str = "daily") -> dict:
    path = TREND_DATA if kind == "trend" else PAPERS
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def newest_video(kind: str = "daily") -> Path | None:
    pattern = "arxiv_trend_*.mp4" if kind == "trend" else "arxiv_weekly_*.mp4"
    cands = sorted(OUT.glob(pattern))
    return cands[-1] if cands else None


def resolve_issue(date: str | None, kind: str = "daily") -> tuple[str, Path | None, dict]:
    """返回 (issue, video_path, data)。date 为空时先试当天，回退到最新一期。"""
    data = load_papers(kind)
    issue = date or dt.datetime.now().strftime("%Y%m%d")
    video = paths_for(issue, kind)["video"]
    if not video.is_file():
        nv = newest_video(kind)
        if nv is None:
            return issue, None, data
        m = re.search(r"_(\d{8})\.mp4$", nv.name)
        if m and not date:
            issue = data.get("issue") or m.group(1)
        video = nv
    return str(data.get("issue") or issue), video, data


def check_not_git_tracked(p: Path) -> bool:
    if not p.exists():
        return True
    try:
        r = subprocess.run(
            ["git", "ls-files", "--error-unmatch", str(p)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        return r.returncode != 0  # 返回非 0 = 未被跟踪，安全
    except Exception:
        return True


def build_desc(papers: list[dict]) -> tuple[str, int]:
    """在 250 字上限内塞进尽可能多的论文链接，余下的交给置顶评论。

    一条 `arxiv.org/abs/2610.00896` 加换行是 27 字符，10 条 270 字必然超限，
    所以这里做「能放几条放几条」，绝不为了塞满而截断 URL。
    """
    head = f"arXiv 日报重点论文 10 篇，每篇 20 秒中文讲解（背景 / 方法 / 结果）。"
    links = [f"arxiv.org/abs/{p['sid']}" for p in papers]
    n = len(links)
    while n > 0:
        body = "\n".join(links[:n])
        tail = "" if n == len(links) else f"\n…其余 {len(links) - n} 条见置顶评论"
        d = head + "\n" + body + tail
        if len(d) <= DESC_MAX:
            return d, n
        n -= 1
    return head[:DESC_MAX], 0


def topic_labels(papers: list[dict], limit: int = 3) -> list[str]:
    """按出现顺序取前 limit 个**不同**分类短名（顺序即成片顺序，不按出现次数重排）。"""
    seen, out = set(), []
    for p in papers or []:
        cat = str(p.get("cat") or "")
        label = CAT_SHORT.get(cat)
        if not label or label in seen:
            continue
        seen.add(label)
        out.append(label)
        if len(out) >= limit:
            break
    return out


def pick_hook(papers: list[dict] | None) -> str:
    """标题钩子：优先用当期 `video_notes.json` 里人工/模型写的 `hook`。

    没有再退化为「当期前两个领域名」。退化档不是好文案，但保证标题公式永远成立、
    且仍然只由当期内容推导 —— 不能为了凑钩子写与内容无关的话（2026-10-22 的教训）。
    """
    for p in papers or []:
        h = str(p.get("hook") or "").strip()
        if h:
            return h
    labels = topic_labels(papers or [], limit=2)
    return "·".join(labels) if labels else "本周论文精选"


def clean_hook(hook, limit: int = HOOK_MAX) -> str:
    """压平空白并限长；超长截断补省略号，绝不把半个词留在标题末尾。"""
    h = " ".join(str(hook or "").split())
    if len(h) > limit:
        h = h[: max(1, limit - 1)] + "…"
    return h


def issue_badge(issue: str) -> str:
    """期号 → `#MMDD`。

    只取数字里第 5–8 位；期号不是 8 位数字（手工指定）时退化为原样，
    保证这个函数不会因为脏输入抛异常、把投稿卡死在生成元数据这一步。
    """
    digits = re.sub(r"\D", "", str(issue or ""))
    return "#" + (digits[4:8] if len(digits) >= 8 else digits)


def build_title(issue: str, papers: list[dict] | None = None) -> str:
    """按固定公式生成标题：`{钩子}｜arXiv 日报 #MMDD`。

    长度由 clean_hook 保证（≤18），加上后缀也只有 30 字上下，远低于 B站的 80 字上限；
    末尾再套一次 TITLE_MAX 是防御性截断，正常不会触发。
    """
    hook = clean_hook(pick_hook(papers))
    return ("%s%s%s" % (hook, TITLE_TAG, issue_badge(issue).lstrip("#")))[:TITLE_MAX]


def trend_topics(data: dict) -> list[dict]:
    return [s for s in (data.get("segments") or []) if s.get("kind") == "topic"]


def trend_growth(data: dict) -> list[dict]:
    seg = next((s for s in (data.get("segments") or []) if s.get("kind") == "growth"), {})
    return list(seg.get("items") or [])


def build_trend_title(issue: str, data: dict) -> str:
    """周报标题：`{主题}占 N%｜arXiv 周报 #MMDD`。

    钩子用「占比第一的主题 + 份额」，是这份报告里最硬的一个数字；
    不用「本周趋势」这类没有信息量的短语占位。
    """
    topics = trend_topics(data)
    if topics:
        top = topics[0]
        # 主题名可能是「大语言模型 / LLM 智能体」这种复合标签，整串占 19 字，
        # 会把 18 字的钩子额度撑爆并截成「…」。标题只取第一段，副标签留给封面/评论。
        label = str(top.get("label") or "本周趋势").split(" / ")[0]
        hook = clean_hook("%s占 %d%%" % (label, round(float(top.get("share") or 0) * 100)))
    else:
        hook = "本周 cs.* 趋势"
    return ("%s%s%s" % (hook, TITLE_TAG_TREND, issue_badge(issue).lstrip("#")))[:TITLE_MAX]


def build_trend_desc(issue: str, data: dict) -> str:
    stats = data.get("stats") or {}
    topics = trend_topics(data)
    parts = ["本周 cs.* 共 %d 篇、%d 个主题簇。" % (stats.get("total") or 0,
                                                  stats.get("clusters") or len(topics))]
    if topics:
        parts.append("前三：" + "；".join(
            "%s %d%%" % (t.get("label"), round(float(t.get("share") or 0) * 100))
            for t in topics[:3]) + "。")
    growth = trend_growth(data)
    if growth:
        parts.append("增长最快：" + "、".join(
            "%s ×%.2f" % (g.get("key"), float(g.get("ratio") or 0)) for g in growth[:3]) + "。")
    else:
        parts.append("本周无达到门槛的增长方向。")
    parts.append("数据：arXiv 全量 cs.*，只取标题/摘要/分类；每周日 21:40 更新。")
    return "".join(parts)[:DESC_MAX]


def build_trend_tags(data: dict) -> str:
    tags = list(BASE_TAGS)
    if "周报" not in tags:
        tags.append("周报")
    for t in trend_topics(data)[:3]:
        label = str(t.get("label") or "").replace(" / ", "·").strip()
        if label and label not in tags:
            tags.append(label)
    out = ",".join(tags)
    while len(out) > TAG_MAX and len(tags) > 2:
        tags.pop()
        out = ",".join(tags)
    return out


def build_trend_comment(issue: str, data: dict) -> str:
    lines = ["arXiv cs.* 周度趋势 %s 期 · 主题与代表论文" % issue]
    for t in trend_topics(data):
        lines.append("%d. %s（%d 篇，%d%%） 代表词：%s"
                     % (t.get("rank") or 0, t.get("label"), t.get("count") or 0,
                        round(float(t.get("share") or 0) * 100),
                        "、".join((t.get("terms") or [])[:4])))
        sample = t.get("sample") or {}
        if sample.get("sid"):
            lines.append("   arxiv.org/abs/%s" % sample["sid"])
    growth = trend_growth(data)
    if growth:
        lines.append("")
        lines.append("本周增长：" + "、".join("%s ×%.2f" % (g.get("key"), float(g.get("ratio") or 0))
                                            for g in growth))
    return "\n".join(lines)


def build_tags(papers: list[dict]) -> str:
    tags = list(BASE_TAGS)
    for label in topic_labels(papers, limit=4):
        if label not in tags:
            tags.append(label)
    s = ",".join(tags)
    if len(s) > TAG_MAX:
        while len(s) > TAG_MAX and len(tags) > 2:
            tags.pop()
            s = ",".join(tags)
    return s


def build_comment(papers: list[dict], issue: str) -> str:
    lines = [f"arXiv 日报 {issue} 期 · 论文链接清单"]
    for i, p in enumerate(papers, 1):
        title = p.get("title_en", "")
        if len(title) > 46:
            title = title[:45] + "…"
        lines.append(f"{i}. {title}")
        lines.append(f"   arxiv.org/abs/{p['sid']}")
    return "\n".join(lines)


def load_cookie_jar() -> dict[str, str]:
    """兼容三种 cookie 文件：dict（扁平 name→value）/ list-of-dict / Netscape 文本。

    另外要兼容 biliup-rs 的 LoginInfo 结构（tools/bili_tv_qr_login.py 写出的格式）：
        {"cookie_info": {"cookies": [{"name","value"}, ...], ...}, "sso": [...], "token_info": {...}}
    """
    raw = COOKIE.read_text(encoding="utf-8", errors="replace").strip()
    try:
        j = json.loads(raw)
    except Exception:
        jar = {}
        for line in raw.splitlines():
            if line.startswith("#") or not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                jar[parts[5]] = parts[6]
        return jar
    # biliup-rs LoginInfo：从 cookie_info.cookies 提取
    if isinstance(j, dict) and isinstance(j.get("cookie_info"), dict):
        jar = {}
        for it in j["cookie_info"].get("cookies", []):
            if isinstance(it, dict) and "name" in it and "value" in it:
                jar[str(it["name"])] = str(it["value"])
        if jar:
            return jar
    if isinstance(j, dict):
        return {str(k): str(v) for k, v in j.items()}
    jar = {}
    if isinstance(j, list):
        for it in j:
            if isinstance(it, dict) and "name" in it and "value" in it:
                jar[str(it["name"])] = str(it["value"])
    return jar


def cookie_header() -> str:
    jar = load_cookie_jar()
    return "; ".join(f"{k}={v}" for k, v in jar.items())


DPAPI_PREFIX = "DPAPI:"


# ---------------------------------------------------------------------------- cmd: check
def cmd_check(a: argparse.Namespace) -> int:
    print("== 环境体检 ==")
    exe = find_biliup()
    if exe:
        ok(f"biliup  → {exe}")
        try:
            r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30)
            info((r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr) else "")
        except Exception as e:
            warn(f"版本查询失败：{e}")
    else:
        bad("找不到 biliup。安装：winget install --id ForgQi.biliup-rs --exact")

    fix = repair_winget_link()
    if fix:
        warn(fix)

    ff = find_ffmpeg()
    ok(f"ffmpeg → {ff}") if ff else warn("无 ffmpeg（cover 命令会不可用）")

    if COOKIE.is_file():
        ok(f"cookie → {COOKIE}")
        if not check_not_git_tracked(COOKIE):
            bad("cookie 已被 git 跟踪！立即 git rm --cached 并加入 .gitignore")
        else:
            ok("cookie 未被 git 跟踪（安全）")
        jar = load_cookie_jar()
        info("关键字段：" + ", ".join(k for k in ("DedeUserID", "SESSDATA", "bili_jct") if k in jar) or "缺少关键字段")
        if not {"SESSDATA", "bili_jct"} <= set(jar):
            warn("cookie 缺 SESSDATA / bili_jct，投稿或评论会失败：biliup -u <路径> login")
    else:
        warn(f"未登录（无 {COOKIE}）。先跑：biliup -u \"{COOKIE}\" login")

    issue, video, data = resolve_issue(a.date, kind_of(a))
    cnt = len(data.get("papers") or data.get("segments") or [])
    ok(f"期号 {issue} · 分段 {cnt} 段（{kind_of(a)}）")
    if video:
        ok(f"视频 → {video.name}（{video.stat().st_size / 1e6:.1f} MB）")
    else:
        bad("output/ 下没有 arxiv_weekly_*.mp4")

    try:
        import requests  # noqa: F401

        ok("requests 可用（verify / comment 需要）")
    except Exception:
        warn("requests 未安装：pip install requests")
    try:
        import bilibili_api  # noqa: F401

        ok("bilibili-api-python 可用（自动评论/置顶需要）")
    except Exception:
        warn("bilibili-api-python 未安装，comment --exec 将降级为「输出稿子」")
    return 0


# ---------------------------------------------------------------------------- cmd: meta
def cmd_meta(a: argparse.Namespace) -> int:
    kind = kind_of(a)
    issue, video, data = resolve_issue(a.date, kind)
    paths = paths_for(issue, kind)

    if kind == "trend":
        topics = trend_topics(data)
        if not topics:
            bad("trend.json 里没有主题分段（先跑 tools/gen_trend_video_data.py）")
            return 1
        title = build_trend_title(issue, data)
        desc = build_trend_desc(issue, data)
        tags = build_trend_tags(data)
        comment = build_trend_comment(issue, data)
        hook = title.split(TITLE_TAG_TREND)[0]
        total = len(topics)
        n_in = 0
    else:
        papers = data.get("papers", [])
        desc, n_in = build_desc(papers)
        title = build_title(issue, papers)
        tags = build_tags(papers)
        comment = build_comment(papers, issue)
        hook = clean_hook(pick_hook(papers))
        total = len(papers)

    assert len(desc) <= DESC_MAX, "desc 超 250"
    assert len(title) <= TITLE_MAX, "title 超 80"
    meta = {
        "issue": issue,
        "kind": kind,
        "video": str(video) if video else None,
        "title": title,
        "hook": hook,
        "desc": desc,
        "tags": tags,
        "tid": TID,
        "copyright": "1",
        "cover": str(paths["cover"]),
        "cover_manifest": str(paths["cover_manifest"]),
        "links_in_desc": n_in,
        "links_total": total,
    }
    paths["meta"].write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    paths["comment"].write_text(comment, encoding="utf-8")
    ok(f"元数据 → {paths['meta'].name}")
    info(f"标题({len(title)}字)：{title}")
    if kind == "trend":
        info(f"简介({len(desc)}字)：%d 个主题 + %d 条增长" % (total, len(trend_growth(data))))
    else:
        info(f"简介({len(desc)}字)：{total} 篇里塞进 {n_in} 条链接，"
             f"其余 {total - n_in} 条走置顶评论")
    info(f"标签({len(tags)}字)：{tags}")
    info(f"评论稿 → {paths['comment'].name}（{len(comment)} 字符）")
    return 0


# ---------------------------------------------------------------------------- cmd: cover
def find_cjk_font(bold: bool = True) -> str | None:
    """找一个能显示中文的字体文件。

    Windows 优先微软雅黑；Linux/macOS 退到 Noto / 苹方。找不到就返回 None，
    由 render_cover 明确报错 —— 静默用默认位图字体（方块字）比失败更糟。
    """
    win = [r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc"] if bold \
        else [r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\msyhbd.ttc"]
    cands = win + [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    ]
    for p in cands:
        if os.path.isfile(p):
            return p
    return None


def wrap_cjk(text: str, measure, max_width: float,
             max_lines: int = 2) -> tuple[list[str], bool]:
    """按像素宽度折行，返回 `(行列表, 是否完整放下)`。

    中文没有空格可断，只能逐字符量宽；`measure` 是注入的字符串测宽函数，
    这样单测可以塞一个假实现，不需要真的加载字体。放不下时末尾补省略号并返回
    False —— 调用方据此换更小的字号，而不是把钩子的后半句（常常是数字结论）丢掉。
    """
    lines, cur = [], ""
    for ch in text:
        # 数字与百分号/单位不能被拆到两行：「14」换行后单独一个「%」很难看。
        keep = bool(cur) and cur[-1].isdigit() and ch in "%％‰"
        if measure(cur + ch) <= max_width or not cur or keep:
            cur += ch
            continue
        lines.append(cur)
        cur = ch
        if len(lines) >= max_lines:
            break
    if len(lines) < max_lines and cur:
        lines.append(cur)
    complete = sum(len(x) for x in lines) >= len(text)
    if not complete and lines:
        lines[-1] = lines[-1][:-1] + "…"
    # 折行点常常落在空格上；行首空格在封面上会表现成「缩进」，去掉更干净。
    return ([x.strip() for x in lines] or [""]), complete


def accent_line_index(lines: list[str]) -> int | None:
    """第二行明显短于第一行时，把它当「强调行」用强调色画。

    钩子常是「一句描述 + 一个结论数字」（`把 LLM 推理成本砍到` / `1/4`），
    硬折行会剩下三五个字的短行。染成强调色，视觉上就成了排版意图，
    否则读者会以为版面算错了。条件刻意保守：只在第二行 ≤6 字且不到第一行一半时触发。
    """
    if len(lines) != 2:
        return None
    head, tail = len(lines[0].strip()), len(lines[1].strip())
    return 1 if tail <= 6 and tail * 2 <= head else None


def render_cover(issue: str, hook: str, count: int, topics: list[str],
                 out_path, font_path: str | None = None,
                 kicker: str = "ARXIV DAILY",
                 caption: str | None = None) -> dict:
    """画一张真正的封面，而不是从视频里截一帧。

    版面：左上眉标 → 钩子两行（≤18 字，按像素折行）→ 左下「N 篇论文 · 每篇 20 秒」
          与当期领域；右上 `#MMDD` 角标；右下低对比大数字作为视觉锚点。
    返回的 dict 同时写进 `bili_cover_<issue>.json`，供 verify_episode 对账。
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as e:  # pragma: no cover - 依赖缺失时给一句能照做的提示
        raise RuntimeError("需要 Pillow 才能渲染封面：pip install pillow（%s）" % e)

    bold_path = font_path or find_cjk_font(True)
    if not bold_path:
        raise RuntimeError("找不到中文字体（msyhbd.ttc / NotoSansCJK-Bold / PingFang）")
    regular_path = find_cjk_font(False) or bold_path

    img = Image.new("RGB", (COVER_W, COVER_H), COVER_BG)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 8, COVER_H], fill=COVER_ACCENT)

    f_kick = ImageFont.truetype(regular_path, 24)
    f_meta = ImageFont.truetype(regular_path, 30)
    f_tag = ImageFont.truetype(regular_path, 24)
    f_badge = ImageFont.truetype(bold_path, 30)
    f_big = ImageFont.truetype(bold_path, 200)

    badge = issue_badge(issue)
    bw = int(d.textlength(badge, font=f_badge)) + 44
    bx, by = COVER_W - 72 - bw, 64
    d.rounded_rectangle([bx, by, bx + bw, by + 60], radius=12, fill=COVER_ACCENT)
    d.text((bx + bw / 2, by + 30), badge, font=f_badge, fill=COVER_BG, anchor="mm")

    d.text((72, 62), kicker, font=f_kick, fill=COVER_ACCENT)

    # 钩子：从 78px 起逐档缩小，直到两行放得下（放不下才截断）。
    hook_size, lines, f_hook = 78, [""], None
    for size in (78, 70, 62, 54):
        cand = ImageFont.truetype(bold_path, size)
        ls, complete = wrap_cjk(hook, lambda s, f=cand: d.textlength(s, font=f), 760, 2)
        if complete:
            hook_size, lines, f_hook = size, ls, cand
            break
    if f_hook is None:
        hook_size = 54
        f_hook = ImageFont.truetype(bold_path, hook_size)
        lines, _ = wrap_cjk(hook, lambda s: d.textlength(s, font=f_hook), 760, 2)

    step = int(hook_size * 1.28)
    top = 210
    accent_at = accent_line_index(lines)
    d.rectangle([72, top - 26, 78, top + hook_size + step * (len(lines) - 1)], fill=COVER_ACCENT)
    for i, ln in enumerate(lines):
        d.text((104, top + i * step), ln, font=f_hook,
               fill=COVER_ACCENT if i == accent_at else COVER_FG)

    d.text((72, 590), caption or ("%d 篇论文 · 每篇 20 秒中文讲解" % count),
           font=f_meta, fill=COVER_SUB)
    if topics:
        # 周报的 label 本身含「A / B」，三个拼起来可能横穿右下角大数字，
        # 因此按可用宽度逐档缩字号，仍放不下才截断加省略号。
        line = " / ".join(topics[:3])
        max_w = COVER_W - 72 - 400
        f_topic = f_tag
        for size in (24, 22, 20, 18):
            cand = ImageFont.truetype(regular_path, size)
            if d.textlength(line, font=cand) <= max_w:
                f_topic = cand
                break
        else:
            f_topic = ImageFont.truetype(regular_path, 18)
            while line and d.textlength(line + "…", font=f_topic) > max_w:
                line = line[:-1]
            line += "…"
        d.text((72, 642), line, font=f_topic, fill=(100, 116, 139))

    d.text((COVER_W - 56, COVER_H - 34), "%02d" % count, font=f_big,
           fill=(24, 39, 66), anchor="rs")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "JPEG", quality=92, optimize=True)
    return {
        "issue": issue,
        "renderer": "pillow",
        "size": [COVER_W, COVER_H],
        "hook": hook,
        "lines": lines,
        "badge": badge,
        "count": count,
        "topics": topics[:3],
        "font": os.path.basename(bold_path),
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
    }


def cmd_cover(a: argparse.Namespace) -> int:
    kind = kind_of(a)
    issue, video, data = resolve_issue(a.date, kind)
    paths = paths_for(issue, kind)
    if not video:
        warn("没有视频文件，只渲染封面（投稿前仍需补上视频）")

    if kind == "trend":
        topics_seg = trend_topics(data)
        if not topics_seg:
            bad("trend.json 里没有主题分段（先跑 tools/gen_trend_video_data.py）")
            return 1
        hook = clean_hook(build_trend_title(issue, data).split(TITLE_TAG_TREND)[0])
        labels = [str(t.get("label") or "") for t in topics_seg[:3]]
        caption = "%d 个主题 · 每周日 21:40 更新" % len(topics_seg)
        kicker, count = "ARXIV WEEKLY", len(topics_seg)
    else:
        papers = data.get("papers", []) if isinstance(data, dict) else []
        if not papers:
            bad("没有当期论文数据（先跑 gen_video_data.py）")
            return 1
        hook = clean_hook(pick_hook(papers))
        labels = topic_labels(papers, limit=3)
        caption, kicker, count = None, "ARXIV DAILY", len(papers)

    out = paths["cover"]
    try:
        manifest = render_cover(issue, hook, count, labels, out,
                                kicker=kicker, caption=caption)
    except Exception as e:
        bad("封面渲染失败：%s" % e)
        return 1
    paths["cover_manifest"].write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    ok(f"封面 → {out.name}（{COVER_W}×{COVER_H}，{out.stat().st_size / 1024:.0f} KB）")
    info("主文案：" + " ／ ".join(manifest["lines"]))
    info("角标 %s · %d · %s" % (manifest["badge"], count, " / ".join([x for x in labels if x]) or "无"))
    return 0


# ---------------------------------------------------------------------------- 定时发布
def resolve_dtime(value: str, now: dt.datetime | None = None) -> int:
    """把 `--dtime` 解析成 10 位时间戳。

    接受 `HH:MM`（今天该时刻；已过点则顺延一天）或 10 位 Unix 时间戳。
    biliup 要求定时时间距提交 >4 小时，这里留 5 分钟余量并提前拒绝。
    """
    value = str(value).strip()
    now = now or dt.datetime.now().astimezone()
    if re.fullmatch(r"\d{10}", value):
        ts = int(value)
    else:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", value)
        if not m:
            raise ValueError("--dtime 只接受 HH:MM 或 10 位时间戳，收到：%r" % value)
        hour, minute = int(m.group(1)), int(m.group(2))
        if hour > 23 or minute > 59:
            raise ValueError("--dtime 时刻无效：%r" % value)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += dt.timedelta(days=1)
        ts = int(target.timestamp())
    if ts - int(now.timestamp()) < 4 * 3600 + 300:
        raise ValueError("定时时间距提交必须大于 4 小时，收到：%s" % value)
    return ts


# ---------------------------------------------------------------------------- cmd: upload
def cmd_upload(a: argparse.Namespace) -> int:
    kind = kind_of(a)
    issue, video, _ = resolve_issue(a.date, kind)
    if not video:
        bad("没有视频")
        return 1
    exe = find_biliup()
    if not exe:
        bad("没有 biliup")
        return 1
    if not COOKIE.is_file():
        if a.exec:
            bad(f"未登录：先跑 biliup -u \"{COOKIE}\" login")
            return 1
        warn(f"未登录（{COOKIE.name} 不存在）：dry-run 照常展示，真投前先扫码登录")
    mp = paths_for(issue, kind)["meta"]
    if not mp.is_file():
        info("未找到元数据，先生成")
        cmd_meta(a)
    m = json.loads(mp.read_text(encoding="utf-8"))
    cover = Path(m["cover"])
    cmd = [
        exe, "-u", str(COOKIE), "upload", str(video),
        "--submit", "web",  # cookie 登录必须走 web 提交；默认 client 需要 token_info.access_token
        "--title", m["title"],
        "--tid", TID,
        "--tag", m["tags"],
        "--desc", m["desc"],
        "--copyright", "1",
    ]
    if cover.is_file():
        cmd += ["--cover", str(cover)]
    if getattr(a, "line", None):
        cmd += ["--line", a.line]
    dtime = None
    if getattr(a, "dtime", None):
        try:
            dtime = resolve_dtime(a.dtime)
        except ValueError as e:
            bad(str(e))
            return 1
        cmd += ["--dtime", str(dtime)]
    printable = subprocess.list2cmdline(cmd[:5]) + " --title … --tag … --desc … --copyright 1"
    if getattr(a, "line", None):
        printable += " --line " + a.line
    if dtime:
        when = dt.datetime.fromtimestamp(dtime).strftime("%m-%d %H:%M")
        printable += f" --dtime {dtime}（定时 {when}）"
    print("== 投稿命令 ==")
    info(printable)
    info(f"视频 {Path(m['video']).name if m['video'] else '?'} / 封面 {cover.name if cover.is_file() else '无（B站自动生成）'}")
    if not a.exec:
        warn("dry-run：未真正投稿。加 --exec 才执行。")
        return 0

    ok("开始投稿（约需数分钟，取决于带宽）…")
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=3600)
    log = (r.stdout or "") + (r.stderr or "")
    tail = "\n".join(log.strip().splitlines()[-25:])
    print(tail)
    if r.returncode == 0:
        ok("投稿命令返回 0 —— 注意：返回 0 不等于已发布，必须再跑 verify 确认")
        return 0
    if "601" in log:
        bad("命中账号频控 code 601（您上传视频过快）。这是账号侧临时限流，"
            "等几分钟用同一条命令重投即可，**不要改参数硬刷**。")
    elif "tls handshake" in log or "error sending request" in log:
        bad("上传线路 TLS 握手失败（出口被拦，不是账号问题）。"
            "换一条线路重投：`--line bda2`（可选 bda2/ws/qn/bldsa/tx/txa/bda/alia）。"
            "未产生稿件，重投不会重复投稿。")
    else:
        bad(f"投稿失败，退出码 {r.returncode}")
    return r.returncode or 1


# ---------------------------------------------------------------------------- cmd: verify
def cmd_verify(a: argparse.Namespace) -> int:
    try:
        import requests
    except Exception:
        bad("需要 requests：pip install requests")
        return 1
    if not COOKIE.is_file():
        bad("没有 cookie，无法查稿件")
        return 1
    kind = kind_of(a)
    issue, _, _ = resolve_issue(a.date, kind)
    mp = paths_for(issue, kind)["meta"]
    title_expect = json.loads(mp.read_text(encoding="utf-8"))["title"] if mp.is_file() else None

    sess = requests.Session()
    sess.trust_env = False
    url = "https://member.bilibili.com/x/web/archives?pn=1&ps=20"
    try:
        r = sess.get(
            url,
            headers={
                "Cookie": cookie_header(),
                "Referer": "https://member.bilibili.com/platform/upload-manager/article",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            },
            timeout=20,
        )
        j = r.json()
    except Exception as e:
        bad(f"查询失败：{e}")
        return 1
    if j.get("code") != 0:
        bad(f"member API 返回 code={j.get('code')} message={j.get('message')}（登录态可能已过期）")
        return 1
    rows = (j.get("data") or {}).get("arc_audits") or []
    print(f"== 对账读回（共 {len(rows)} 条近期稿件）==")
    now = dt.datetime.now().timestamp()
    hit = None
    for row in rows:
        arc = row.get("Archive") or {}
        t = arc.get("title", "")
        ct = arc.get("ctime") or 0
        if title_expect and t.startswith(title_expect[:20]):
            hit = arc
            break
    if hit:
        st = str(hit.get("state"))
        ok(f"找到稿件：{hit.get('title')}")
        info(f"BV 号  BV{hit.get('bvid','')}" if not str(hit.get("bvid", "")).startswith("BV") else f"BV 号  {hit.get('bvid')}")
        info(f"状态  {st} → {STATE_TEXT.get(st, '未知（请在创作中心确认）')}")
        info(f"链接  https://www.bilibili.com/video/{hit.get('bvid','')}")
        (paths_for(issue, kind)["published"]).write_text(
            json.dumps({"issue": issue, "bvid": hit.get("bvid"), "aid": hit.get("aid"), "state": st, "verified_at": now},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        ok(f"对账结果 → {paths_for(issue, kind)['published'].name}")
        return 0
    bad("未在近期稿件中找到本期标题 —— 结论：**未核实**，可能仍在队列或投稿实际未成功，请到创作中心人工核对")
    return 1


# ---------------------------------------------------------------------------- cmd: comment
def cmd_comment(a: argparse.Namespace) -> int:
    kind = kind_of(a)
    issue, _, data = resolve_issue(a.date, kind)
    if kind == "trend":
        txt = build_trend_comment(issue, data)
    else:
        txt = build_comment(data.get("papers", []), issue)
    p = paths_for(issue, kind)["comment"]
    p.write_text(txt, encoding="utf-8")
    print("== 置顶评论稿 ==")
    print(txt)
    print(f"---- 已写入 {p.name}（{len(txt)} 字符）----")
    if not a.exec:
        warn("dry-run：未发送。加 --exec 才真正发评论并置顶。")
        return 0
    pub = paths_for(issue, kind)["published"]
    if not pub.is_file():
        bad("没有 %s（BV 号未知）。先跑 verify 再评论。" % pub.name)
        return 1
    try:
        from bilibili_api import comment, Credential
    except Exception:
        bad("bilibili-api-python 未安装，无法自动发送。已输出稿件，请手动粘贴到评论区并置顶；"
            "或执行 pip install bilibili-api-python 后重试。")
        return 1
    pubj = json.loads(pub.read_text(encoding="utf-8"))
    oid = pubj.get("aid")
    if not oid:
        bad("稿件缺少 aid，无法评论")
        return 1
    jar = load_cookie_jar()
    if not {"SESSDATA", "bili_jct"} <= set(jar):
        bad("cookie 缺 SESSDATA / bili_jct，无法发送评论")
        return 1
    hdr = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0.0.0",
        "Referer": "https://www.bilibili.com/",
        "Cookie": cookie_header(),
    }
    csrf = jar["bili_jct"]
    try:
        import requests
    except Exception:
        bad("requests 未安装：pip install requests")
        return 1
    try:
        # 防重复：先查自己的评论里有没有链接清单
        r = requests.get(
            "https://api.bilibili.com/x/v2/reply/main",
            params={"oid": int(oid), "type": 1, "mode": 3},
            headers=hdr, timeout=15,
        ).json()
        existing = (r.get("data") or {}).get("replies") or []
        mine = [
            c for c in existing
            if c.get("mid") and c["mid"] == int(jar.get("DedeUserID") or -1)
            and "论文链接清单" in c["content"]["message"]
        ]
        if mine:
            rid = mine[0]["rpid"]
            warn(f"评论已存在（rpid={rid}），跳过发送，直接置顶")
        else:
            # 2026-10-06 实测：/x/v2/reply/send 已下线（POST 恒 404 HTML），改用 /x/v2/reply/add
            r2 = requests.post(
                "https://api.bilibili.com/x/v2/reply/add",
                data={"oid": int(oid), "type": 1, "message": txt, "plat": 1,
                      "csrf": csrf, "csrf_token": csrf},
                headers=hdr, timeout=15,
            ).json()
            if r2.get("code") == 12051:
                # B 站判重先于本地判重（reply/main 热门列表可能不含新评论）：
                # 视为已存在，改按时间序找 rpid 补置顶，找不到就跳过
                warn("评论已存在（B 站返回 12051 重复评论），跳过发送")
                rid = None
                try:
                    r4 = requests.get(
                        "https://api.bilibili.com/x/v2/reply/main",
                        params={"oid": int(oid), "type": 1, "mode": 2},
                        headers=hdr, timeout=15,
                    ).json()
                    head = txt.strip()[:30]
                    for c in (r4.get("data") or {}).get("replies") or []:
                        msg = (c.get("content") or {}).get("message") or ""
                        # 认自己发的那条：要么是日报的「论文链接清单」，要么开头与本次稿件一致
                        # （周报的首行是「周度趋势 … 主题与代表论文」，不含那个固定词）。
                        if c.get("mid") == int(jar.get("DedeUserID") or -1) and (
                                "论文链接清单" in msg or (head and msg.strip().startswith(head))):
                            rid = c["rpid"]
                            break
                except Exception:
                    pass
                if rid is None:
                    ok("评论已存在；如未置顶请到评论区手动置顶")
                    return 0
            elif r2.get("code") != 0:
                bad(f"评论发送失败：{r2}")
                return 1
            else:
                rid = (r2.get("data") or {}).get("rpid")
        r3 = requests.post(
            "https://api.bilibili.com/x/v2/reply/top",
            data={"oid": int(oid), "rpid": rid, "type": 1,
                  "action": 1, "csrf": csrf, "csrf_token": csrf},
            headers=hdr, timeout=15,
        ).json()
        if r3.get("code") != 0:
            bad(f"评论已发送但置顶失败：{r3}（可手动置顶）")
            return 1
        ok(f"评论已发送并置顶（rpid={rid}）")
        return 0
    except Exception as e:
        bad(f"评论发送失败：{e}。稿件已留在 {p.name}，可手动粘贴。")
        return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="arXiv 日报视频自动投稿 bilibili")
    ap.add_argument("cmd", choices=["check", "meta", "cover", "upload", "verify", "comment"])
    ap.add_argument("--date", "-d", default=None, help="期号 YYYYMMDD，默认当天")
    ap.add_argument("--exec", dest="exec", action="store_true", help="真正执行（对外副作用）")
    ap.add_argument("--kind", choices=["daily", "trend"], default="daily",
                    help="daily=日报视频（默认）；trend=周报趋势视频（产物用 bili_trend_* 前缀）")
    ap.add_argument("--line", default=None,
                    help="上传线路（bda2/ws/qn/bldsa/tx/txa/bda/alia），默认由 biliup 探测；"
                         "某条线路 TLS 握手失败时换一条即可")
    ap.add_argument("--dtime", default=None,
                    help="定时发布时间：HH:MM（今天该时刻，已过点顺延一天）或 10 位 Unix 时间戳；"
                         "距提交必须大于 4 小时。用于 22:00–22:30 发布策略")
    a = ap.parse_args()
    return {
        "check": cmd_check, "meta": cmd_meta, "cover": cmd_cover,
        "upload": cmd_upload, "verify": cmd_verify, "comment": cmd_comment,
    }[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
