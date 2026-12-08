# 系统设计文档（agri_prescribe_fsm）

## 1. 业务背景与目标

无人驾驶植保农机在田间作业时，地面调度平台或机载终端通过无线链路向执行控制器持续下发 Geo-Command 格式的变量施药处方流。无线链路分片不稳定，单条多字节中文地块名、浮点坐标或电子围栏多边形可能被任意字节边界切开，且田间水源保护区与周边养殖塘的禁喷围栏图在作业过程中可能发生紧急更新。

本系统将原始字节流转化为经过几何越界阻断与药量上限核准的可执行田间作业航线，重点保障以下工程属性：

1. **分块切分无关性**：无论同一处方字节流是整包到达、按随机小块到达还是逐字节到达，解码字符序列、词法偏移区间、状态机指令流与最终核准航线必须保持严格一致。
2. **有界内存处理**：每个农机会话使用带读游标的 `bytearray` 缓冲与列表聚合词素，限制单会话与全局缓冲字节上限，防止超长未闭合帧引发内存膨胀或重复拷贝。
3. **分级提交策略**：`#PLOT` 田块概览与 `#NOTE` 农情备注属于只读状态播报，完整解析后立即早吐以降低终端首帧延迟；`@ENTER`、`@SPRAY`、`@UTURN`、`@RETURN` 等直接影响行进与喷头开关的指令必须整块缓冲，完成几何与药量校验后再原子落盘。
4. **围栏版本一致性**：禁喷区围栏图更新采用乐观锁递增版本，活动农机会话绑定创建时的围栏版本；当新围栏发布或回滚生效时，旧版本会话中尚未提交的半截航线立即作废隔离，阻断基于陈旧电子围栏的误喷提交。

## 2. 分层架构与模块依赖（DAG）

系统由 8 个独立业务子包与 1 个顶层编排层组成，模块间严格遵循无环依赖，且跨模块仅通过 `__init__.py`、`contracts.py` 与 `service.py` 公开接口衔接：

```text
farmland_wal_store          utf8_field_decoder
   ▲       ▲   ▲                    ▲
   │       │   │                    │
tractor_stream_intake        geo_directive_lexer
           │                        ▲
           │                        │
           │                 spray_mission_fsm
           │                  ▲     ▲     ▲
           │                  │     │     │
           └─────────► nofly_zone_guard ◄─┤
                              ▲     ▲     │
                              │     │     │
                       outofbounds_quarantine
                                    ▲
                                    │
                            route_emit_arbiter
```

### 子包职责说明

- **`farmland_wal_store`**：基于 SQLite WAL 模式的持久化底座。维护电子围栏版本表（乐观锁版本切换与回滚）、药剂白名单与亩均红线目录、农机会话检查点、按幂等键去重的已提交航段台账以及隔离异常记录表。
- **`tractor_stream_intake`**：管理多台无人农机的并发输入会话。开立会话时读取当前生效的围栏版本号并写入会话绑定记录，通过有界 `bytearray` 与游标压实机制管理待消费字节，超限时拒绝入队并抛出背压异常。
- **`utf8_field_decoder`**：逐字节增量 UTF-8 解码器。在流起始位置识别并剥离跨块 UTF-8 BOM（`\xef\xbb\xbf`），跨分块拼接 2 至 4 字节中文/Emoji/组合字符，维护字符与字节双坐标映射；遇受损字节或混入的 GB18030 双字节序列时执行增量容错恢复并输出编码诊断。
- **`geo_directive_lexer`**：面向 Geo-Command 的增量词法扫描器。逐字符状态机处理 `#PLOT`/`#NOTE`/`@ENTER`/`@SPRAY`/`@UTURN`/`@RETURN` 指令前缀、转义字符串、带符号与下划线分组的浮点坐标、`[poly:...]` 区块及单行/嵌套多行注释，精确记录每个词素在解码原文中的 `[char_start, char_end)` 切片区间，并强制约束括号与注释嵌套深度。
- **`spray_mission_fsm`**：农事作业有限状态机与指令组装器。将词法流增量规约为强类型指令对象，校验 `IDLE -> PLOT_BOUND -> IN_FIELD <-> SPRAYING <-> TURNING -> RETURNED` 合法状态迁移，拦截越序喷洒、连续空转掉头循环、多边形坐标残缺与 EOF 半截指令，并在异常帧后按分号边界恢复续流。每条 `@SPRAY` 携带 `pre_spray_uturns` 快照；当裁决器最终拦下该喷洒时，编排器调用 `restore_uturn_streak` 还原连续掉头计数，使被拦喷洒不计入施药进展。
- **`nofly_zone_guard`**：计算几何与农艺安全核验模块。对 `@SPRAY` 多边形执行外包框初筛、射线法点面判定（含边界保守判定）、线段相交与共线重叠检测、多边形间距投影换算（米）及缓冲距校验，同时校验药剂白名单、亩均药量红线与单段总量上限，并核对会话围栏版本是否最新。
- **`outofbounds_quarantine`**：故障隔离与续流恢复器。对越界喷洒、超量处方、禁用药剂、非法状态迁移、词法/编码故障、截断尾包及旧围栏作废帧进行分级归档并持久化，输出恢复动作指令，确保单条坏帧不影响同一会话后续正常指令；连续故障达阈值时升级为 `HALT_SESSION`。另提供 `quarantine_safety_gate` 统一承接裁决器层的暂扣（`SPRAY_WITHHELD_PENDING_REVIEW`）与停机拒写（`SESSION_HALT_THRESHOLD_REACHED`）记录。
- **`route_emit_arbiter`**：早吐与缓冲校验裁决器。对信息类指令立即早吐但**不**复位任何告警计数；对动作类指令整块缓冲并在提交前二次核验最新围栏版本，通过后按幂等键原子写入 WAL 作业台账，未通过或版本过期的帧统一转入隔离台账。每个会话持有有界 O(1) 的 `_SessionSafety`（高危告警计数、暂扣布防位、停机锁存位）：两次高危喷洒告警之间无成功喷洒即布防暂扣门控；停机锁存后所有动作帧一律拒写；成功落盘喷洒或会话重新绑定会清空对应状态。

## 3. 跨模块状态与版本传播路径

1. 调度系统经 `farmland_wal_store.publish_fence_version` 或 `rollback_fence_version` 原子生成新围栏版本（严格校核 `expected_version`）。
2. `tractor_stream_intake.open_session` 将新开立的农机会话绑定至当前最新 `fence_version`，并写入会话表。
3. 处方字节依次流经 `utf8_field_decoder` -> `geo_directive_lexer` -> `spray_mission_fsm`，各阶段仅持有当前会话上下文。
4. `route_emit_arbiter` 在执行 `@SPRAY` 裁决时，通过 `nofly_zone_guard` 加载该会话绑定版本的围栏快照进行几何/药量判定，并在原子提交前再次向 `farmland_wal_store` 校验生效版本。
5. 一旦围栏图发生更新，编排器与裁决器立即触发 `invalidate_stale_sessions`，将所有绑定旧版本会话中未提交的半截航线与缓冲动作全部作废并记录到 `outofbounds_quarantine`，直到农机重新绑定新版本或开启新会话方可继续提交作业航段。

## 4. 持久化与并发安全

- SQLite 启用 `journal_mode=WAL`、`synchronous=NORMAL`、`foreign_keys=ON` 与 `busy_timeout=5000`，配合进程内 `RLock` 与 `BEGIN IMMEDIATE` 事务保障多线程 HTTP 服务下的原子写入。
- 所有测试均在 `tempfile.TemporaryDirectory()` 下创建独立数据库文件；CLI 默认将数据目录指向 `DATA_DIR` 环境变量或系统临时目录，保证代码目录只读挂载时仍可完整运行。
