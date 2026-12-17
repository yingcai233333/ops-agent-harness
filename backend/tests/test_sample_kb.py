"""用网页和评测的完整问句检查本机示例，离线运行，无需模型或向量服务。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from app.agent.router import classify
from app.core.config import Settings
from app.eval.runner import Outcome, judge
from app.eval.scenarios import SCENARIOS
from app.rag.kb import KnowledgeBase
from app.rag.store import MilvusStore

ROOT = Path(__file__).resolve().parents[2]


def local_kb(directory: str = "") -> KnowledgeBase:
    settings = Settings(_env_file=None, rag_docs_dir=directory, rag_vector_store="chroma")
    with patch("app.rag.kb.get_settings", return_value=settings):
        return KnowledgeBase()


class SampleRunbookTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kb = local_kb()

    def test_example_queries(self):
        queries = {
            "HDFS ACK": "hdfs-write",
            "YARN 资源等待": "yarn-pending",
            "RegionTooBusyException": "hbase-writes",
            "Impala Spill": "impala-spill",
        }
        for question, document in queries.items():
            with self.subTest(question=question):
                hits = self.kb.search_sparse(question, top_k=1)
                self.assertTrue(hits)
                self.assertEqual(hits[0].chunk_id.split(":")[0], document)

    def test_web_questions_find_an_answer_in_the_first_hit(self):
        examples = ROOT / "web" / "src" / "knowledgeExamples.json"
        questions = json.loads(examples.read_text(encoding="utf-8"))
        # 命中文档标题还不够，第一段要包含能用来回答问题的正文。
        clues = {
            "hbase-writes": "memstore_size_mb",
            "hdfs-write": "同一采样点",
            "impala-spill": "Profile",
            "yarn-pending": "不同的调度器",
        }
        self.assertEqual(set(questions), set(clues))
        for doc, sample in questions.items():
            with self.subTest(label=sample["label"]):
                query = sample["q"]
                self.assertEqual(classify(query), "knowledge")
                hits = self.kb.search_sparse(query, top_k=1)
                self.assertTrue(hits)
                first = hits[0].to_public()
                self.assertEqual(first["source"], f"examples/kb/{doc}.md")
                self.assertIn(clues[doc], first["text"])
                self.assertTrue(first["evidence_id"].startswith(f"kb:{doc}:"))

    def test_every_example_section_is_searchable(self):
        expected = set()
        for path in (ROOT / "examples" / "kb").glob("*.md"):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith("## "):
                    expected.add((path.stem, line[3:].strip()))
        actual = {(c.doc_id, c.heading_path.split("/")[-1]) for c in self.kb.chunks}
        self.assertTrue(expected)
        self.assertEqual(actual, expected)

    def test_eval_requires_the_right_runbook_even_when_two_are_visible(self):
        cases = [sc for sc in SCENARIOS if sc.category == "kb"]
        self.assertTrue(cases)
        for sc in cases:
            with self.subTest(case=sc.id):
                self.assertEqual(classify(sc.question), "knowledge")
                self.assertEqual(sc.must_call, ["kb_search"])
                hits = self.kb.search_sparse(sc.question, top_k=1)
                self.assertTrue(hits)
                right = hits[0].to_public()["evidence_id"]
                doc = hits[0].chunk_id.split(":")[0]
                wrong = next(c for c in self.kb.chunks if c.doc_id != doc)
                other = "kb:" + wrong.chunk_id
                trace = [{"tool": "kb_search", "result": {"evidence_ids": [right, other]}}]
                for ref, expected in [(right, True), (other, False)]:
                    out = Outcome(sc.id, sc.category, sc.question, tools_called=["kb_search"])
                    final = {"root_cause": hits[0].text, "evidence": [ref]}
                    result = judge(sc, out, final, [ref], trace)
                    self.assertEqual(result.ok, expected, result.failed_checks)

    def test_empty_example_store_needs_no_embedding_model(self):
        kb = local_kb()
        with patch("app.rag.kb.ChromaStore") as store, patch("app.rag.kb.Embedder") as model:
            store.return_value.count.return_value = 0
            hits = kb.search("HDFS ACK", top_k=1)
            store.assert_called_once_with(kb.chroma_path, collection="kb_examples_v2")
            model.assert_not_called()
            self.assertEqual(hits[0].channel, "sparse")

    def test_custom_directory_keeps_existing_ids_and_collection(self):
        with TemporaryDirectory() as directory:
            sample = Path(directory) / "manual.md"
            sample.write_text("# Guide\n\n" + "data " * 30, encoding="utf-8")
            kb = local_kb(directory)
            self.assertEqual([c.chunk_id for c in kb.chunks], ["manual:0"])
            self.assertEqual(kb.collection, "kb_chunks")

    def test_index_reset_requires_explicit_request(self):
        kb = local_kb()
        store = kb._store = Mock()
        kb._embedder = Mock()
        store.count.return_value = 0
        kb.build(progress=False)
        store.add.assert_called_once()
        store.reset.assert_not_called()

        store.count.return_value = 8
        with self.assertRaises(ValueError):
            kb.build(progress=False)
        store.reset.assert_not_called()
        store.add.assert_called_once()
        kb.build(progress=False, reset=True)
        store.reset.assert_called_once()

    def test_milvus_stats_failure_stops_index_writes(self):
        kb = local_kb()
        # 走真实计数逻辑，替换客户端以保证测试不会连接到任何已有集合。
        store = kb._store = MilvusStore.__new__(MilvusStore)
        store.name = "test_only"
        store.client = Mock()
        stats = store.client.get_collection_stats
        stats.side_effect = [TimeoutError(), {}]
        for error in (TimeoutError, KeyError):
            with self.assertRaises(error):
                kb.build(progress=False)
        store.client.drop_collection.assert_not_called()
        store.client.insert.assert_not_called()
