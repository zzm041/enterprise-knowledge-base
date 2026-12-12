"""两段式 /query 的编排逻辑：先送依据，再送答案。

这里只测 query_stream.QueryStreamer.stages 的编排（谁先出去、出错怎么收），
不重复测检索本身——检索口径由 ekb 原生测试覆盖。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from ekb.errors import KBError  # noqa: E402
from query_stream import QueryStreamer  # noqa: E402


class _FakeEngine:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = []

    def query(self, actor, workspace, question, mode):
        self.calls.append((actor, workspace, question, mode))
        if self.error is not None:
            raise self.error
        return self.payload


def _streamer(lexical, full, candidate_k=6):
    s = object.__new__(QueryStreamer)
    s.lexical = lexical
    s.full = full
    s.candidate_k = candidate_k
    return s


def test_stages_emit_citations_before_answer():
    cite = {"chunk_id": 7, "title": "入职设备领取", "excerpt": "到信息服务台领取"}
    lex = _FakeEngine({"status": "answered", "citations": [cite]})
    full = _FakeEngine({
        "status": "answered",
        "answer": "到信息服务台领取办公电脑。",
        "answer_mode": "self_hosted_llm",
        "citations": [cite],
        "trace": {"retrieval_mode": "hybrid"},
    })
    events = list(_streamer(lex, full).stages("reader", "handbook", "电脑在哪领"))

    assert [name for name, _ in events] == ["citations", "answer"]
    first, second = events[0][1], events[1][1]
    assert first["stage"] == "lexical"
    assert first["citations"] == [cite]
    assert second["status"] == "answered"
    assert second["answer"].startswith("到信息服务台")
    # 口径不漂移：candidate_k 与两段耗时都进 trace，读的人能看出这是同一条链
    assert second["trace"]["candidate_k"] == 6
    assert set(second["trace"]["stages_ms"]) == {"lexical", "full"}
    assert second["elapsed_ms"] >= first["elapsed_ms"]
    # 两段用的库内检索模式不同：先 bm25，再 auto
    assert lex.calls[0][3] == "bm25"
    assert full.calls[0][3] == "auto"


def test_lexical_stage_failure_ends_stream():
    lex = _FakeEngine(error=KBError("KB.UNAVAILABLE", 503))
    full = _FakeEngine({"status": "answered"})
    events = list(_streamer(lex, full).stages("reader", "handbook", "任何问题"))

    assert [name for name, _ in events] == ["error"]
    assert events[0][1]["stage"] == "lexical"
    assert events[0][1]["code"] == "KB.UNAVAILABLE"
    assert full.calls == []  # 第一段就断了，不浪费一次生成


def test_full_stage_failure_keeps_early_citations():
    lex = _FakeEngine({"status": "answered", "citations": [{"chunk_id": 1}]})
    full = _FakeEngine(error=RuntimeError("provider 超时"))
    events = list(_streamer(lex, full).stages("reader", "handbook", "任何问题"))

    assert [name for name, _ in events] == ["citations", "error"]
    assert events[1][1]["stage"] == "full"
    assert events[1][1]["code"] == "CONSOLE.STREAM_FULL"


def test_unexpected_lexical_error_is_wrapped_not_raised():
    lex = _FakeEngine(error=ValueError("boom"))
    events = list(_streamer(lex, _FakeEngine({})).stages("reader", "handbook", "q"))
    assert events[0][1]["code"] == "CONSOLE.STREAM_LEXICAL"


@pytest.mark.parametrize("status", ["insufficient_knowledge", "knowledge_unavailable"])
def test_non_answered_status_passes_through(status):
    lex = _FakeEngine({"status": status, "citations": []})
    full = _FakeEngine({"status": status, "citations": [], "trace": {}})
    events = list(_streamer(lex, full).stages("reader", "handbook", "库里没有的问题"))
    assert events[0][1]["status"] == status
    assert events[1][1]["status"] == status
    assert events[1][1]["citations"] == []
