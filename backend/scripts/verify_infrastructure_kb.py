"""用新造的 HDFS 和 YARN 案例核验本机 Milvus 的双路检索及范围过滤。"""

import argparse
import os
from datetime import date
from pathlib import Path
from uuid import uuid4

from app.core.config import get_settings
from app.rag.archive_metadata import ArchiveMetadata
from app.rag.embedder import Embedder
from app.rag.native_milvus import NativeMilvus
from app.rag.release import Release, milvus_client
from app.rag.splitter import split_markdown

from scripts.release_kb import evaluate

CLUSTER = "cdp-demo"
DOCUMENTS = {
    "HDFS": "# HDFS 写入排查\nHDFS-WRITE-420 写块平均耗时上升。核对同一时刻的读块和 ACK。",
    "YARN": "# YARN 队列排查\nYARN-WAIT-512 待分配内存上升。核对队列限制及容器申请规格。",
}


def verify(model_dir: Path) -> None:
    if not model_dir.is_dir():
        raise FileNotFoundError("请用 --model 指向本地 bge-m3 目录")
    os.environ["OPS_MILVUS_URI"] = "http://127.0.0.1:19530"
    get_settings.cache_clear()
    chunks = []
    archives = {}
    for component, markdown in DOCUMENTS.items():
        doc_id = "archive-" + component.lower()
        chunks.extend(split_markdown(markdown, doc_id, version=2))
        archives[doc_id] = ArchiveMetadata(
            doc_key=uuid4().hex,
            version=1,
            category="incident",
            component=component,
            effective_on=date.today(),
            clusters=[CLUSTER],
        )
    # 正反例只改变一个条件。即使检索词完全一致，组件或集群不符也不能命中。
    cases = []
    for component, query in (("HDFS", "HDFS-WRITE-420 写块"), ("YARN", "YARN-WAIT-512 队列")):
        correct = dict(
            component=component,
            clusters=[CLUSTER],
            query=query,
            expected="archive-" + component.lower(),
        )
        other = "YARN" if component == "HDFS" else "HDFS"
        cases.extend(
            [
                correct,
                dict(correct, component=other, expected=None),
                dict(correct, clusters=["cdp-other"], expected=None),
            ]
        )

    name = "ops_kb_" + uuid4().hex
    release = Release(
        collection=name,
        scope="infra_verify",
        embedding=model_dir.name,
        rows=len(chunks),
        dense_min=0.55,
        archives=archives,
    )
    encoder = Embedder(str(model_dir.resolve()), "cpu", local_only=True)
    vectors = encoder.encode([chunk.embed_text for chunk in chunks])
    queries = encoder.encode([case["query"] for case in cases])
    with milvus_client() as client:
        if client.has_collection(name):
            raise RuntimeError("随机集合重名，停止验证")
        store = NativeMilvus(client, name)
        store.create(vectors.shape[1])
        try:
            store.add_snapshot(chunks, vectors, scope=release.scope, snapshot=1)
            store.flush()
            report = evaluate(store, release, cases, queries)
            for row in report:
                print(
                    row["query"], row["component"], row["clusters"], row["actual_top3"], row["pass"]
                )
            if not all(row["pass"] for row in report):
                raise RuntimeError("组件召回或集群隔离失败")
        finally:
            # 仅删除本进程创建的随机集合，绝不更新线上或本地的发布指针。
            client.drop_collection(name)
        if client.has_collection(name):
            raise RuntimeError("临时集合未清理")
        print("Milvus", client.get_server_version(), "已清理本轮集合", name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    verify(parser.parse_args().model)
