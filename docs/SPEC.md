# 协议与接口规范（agri_prescribe_fsm）

## 1. Geo-Command 流式处方单语法规范

处方流采用 UTF-8 编码（允许首部存在 3 字节 BOM `\xef\xbb\xbf`），由若干以英文分号 `;` 结束的指令组成，支持单行注释 `// ...` 与可嵌套多行注释 `/* ... */`。

### 1.1 指令集定义

| 指令 | 类别 | 提交策略 | 典型示例 |
|---|---|---|---|
| `#PLOT` | 田块概览 | 增量早吐 | `#PLOT id="P-301" name="东湾稻田🌾-3号" area_mu=42.5 crop="早稻" origin=(116.3205, 39.9102);` |
| `#NOTE` | 农情备注 | 增量早吐 | `#NOTE channel="weather" text="东南风 2.1m/s 适合低空作业";` |
| `@ENTER` | 进地就位 | 缓冲校核提交 | `@ENTER gate=(116.3205, 39.9102) heading=90.0 speed_mps=4.5;` |
| `@SPRAY` | 变量喷洒 | 缓冲几何+药量核准后提交 | `@SPRAY(chem="AZX-250", rate_ml_mu=38.5, nozzle="FLAT-02", swath_m=6.0, idemp="seg-01") [poly:(116.3210,39.9105),(116.3240,39.9105),(116.3240,39.9125),(116.3210,39.9125)];` |
| `@UTURN` | 地头掉头 | 缓冲校核提交 | `@UTURN pivot=(116.3240, 39.9125) radius_m=4.2 next_heading=270.0;` |
| `@RETURN` | 返航归库 | 缓冲校核提交 | `@RETURN dock=(116.3200, 39.9100) tank_flush=true;` |

### 1.2 词法与坐标约束

- 字符串使用双引号 `"` 包裹，支持转义序列 `\"`、`\\`、`\n`、`\t`、`\r` 及 `\uXXXX`。
- 数值支持正负号、小数点、科学计数法（`1e-3`）与下划线分组（`1_200.5`）。
- 坐标元组格式为 `(lon, lat)`，其中 `-180.0 <= lon <= 180.0` 且 `-90.0 <= lat <= 90.0`。
- `[poly:...]` 多边形区块至少包含 3 个不共线有效顶点（有效面积大于 0）。
- 括号与方括号最大嵌套深度默认为 12；嵌套块注释最大深度默认为 8。
- 任意词素均保留相对于解码后逻辑字符流的精确半开区间 `[char_start, char_end)`。

### 1.3 状态机合法迁移表

| 当前状态 | 允许指令 | 目标状态 | 说明 |
|---|---|---|---|
| `IDLE` | `#PLOT` | `PLOT_BOUND` | 绑定田块上下文 |
| `IDLE` | `#NOTE` | `IDLE` | 记录农情备注 |
| `PLOT_BOUND` | `@ENTER` | `IN_FIELD` | 农机驶入田块 |
| `PLOT_BOUND` | `#PLOT` / `#NOTE` | `PLOT_BOUND` | 切换或补充田块信息 |
| `IN_FIELD` | `@SPRAY` | `SPRAYING` | 启动变量施药航段 |
| `IN_FIELD` | `@UTURN` | `TURNING` | 地头转向 |
| `IN_FIELD` | `@RETURN` | `RETURNED` | 结束本块作业返航 |
| `SPRAYING` | `@SPRAY` / `@UTURN` / `@RETURN` | `SPRAYING` / `TURNING` / `RETURNED` | 连续作业、转向或返航 |
| `TURNING` | `@SPRAY` / `@UTURN` / `@RETURN` | `SPRAYING` / `TURNING` / `RETURNED` | 连续 `@UTURN` 超过上限即阻断 |
| `RETURNED` | `#PLOT` | `PLOT_BOUND` | 开启下一田块处方任务 |

## 2. 安全核验与隔离错误码

| 错误码 | 触发条件 | 恢复动作 |
|---|---|---|
| `NOFLY_ZONE_BREACH` | 喷洒多边形与禁喷区相交、包含或小于安全缓冲距 | 隔离当前 `@SPRAY` 并续流至下一分号 |
| `DOSAGE_REDLINE_EXCEEDED` | 亩均药量超过药剂上限或单段总药量超限 | 隔离当前 `@SPRAY` 并续流 |
| `ILLEGAL_CHEMICAL_CODE` | 药剂代码不在白名单或已被列为禁用 | 隔离当前 `@SPRAY` 并续流 |
| `STALE_FENCE_VERSION_INVALIDATED` | 会话绑定围栏版本落后于当前生效版本 | 作废旧版未提交半截航线，需重新绑定版本 |
| `ILLEGAL_STATE_TRANSITION` | 指令违反状态机合法迁移表 | 隔离违规帧并保持当前安全状态 |
| `REPEATED_UTURN_CYCLE` | 连续无施药进展的 `@UTURN` 超过次数阈值（被安全裁决器拦下的 `@SPRAY` 不算施药进展，不会重置连续掉头计数） | 隔离多余转向帧并续流 |
| `INVALID_POLYGON_COORDS` | 坐标越界、顶点不足或退化零面积多边形 | 隔离畸形帧并按分号续流 |
| `TRUNCATED_DIRECTIVE_EOF` | EOF 时存在未闭合指令、注释、字符串或残缺坐标 | 刷出并隔离残缺尾帧 |
| `NESTING_DEPTH_EXCEEDED` | 括号/方括号或注释嵌套深度超限 | 隔离超深片段并跳转至下一分号 |
| `ENCODING_RECOVERY_WARNING` | 非法 UTF-8 字节或混入 GB18030 字节序列 | 记录诊断并继续解码后续流 |
| `SPRAY_WITHHELD_PENDING_REVIEW` | 两次高危喷洒告警之间仅出现合规掉头等无喷洒进展帧时，下一条喷洒令被暂扣待人工复核 | 隔离当前 `@SPRAY` 并续流，直到出现已落盘喷洒或重新绑定会话 |
| `SESSION_HALT_THRESHOLD_REACHED` | 会话连续故障达到停机阈值后，后续任何动作类指令（含原本合规的喷洒）一律拒绝落盘 | 隔离动作帧并保持停机，需重新绑定会话方可恢复 |

### 2.1 安全裁决联动语义

- **喷洒进展才算掉头清零**：FSM 在语法层面对 `@SPRAY` 仅做*临时*清零；若该喷洒随后被禁喷区几何、药量红线、禁用药剂、旧围栏版本或暂扣门控拦下，编排器会通过 `restore_uturn_streak(pre_spray_uturns)` 还原连续掉头计数，确保被拦喷洒不能让下一次 `@UTURN` 获批。
- **信息帧不清告警**：`#PLOT` / `#NOTE` 仍即时早吐，但不调用清洁帧复位，同机连续高危告警与连续故障计数保持不变。
- **高危告警与暂扣门控**：裁决器按会话维护“距上次成功喷洒的高危告警数”（有界 O(1) 状态）。禁喷区/缓冲距越界、非法药剂、药量超限、旧围栏版本等被拦 `@SPRAY` 均计为一次高危告警；累计到第 2 次且其间没有任何成功落盘喷洒时，布防暂扣门控，此后所有 `@SPRAY` 在几何/药量核验之前即以 `SPRAY_WITHHELD_PENDING_REVIEW` 暂扣，直到一次喷洒成功落盘或会话重新绑定。
- **停机即拒写**：隔离服务把连续故障升级为 `HALT_SESSION` 时，裁决器锁存停机标志；此后动作类指令直接返回 `SESSION_HALT_THRESHOLD_REACHED`，不再写入 WAL 航线台账（信息帧仍可早吐）。重新绑定会话会清空停机标志、高危告警计数与暂扣门控。
- **坏帧快速续喷**：单条坏帧仅隔离自身并按分号续流；仅 1 次高危告警不会布防暂扣，紧随其后的合规喷洒正常核准落盘。

## 3. CLI 子命令契约

所有子命令统一输出 JSON 对象（`ok: true/false`）并通过退出码表达成功与否：

- `python3 -m agri_prescribe_fsm.cli demo [--data-dir PATH]`：初始化默认水源/养殖塘禁喷区，演示正常早吐、越界阻断、围栏升级作废旧版半截航线与续流提交完整流程。
- `python3 -m agri_prescribe_fsm.cli bench [--items 600] [--data-dir PATH]`：执行批量流式处方压测，输出总耗时（`elapsed_ms`）、吞吐（`directives_per_sec`）、P95 帧时延（`p95_ms`）与 `tracemalloc` 峰值内存（`peak_memory_kb`）。
- `python3 -m agri_prescribe_fsm.cli fuzz [--seed 42] [--iterations 40] [--data-dir PATH]`：执行 1 字节/随机分块/整包三态严格等价验证、BOM/GB18030 混编注入、截断尾包与超深嵌套恢复校验。
- `python3 -m agri_prescribe_fsm.cli serve [--host 0.0.0.0] [--port 8000] [--data-dir PATH]`：启动标准库多线程 HTTP 服务。

## 4. HTTP API 契约

| 方法与路径 | 说明 |
|---|---|
| `GET /healthz` | 服务健康检查，返回活动围栏版本与存储状态 |
| `GET /routes` | 列出所有已注册 API 路由清单 |
| `GET /api/v1/fences` | 查询当前生效与历史电子围栏版本列表 |
| `POST /api/v1/fences` | 发布新围栏版本或回滚历史版本（需携带 `expected_version` 乐观锁），自动作废过期会话半截航线 |
| `POST /api/v1/sessions` | 为指定农机创建绑定当前围栏版本的流式会话 |
| `GET /api/v1/sessions/<session_id>` | 查询会话状态、绑定围栏版本、水位与统计 |
| `POST /api/v1/sessions/<session_id>/chunks` | 喂入处方流文本或 Base64 字节分片（可选 `eof: true`），返回早吐事件、核准航段与隔离记录 |
| `POST /api/v1/sessions/<session_id>/rebind` | 将已因围栏升级失效的会话重新绑定至最新生效围栏版本 |
| `GET /api/v1/routes/committed` | 按会话或全部查询已核准提交的田间作业航线 |
| `GET /api/v1/quarantine` | 按会话或全部查询已隔离的越界、超量或畸形处方记录 |
