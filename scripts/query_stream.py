"""Two-stage, streaming /query for the console.

为什么要有这个模块：实测显示一次带生成的 /query 中 1.1 秒花在 rerank、
0.7 秒花在生成，用户在这 1.8 秒里看不到任何东西。这里把「检索到的依据」
先送出去，再把「答案」补上：

  stage 1  lexical   Engine(bm25, 无 embedder/reranker/generator)  ~200ms
          → 页面立刻能显示「找到 N 条依据」和原文片段
  stage 2  full      Engine(hybrid + rerank + generate, candidate_k=6)
          → 权威答案与最终引用（与 /api/query 同一套 Catalog/权限/覆盖率门槛）

口径不漂移的原因：检索、权限、覆盖率门槛、引用全部走 ekb 原生的 Engine 与
Catalog，本模块只改「什么时候把结果送出去」，不改「检索结果是什么」。

candidate_k 从 12 降到 6 有实测依据：28 题上 recall/MRR/nDCG 都 1.00、
ranked_chunk_ids 逐题一致，而 /v1/rerank 的 p50 从 321.9ms 降到 197.3ms
（见 D:/AI/recovery/ekb-scale-20261117.md §10.2 与 ekb-量化对比-20261123.md）。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from ekb.catalog import Catalog
from ekb.config import load_config
from ekb.errors import KBError
from ekb.retrieval import Engine

# 28 题对照后取 6：结果逐题一致，rerank 时间砍半。写成常量而不是配置项，
# 是为了让「为什么是 6」只在一处解释。
CANDIDATE_K = 6


class QueryStreamer:
    """Owns two Engine instances over one Catalog.

    One Catalog, two Engines：SQLite 连接由 Catalog 自己管，两个 Engine 共用同一
    份可见性判断，所以 stage 1 与 stage 2 的权限结论必然一致。
    """

    def __init__(self, config_path: str, candidate_k: int = CANDIDATE_K):
        cfg = load_config(config_path)
        self.cfg = cfg
        self.catalog = Catalog(cfg.database)
        self.embedder = cfg.provider(cfg.embedding)
        self.generator = cfg.provider(cfg.generation)
        self.reranker = cfg.provider(cfg.reranking)
        self.candidate_k = candidate_k
        # stage 1：只有词法检索，不加载向量/重排/生成；缺省 Extractive 不调模型
        self.lexical = Engine(self.catalog, None, None, None, candidate_k=candidate_k)
        # stage 2：完整链路，与 ekb/api.py 的 Engine 参数同源，只是 candidate_k 更小
        self.full = Engine(
            self.catalog, self.embedder, self.generator, self.reranker,
            candidate_k=candidate_k,
        )

    def actor_for(self, token: str):
        """把 console 持有的 ekb token 换成 Principal；token 无效就抛 401。"""
        return self.cfg.authenticate(token)

    def stages(self, actor, workspace: str, question: str):
        """Yield (event, payload) tuples. 第一段一定先到，第二段可能迟到。"""
        started = time.perf_counter()
        try:
            fast = self.lexical.query(actor, workspace, question, "bm25")
        except KBError as exc:
            yield ("error", {"code": exc.code, "status": exc.status, "stage": "lexical"})
            return
        except Exception as exc:  # noqa: BLE001 - 词法这一段失败不该让整条请求死掉
            yield ("error", {"code": "CONSOLE.STREAM_LEXICAL", "detail": str(exc)[:200],
                             "stage": "lexical"})
            return
        yield ("citations", {
            "stage": "lexical",
            "status": fast.get("status"),
            "citations": fast.get("citations") or [],
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            "note": "这是词法检索先给的依据，最终以结论那条为准",
        })

        mid = time.perf_counter()
        try:
            full = self.full.query(actor, workspace, question, "auto")
        except KBError as exc:
            yield ("error", {"code": exc.code, "status": exc.status, "stage": "full"})
            return
        except Exception as exc:  # noqa: BLE001
            yield ("error", {"code": "CONSOLE.STREAM_FULL", "detail": str(exc)[:200],
                             "stage": "full"})
            return
        trace = dict(full.get("trace") or {})
        trace["candidate_k"] = self.candidate_k
        trace["stages_ms"] = {
            "lexical": round((mid - started) * 1000, 1),
            "full": round((time.perf_counter() - mid) * 1000, 1),
        }
        yield ("answer", {
            "stage": "full",
            "status": full.get("status"),
            "answer": full.get("answer", ""),
            "answer_mode": full.get("answer_mode"),
            "citations": full.get("citations") or [],
            "trace": trace,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        })


_LOCK = threading.Lock()
_CACHE: dict[str, QueryStreamer] = {}


def get_streamer(config_path: str) -> QueryStreamer:
    """One streamer per database path; building an Engine loads the catalog. """
    key = str(Path(config_path).resolve())
    with _LOCK:
        found = _CACHE.get(key)
        if found is None:
            found = QueryStreamer(key)
            _CACHE[key] = found
        return found
