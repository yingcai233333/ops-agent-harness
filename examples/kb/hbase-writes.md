---
title: HBase写入受阻与Region热点
source: examples/kb/hbase-writes.md
---
# HBase写入受阻

## RegionTooBusyException与MemStore

收到Over memstore limit时，先固定故障时间窗。在同一RegionServer上对照memstore_size_mb、rpc_queue_len、写入请求速率和重试日志。查看异常是否集中在同一表或Region，避免只从一条错误消息判定热点。

## 怎样排除其他解释

Region数量接近并不代表写入均衡。可按Region比较写入速率，再核查刷盘积压和HDFS写块延迟。只有节点汇总指标时，应把RowKey倾斜列为待验证假设。请求已恢复也要检查队列是否回落和上游是否仍有写入。
