# 初始结构

`src/models/tables.py` 定义初始关系结构。API 启动时显式创建演示库的表；此版本只包含初始 schema。需要在已有部署升级表结构时，应单独引入版本化迁移。

## 镜头索引补建（新增表）

镜头号检索功能新增两张表，由启动时的 `schema.create_all` 在空库上自动创建：

- `shot_review_index`：已签署证据的镜头级索引。每个证据的每个镜头、每类条目（`published` 发布版 / `stale` 补单引用版）一行；唯一约束 `uq_shot_index_evidence_shot_type (evidence_id, shot_id, entry_type)` 保证重试补建不重复记裁决，查找索引 `(shot_id, entry_type)` 支撑按镜头号检索。
- `shot_index_backfill`：单行补建进度表（固定 `id = 1`），记录状态、证据 id 游标 `last_evidence_id`、令牌 `attempt_token` 与心跳 `started_at`，支持中断后重新领取续跑。

对已有数据的部署：表结构升级后，调用 `POST /api/shot-index/backfill`（经办员）或等待 worker 轮询即可从游标 0 分批回填；补建期间签署的证据在签署事务内直接入索引，无需等待补建。
