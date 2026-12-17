"""Check the repository examples with real segmentation and sparse search, offline."""

from pathlib import Path
from unittest import TestCase

from app.rag.bm25 import BM25Index
from app.rag.splitter import split_all


class SampleRunbookTests(TestCase):
    def test_example_queries(self):
        docs = Path(__file__).resolve().parents[2] / "examples" / "kb"
        index = BM25Index(split_all(docs))
        queries = {
            "HDFS ACK": "hdfs-write",
            "YARN 资源等待": "yarn-pending",
            "RegionTooBusyException": "hbase-writes",
            "Impala Spill": "impala-spill",
        }
        for question, document in queries.items():
            with self.subTest(question=question):
                hits = index.search(question, top_k=1)
                self.assertTrue(hits)
                self.assertEqual(hits[0].chunk_id.split(":")[0], document)
