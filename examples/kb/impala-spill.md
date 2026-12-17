---
title: Impala慢查询与磁盘溢写
source: examples/kb/impala-spill.md
---
# Impala慢查询

## 查询时间花在哪里

按query_id区分准入等待与实际执行。先比对同资源池同时段的查询，查看排队时长、扫描量和返回行数。若大量请求同时排队，先核对并发和资源池配额。

## Broadcast Join与Spill

出现spill时，对照执行计划的构建侧估算与Profile里的实际行数。表统计信息缺失可能让优化器低估广播数据量，也可能是数据倾斜让少数执行节点耗尽内存。只看到内存超限，无法确定是哪一种。
