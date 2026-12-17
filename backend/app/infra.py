"""HDFS、YARN 排名的查询契约。清单筛选、执行授权与 SQL 共用同一份定义。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    service: str
    entity_type: str
    selector: str
    primary: str
    related: tuple[str, ...]
    note: str

    @property
    def metrics(self) -> tuple[str, ...]:
        return (self.primary, *self.related)


HDFS = Profile(
    "HDFS-1",
    "ROLE",
    "datanode",
    "hdfs_write_block_avg_ms",
    ("hdfs_read_block_avg_ms", "hdfs_ack_rtt_ms"),
    "写块操作平均耗时的峰值，不能据此判定磁盘损坏或业务根因。",
)
YARN = Profile(
    "YARN-1",
    "QUEUE",
    "queue",
    "yarn_pending_mb",
    ("yarn_available_mb", "yarn_allocated_mb", "yarn_pending_containers", "yarn_apps_pending"),
    "等待分配的内存不等于集群缺内存。还要核对队列限制、申请规格和调度日志。",
)
PROFILES = {"hdfs_datanode_io": HDFS, "yarn_queue_pressure": YARN}
