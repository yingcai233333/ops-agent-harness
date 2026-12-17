"""RAG：切分、索引、检索、融合。

检索模块分工：
  types.py     数据结构
  splitter.py  标题感知切分 + 上下文前缀
  bm25.py      稀疏检索（jieba 分词）
  embedder.py  稠密向量（bge-m3）
  store.py     向量库抽象（本地 Chroma / 生产 Milvus）
  fusion.py    倒数排名融合（RRF）
"""
