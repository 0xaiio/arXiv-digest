# -*- coding: utf-8 -*-
"""周报代表论文说明的按期归档：回填工具本身要能被信任。

回填的输入是历史 `trend.json`（或 git 版本），输出是 `trend_archive/<期号>.notes.json`。
两条硬要求：期号对不上就停（防止把 A 期的说明写进 B 期），重复导入幂等。
"""
import importlib.util
import json
import os

import pytest

pytestmark = pytest.mark.unit

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(ROOT, "tools", "trend_notes_archive.py")


@pytest.fixture(scope="module")
def N():
    spec = importlib.util.spec_from_file_location("trend_notes_archive_mod", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _trend_doc(issue="20261122"):
    return {
        "issue": issue,
        "segments": [
            {"kind": "cloud", "rank": 1, "sid": "te1", "words": [{"text": "智能体"}]},
            {"kind": "topic", "rank": 1, "sid": "t1", "label": "大语言模型 / 智能体",
             "count": 554, "share": 0.14, "terms": ["智能体"], "samples": [
                 {"sid": "2611.11111", "title": "Paper A", "note": "长程智能体的状态审计"},
                 {"sid": "2611.22222", "title": "Paper B", "note": "集中推理、分布式执行"},
             ]},
            {"kind": "growth", "rank": 2, "sid": "t2", "items": []},
        ],
    }


@pytest.fixture()
def env(N, sandbox, monkeypatch):
    monkeypatch.setattr(N.G, "ARCHIVE", sandbox.out / "trend_archive")
    src = sandbox.out / "trend.json"
    src.write_text(json.dumps(_trend_doc(), ensure_ascii=False), encoding="utf-8")
    return src


def test_import_writes_archive(N, env, sandbox):
    assert N.main(["import", "-d", "20261122", "--from", str(env)]) == 0
    doc = json.loads((sandbox.out / "trend_archive" / "20261122.notes.json")
                     .read_text(encoding="utf-8"))
    assert doc["count"] == 2 and doc["issue"] == "20261122"
    assert doc["notes"]["2611.11111"] == "长程智能体的状态审计"
    assert doc["notes"]["2611.22222"] == "集中推理、分布式执行"
    assert doc["titles"]["2611.11111"] == "Paper A"
    assert doc["source"] == "file:trend.json" and doc["origin"].endswith("trend.json")


def test_import_is_idempotent(N, env, sandbox):
    assert N.main(["import", "-d", "20261122", "--from", str(env)]) == 0
    target = sandbox.out / "trend_archive" / "20261122.notes.json"
    first = target.read_text(encoding="utf-8")
    assert N.main(["import", "--from", str(env)]) == 0     # 期号可回退到文件里的 issue
    assert target.read_text(encoding="utf-8") == first
    assert not (sandbox.out / "trend_archive" / "notes_history").exists()


def test_import_rejects_issue_mismatch(N, env, sandbox, capsys):
    """期号不一致就是拿错了文件：返回 2 且不落任何文件。"""
    assert N.main(["import", "-d", "20261115", "--from", str(env)]) == 2
    assert "不一致" in capsys.readouterr().err
    assert not (sandbox.out / "trend_archive" / "20261115.notes.json").exists()


def test_import_needs_a_source(N, env):
    assert N.main(["import", "-d", "20261122"]) == 2


def test_show_prints_saved_notes(N, env, sandbox, capsys):
    N.main(["import", "-d", "20261122", "--from", str(env)])
    capsys.readouterr()
    assert N.main(["show", "-d", "20261122", "--titles"]) == 0
    out = capsys.readouterr().out
    assert "2611.11111" in out and "长程智能体的状态审计" in out and "Paper A" in out


def test_show_missing_issue_returns_2(N, env, capsys):
    assert N.main(["show", "-d", "20990101"]) == 2
    assert "没有" in capsys.readouterr().err


def test_list_reports_saved_issues(N, env, sandbox, capsys):
    assert N.main(["list"]) == 0
    assert "还没有归档" in capsys.readouterr().out
    N.main(["import", "-d", "20261122", "--from", str(env)])
    capsys.readouterr()
    assert N.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "20261122" in out and "2 条" in out
