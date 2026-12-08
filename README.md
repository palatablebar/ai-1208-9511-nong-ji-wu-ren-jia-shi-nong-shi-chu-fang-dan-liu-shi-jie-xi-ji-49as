> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# agri_prescribe_fsm

农机无人驾驶农事处方单流式解析与禁喷区越界阻断引擎（Python 3.11 纯标准库）。

面向无人植保农机终端的 Geo-Command 流式变量施药处方单，实现跨字节/跨分块增量词法与协议状态机解析、水源与敏感地块电子围栏多边形越界阻断、亩均药量红线核验、田块概览早吐与喷头启停指令整块缓冲校核裁决，以及基于 SQLite WAL 的禁喷区围栏版本与幂等作业航线持久化。

## 核心能力

- **任意分块流式解析等价**：支持 1 字节逐字节切分、随机小块切分与整包输入三种喂流方式，在中文地块名、Emoji/组合字符、UTF-8 BOM、多行嵌套注释与跨块浮点坐标场景下保持逐事件与字符区间偏移一致。
- **有界流式缓冲与多机隔离**：按农机会话独立维护有界字节缓冲区与字符水位，拒绝超限滞留并提供背压错误反馈，避免字符串反复拼接引发的平方级开销。
- **早吐与缓冲校核分级裁决**：`#PLOT` 田块概览与 `#NOTE` 农情备注完整后立即增量早吐；`@SPRAY`、`@ENTER`、`@UTURN`、`@RETURN` 等执行类指令整块缓冲并通过禁喷区几何与药量核准后原子提交。
- **电子围栏版本联动失效**：禁喷区电子围栏图更新或回滚采用乐观锁版本递增，自动作废并隔离旧版本农机会话中尚未提交的半截航线，阻断陈旧围栏下的脏提交。
- **异常帧隔离与续流恢复**：越界处方、超限药量、非法药剂代码、非法状态转移、截断尾包与编码异常均进入隔离台账并按分号安全边界续流，不污染同一流中的后续有效航段。

## 模块布局

```text
src/agri_prescribe_fsm/
├── farmland_wal_store/      # SQLite WAL 电子围栏版本、会话断点与幂等作业台账
├── tractor_stream_intake/   # 农机流接入、多会话隔离与有界缓冲限额
├── utf8_field_decoder/      # 跨块 UTF-8 解码、BOM 剥离与非法字节容错
├── geo_directive_lexer/     # Geo-Command 坐标、前缀与嵌套注释增量词法扫描器
├── spray_mission_fsm/       # 进地/变量喷洒/掉头/返航农事协议状态机
├── nofly_zone_guard/        # 禁喷区多边形几何相交/缓冲距判定与药量红线校验
├── outofbounds_quarantine/  # 越界/截断/非法药剂隔离与续流恢复控制
├── route_emit_arbiter/      # 田块概览早吐 vs 喷头动作整块校核原子裁决
├── coordinator.py           # 端到端流式编排器与对拍/压测入口
├── cli.py                   # demo / bench / fuzz / serve 命令行入口
└── http_api.py              # 标准库 ThreadingHTTPServer HTTP API
```

## 快速运行

本项目仅依赖 Python 3.11 标准库，无需安装任何第三方包。

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行端到端业务演示（输出结构化 JSON）
PYTHONPATH=src python3 -m agri_prescribe_fsm.cli demo

# 运行吞吐、P95 时延与峰值内存基准
PYTHONPATH=src python3 -m agri_prescribe_fsm.cli bench --items 600

# 运行随机切分等价、截断与异常字节对抗验证
PYTHONPATH=src python3 -m agri_prescribe_fsm.cli fuzz --seed 42 --iterations 40

# 启动 HTTP API 服务（默认端口 8000）
PYTHONPATH=src python3 -m agri_prescribe_fsm.cli serve --host 0.0.0.0 --port 8000
```

## Docker Compose 部署

```bash
docker compose up -d --build
curl http://127.0.0.1:18340/healthz
curl http://127.0.0.1:18340/routes
docker compose down --remove-orphans
```

详细架构与接口规范见 [docs/DESIGN.md](docs/DESIGN.md) 与 [docs/SPEC.md](docs/SPEC.md)。
