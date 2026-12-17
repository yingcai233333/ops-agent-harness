# -*- coding: utf-8 -*-
"""MCP Server 的冒烟测试：直接说 JSON-RPC，不依赖客户端 SDK 的版本。

MCP 的 stdio 传输就是「一行一个 JSON-RPC 消息」，
所以用子进程 + 管道就能验证，比引一个客户端库更稳。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.bench_tool_batch import prepare_fixture  # noqa: E402

SERVER = str(Path(__file__).resolve().parent / "run_mcp.py")


def send(p, msg):
    p.stdin.write(json.dumps(msg) + chr(10))
    p.stdin.flush()


def read_until(lines, want_id, timeout=45):
    """一直读到拿到指定 id 的响应为止（中间可能有通知）。"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            line = lines.get(timeout=max(0, end - time.monotonic()))
        except Empty:
            return None
        if line is None:
            return None
        msg = json.loads(line)
        if msg.get("id") == want_id:
            return msg
    return None


def main() -> int:
    database, _, _ = prepare_fixture(warnings=0)
    docs = database.with_suffix(".kb")
    docs.mkdir()
    (docs / "fixture-hbase.md").write_text(
        "# RegionTooBusy\n"
        "RegionTooBusy 的合成演练先核对发生时间，再检查同一时间窗内的写入、内存占用和请求排队。"
        "应保存窗口起止、异常原文和节点身份，随后与前一窗口对比。"
        "确认变化来自相同服务和角色后，记录剩余证据缺口，并在测试报告中保存本轮结论。",
        encoding="utf-8",
    )
    (docs / "fixture-impala.md").write_text(
        "# Impala 查询\n"
        "查询演练根据执行计划检查数据分布、连接策略和谓词下推。"
        "每次只改一项配置，保留输入规模和执行计划，使用多次重复运行确认结果。"
        "执行前检查资源池配额，记录排队、运行和结果传输三段耗时，便于解释运行时间差异。",
        encoding="utf-8",
    )
    (docs / "fixture-hdfs.md").write_text(
        "# HDFS 存储\n"
        "存储演练检查副本计数、机架分布和可用容量。"
        "先按节点列出磁盘使用状态，再按文件类型统计分布，核对容量异常是否与数据迁移有关。"
        "演练结束检查副本分布和健康状态，将维护时间与容量曲线记录在同一份报告中。",
        encoding="utf-8",
    )
    fixture_env = {
        **os.environ,
        "OPS_AUTH_MODE": "none",
        "OPS_SHARED_DEPLOYMENT": "false",
        "OPS_RAG_RELEASE_MANIFEST": "",
        "OPS_RAG_DOCS_DIR": str(docs),
        "OPS_RAG_VECTOR_STORE": "chroma",
        "OPS_RAG_EMBEDDING_MODEL": str(docs / "missing-model"),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    }
    p = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-u", SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        env=fixture_env,
    )
    lines = Queue()

    def read_lines():
        for line in p.stdout:
            lines.put(line)
        lines.put(None)

    reader = Thread(target=read_lines, daemon=True)
    reader.start()
    ok = 0
    bad = 0

    def check(name, cond, detail=""):
        nonlocal ok, bad
        if cond:
            ok += 1
            print("  [PASS] " + name)
        else:
            bad += 1
            print("  [FAIL] " + name + ("  <- " + str(detail)[:200]))

    try:
        send(
            p,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "1.0"},
                },
            },
        )
        r = read_until(lines, 1)
        check("initialize 成功", r is not None and "result" in r, r)
        info = (r or {}).get("result", {}).get("serverInfo", {})
        check("服务名正确", info.get("name") == "ops-agent", info)

        send(p, {"jsonrpc": "2.0", "method": "notifications/initialized"})

        send(p, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        r = read_until(lines, 2)
        tools = [t["name"] for t in (r or {}).get("result", {}).get("tools", [])]
        # 工具数会随迭代增加，所以只校验「关键工具都在」，不写死总数。
        # 之前写死 5 个，加了 web_search/web_fetch 之后直接把测试搞挂了。
        check("至少有 5 个工具", len(tools) >= 5, tools)
        check("包含知识库检索", "kb_search" in tools, tools)
        check("包含联网检索", "web_search" in tools, tools)
        sch = next(
            (t for t in (r or {}).get("result", {}).get("tools", []) if t["name"] == "cm_tsquery"),
            {},
        )
        check("参数 schema 带过来了", "metric" in json.dumps(sch), str(sch)[:200])
        check("声明了结构化输出 schema", (sch.get("outputSchema") or {}).get("type") == "object")

        send(
            p,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "cm_cluster_health", "arguments": {"cluster": "demo-hot"}},
            },
        )
        r = read_until(lines, 3)
        result = (r or {}).get("result", {})
        text = "".join(c.get("text", "") for c in result.get("content", []))
        check("调用工具成功", "集群 demo-hot" in text, text[:150])
        check("返回带 evidence_id", "evidence_id" in text, text[:150])
        check(
            "文本与结构化结果一致",
            bool(text) and json.loads(text) == result.get("structuredContent"),
        )

        for number, name, cluster, expected in (
            (6, "hdfs_datanode_io", "demo-hot", "hdfs-DATANODE-12"),
            (7, "yarn_queue_pressure", "demo-archive", "root.etl"),
        ):
            send(
                p,
                {
                    "jsonrpc": "2.0",
                    "id": number,
                    "method": "tools/call",
                    "params": {
                        "name": name,
                        "arguments": {"cluster": cluster, "minutes": 60, "top_k": 1},
                    },
                },
            )
            response = read_until(lines, number)
            content = (response or {}).get("result", {}).get("structuredContent", {})
            items = content.get("data", {}).get("items", [])
            check(
                name + " 发现预期对象并返回证据",
                name in tools
                and len(items) == 1
                and items[0]["entity"] == expected
                and content["evidence_id"].startswith("infra:"),
                content,
            )

        send(
            p,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "kb_search",
                    "arguments": {"query": "RegionTooBusy 怎么处理", "top_k": 2},
                },
            },
        )
        r = read_until(lines, 4)
        text = ""
        if r and "result" in r:
            text = "".join(c.get("text", "") for c in r["result"].get("content", []))
        check("知识库工具可用", "kb:fixture-hbase:" in text, text[:150])
        send(
            p,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "cm_cluster_health",
                    "arguments": {"cluster": "no-fixture-access"},
                },
            },
        )
        r = read_until(lines, 5)
        result = (r or {}).get("result", {})
        check(
            "工具错误有显式标记和错误码",
            result.get("isError") is True
            and result.get("structuredContent", {}).get("code") == "FORBIDDEN",
        )
    finally:
        p.terminate()
        p.wait(timeout=5)
        reader.join(timeout=5)
        p.stdin.close()
        p.stdout.close()

    print()
    print("共 " + str(ok + bad) + " 项，通过 " + str(ok) + " 项，失败 " + str(bad) + " 项")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
