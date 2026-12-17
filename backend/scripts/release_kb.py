"""评测并发布一个知识库范围，或回滚到上一个集合。"""

import argparse
import json
from datetime import date
from pathlib import Path
from uuid import uuid4

from app.core.config import get_settings
from app.rag.embedder import Embedder
from app.rag.native_milvus import NativeMilvus
from app.rag.release import (
    Release,
    active_release,
    clean_retired,
    milvus_client,
    promote,
    relevant_hits,
    rollback,
)
from app.rag.splitter import split_markdown


def evaluate(store, release, cases, vectors):
    report = []
    for case, vector in zip(cases, vectors, strict=True):
        as_of = date.fromisoformat(case["as_of"]) if case.get("as_of") else None
        hits = relevant_hits(
            store,
            case["query"],
            vector,
            release,
            10,
            3,
            clusters=case.get("clusters", []),
            component=case.get("component", ""),
            component_version=case.get("component_version", ""),
            as_of=as_of,
        )
        actual = [hit.extra["doc_id"] for hit in hits]
        expected = case["expected"]
        passed = (bool(actual) and expected == actual[0]) if expected else not actual
        report.append({**case, "actual_top3": actual, "pass": passed})
    return report


def publish(client, path, scope, docs, cases, dense_min, *, include_archives: bool = False):
    settings = get_settings()
    model = Path(settings.rag_embedding_model)
    if not model.is_dir():
        raise ValueError("请先准备已固定版本的本地 embedding 模型")
    if not any(case["expected"] for case in cases) or not any(
        case["expected"] is None for case in cases
    ):
        raise ValueError("评测必须包含可回答查询和无匹配查询")
    active = active_release(path, scope)
    chunks = []
    archives = {}
    for file in sorted(docs.glob("*.md")):
        if file.stem.startswith("archive-"):
            raise ValueError("archive- 前缀留给数据库审核记录")
        chunks.extend(split_markdown(file.read_text(encoding="utf-8"), file.stem, version=2))
    if include_archives:
        from app.knowledge.service import approved

        for key, (markdown, metadata) in approved(scope).items():
            chunks.extend(split_markdown(markdown, key, version=2))
            archives[key] = metadata
        if archives and not any(case["expected"] in archives for case in cases):
            raise ValueError("归档发布评测至少包含一条应命中已审核文档的查询")
    release = Release(
        collection="ops_kb_" + uuid4().hex,
        scope=scope,
        embedding=model.name,
        rows=len(chunks),
        dense_min=dense_min,
        archives=archives,
    )
    embedder = Embedder(str(model), settings.rag_embedding_device, local_only=True)
    vectors = embedder.encode([chunk.embed_text for chunk in chunks])
    queries = embedder.encode([case["query"] for case in cases])
    store = NativeMilvus(client, release.collection)
    store.create(vectors.shape[1])
    try:
        for start in range(0, len(chunks), 128):
            store.add_snapshot(
                chunks[start : start + 128], vectors[start : start + 128], scope=scope, snapshot=1
            )
        store.flush()
        count = client.query(
            release.collection,
            filter=store._filter(scope, 1),
            output_fields=["count(*)"],
            consistency_level="Strong",
            timeout=15,
        )
        if count != [{"count(*)": len(chunks)}]:
            raise RuntimeError(f"发布集合的记录数与预期不匹配，预期 {len(chunks)}")
        report = evaluate(store, release, cases, queries)
        if any(not row["pass"] for row in report):
            print(json.dumps(report, ensure_ascii=False, indent=2))
            raise ValueError("评测存在错召回或漏召回，发布指针未切换")
    except Exception:
        client.drop_collection(release.collection, timeout=15)
        raise
    # 写指针失败时保留候选集合，避免清理其他进程可能已读到的指针。
    promote(path, release, expected_collection=active.collection if active else "")
    return {"release": release.model_dump(mode="json"), "cases": report}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    stage = commands.add_parser("publish")
    stage.add_argument("--scope", required=True)
    stage.add_argument("--docs", required=True, type=Path)
    stage.add_argument("--cases", required=True, type=Path)
    stage.add_argument("--dense-min", type=float, required=True)
    stage.add_argument(
        "--include-archives", action="store_true", help="同时发布应用库内已审核的归档版本"
    )
    back = commands.add_parser("rollback")
    back.add_argument("--scope", required=True)
    clean = commands.add_parser("cleanup")
    clean.add_argument("--grace-seconds", type=int, default=300)
    args = parser.parse_args()
    if args.command == "rollback":
        output = rollback(args.manifest, args.scope).model_dump(mode="json")
    else:
        with milvus_client() as client:
            if args.command == "publish":
                cases = json.loads(args.cases.read_text(encoding="utf-8"))
                output = publish(
                    client,
                    args.manifest,
                    args.scope,
                    args.docs,
                    cases,
                    args.dense_min,
                    include_archives=args.include_archives,
                )
            else:
                output = {
                    "removed": clean_retired(
                        args.manifest, client, grace_seconds=args.grace_seconds
                    )
                }
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
