#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""周报「代表论文说明」的按期归档：查看 / 回填。

为什么需要单独一个入口：`output/trend_related_notes.json` 是单文件、每期整份覆盖，
而 `gen_trend_video_data.py` 只会在**再跑一次那一期**时才把说明写进归档。
历史期次的说明只存在于两个地方：

  1. `reel/src/trend.json`（入库文件）的 `segments[].samples[].note` —— 当前版本只有最新一期；
  2. 同一文件的 **git 历史** —— 每周提交一次，等于天然的只增档案。

所以回填走 `--rev`（git 版本）或 `--from`（任意 trend.json 路径），
落到 `output/trend_archive/<期号>.notes.json`，格式与生成器写入的完全一致。

用法::

    python tools/trend_notes_archive.py list
    python tools/trend_notes_archive.py show -d 20261122
    python tools/trend_notes_archive.py import -d 20261122 --rev 5cde92a
    python tools/trend_notes_archive.py import -d 20261115 --from /tmp/trend.json
"""
from __future__ import annotations

import argparse
import glob
import io
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import gen_trend_video_data as G  # noqa: E402  —— 归档的读写实现只保留一处


def _load_json(text: str, where: str):
    try:
        return json.loads(text)
    except Exception as e:
        print("[err] %s 不是合法 JSON：%s" % (where, e), file=sys.stderr)
        return None


def _from_git(rev: str, relpath: str = "reel/src/trend.json") -> str | None:
    try:
        out = subprocess.run(["git", "-C", ROOT, "show", "%s:%s" % (rev, relpath)],
                             capture_output=True, text=True, encoding="utf-8")
    except Exception as e:                       # pragma: no cover - git 缺失
        print("[err] 调用 git 失败：%s" % e, file=sys.stderr)
        return None
    if out.returncode != 0:
        print("[err] git show %s:%s 失败：%s" % (rev, relpath, (out.stderr or "").strip()),
              file=sys.stderr)
        return None
    return out.stdout


def cmd_list(args) -> int:
    files = sorted(glob.glob(os.path.join(G.ARCHIVE, "*.notes.json")))
    if not files:
        print("[warn] 还没有归档：先跑一次 gen_trend_video_data.py，或用 import 回填历史")
        return 0
    print("== 代表论文说明归档（%d 期）==" % len(files))
    for f in files:
        doc = G.load(f, {}) or {}
        notes = doc.get("notes") or {}
        since = (doc.get("saved_at") or "")[:10]
        print("  %s  %2d 条  来源 %-28s %s"
              % (doc.get("issue") or os.path.basename(f).split(".")[0],
                 len(notes), (doc.get("source") or "-")[:28], since))
    hist = os.path.join(G.ARCHIVE, "notes_history")
    if os.path.isdir(hist):
        n = len([x for x in os.listdir(hist) if x.endswith(".json")])
        if n:
            print("  （另有 %d 份被覆盖前的旧版，在 trend_archive/notes_history/）" % n)
    return 0


def cmd_show(args) -> int:
    path = G.notes_archive_path(args.date)
    doc = G.load(path, None)
    if not doc:
        print("[err] 没有 %s 的归档：%s" % (args.date, path), file=sys.stderr)
        return 2
    titles = doc.get("titles") or {}
    print("== %s ｜ %d 条 ｜ 来源 %s ｜ %s =="
          % (doc.get("issue"), len(doc.get("notes") or {}), doc.get("origin") or doc.get("source"),
             doc.get("saved_at")))
    for sid, note in (doc.get("notes") or {}).items():
        print("  %s  %s" % (sid, note))
        if args.titles and titles.get(sid):
            print("            %s" % titles[sid])
    return 0


def cmd_import(args) -> int:
    if args.rev:
        text = _from_git(args.rev)
        if text is None:
            return 2
        where = "git %s:reel/src/trend.json" % args.rev
        label = "git:%s" % args.rev
    else:
        try:
            with io.open(args.from_path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError as e:
            print("[err] 读不到 %s：%s" % (args.from_path, e), file=sys.stderr)
            return 2
        where = args.from_path
        label = "file:%s" % os.path.basename(args.from_path)
    doc = _load_json(text, where)
    if doc is None:
        return 2
    issue = str(doc.get("issue") or "").strip()
    if args.date and issue and issue != args.date:
        # 期号对不上就是拿错了文件：宁可停下，也不要把 A 期的说明写进 B 期
        print("[err] 文件里的期号是 %s，与 -d %s 不一致；确认后再导"
              % (issue, args.date), file=sys.stderr)
        return 2
    issue = issue or args.date
    if not issue:
        print("[err] 既没有 -d 也没有 issue 字段，无法定位期号", file=sys.stderr)
        return 2
    segs = doc.get("segments") or []
    if not segs:
        print("[err] %s 里没有 segments（不是周报 trend.json？）" % where, file=sys.stderr)
        return 2
    path, n = G.save_notes_archive(issue, segs, source=label, origin=where)
    if not n:
        print("[warn] %s 里没有可归档的说明（samples 全空？）" % where, file=sys.stderr)
        return 1
    print("[ok] %s ← %s（%d 条）" % (os.path.relpath(path, ROOT), where, n))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="周报代表论文说明的按期归档")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("list", help="列出已归档的期次")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="查看某一期的说明")
    p.add_argument("-d", "--date", required=True, help="期号 YYYYMMDD")
    p.add_argument("--titles", action="store_true", help="同时打印论文标题")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("import", help="从 trend.json 回填某一期")
    p.add_argument("-d", "--date", help="期号 YYYYMMDD（可省略，回退到文件里的 issue）")
    p.add_argument("--from", dest="from_path", help="trend.json 路径")
    p.add_argument("--rev", help="git 版本，如 5cde92a（等价于 git show <rev>:reel/src/trend.json）")
    p.set_defaults(func=cmd_import)

    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    if args.cmd == "import" and not (args.from_path or args.rev):
        print("[err] import 需要 --from 或 --rev", file=sys.stderr)
        return 2
    if args.cmd == "import" and args.from_path and args.rev:
        print("[err] --from 与 --rev 只能给一个", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
