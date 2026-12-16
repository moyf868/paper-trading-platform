# 真实 Binance 行情接入

> 本页记录最初数据接入过程。当前服务器已接通两市场，并采用[全班固定 PM 课程规则](23-fixed-course-pm.md)；本机出口限制不代表服务器接口状态。

[返回总览](../README.md) · [数据中心页面](16-data-center-ui.md) · [数据规范](07-data-center.md)

2026-12-07：8000 客户端已切到独立的真实行情库。下表保留首次行情接入的检查结果；后续已打通真实 Alpha 网页提交与教师账本同步，最新开放范围、停服状态与剩余 PM 工作以 [18 本轮实现与验收](18-pm-alpha-execution.md) 为准。

| 本机实测 | 结果 |
|---|---|
| Alpha USDT 币池 | API 返回 291 个 `TRADING` 产品，逐个采集，没有手工选币白名单 |
| 初次 24h 归档 | 已保存 6,979 个产品小时；290 / 291 个产品有最新小时，`ALPHA_740USDT` 的缺口保留为空 |
| Alpha 盘口 | `fullDepth` 实测成功，真实单份盘口完成逐档试算并保存哈希；仅诊断，未产生学生订单或账本 |
| USDT 永续 | 代码覆盖 `TRADING + PERPETUAL + quoteAsset=USDT + marginAsset=USDT`；本机出现 HTTP 451 / TLS 连接失败，尚未实测成功 |
| 服务器联调 | 用户确认服务器可访问永续 API，部署后在那里验证；本机不换测试网、不改出口来绕过限制 |
| 数据隔离 | `data/live.db` 与 `data/live-evidence/`；旧 `sandbox.db` 和旧账本保留，未导入真实环境 |

上述数量是本次检查时点的结果，之后以两端数据中心显示为准。[实际 API 探测结果](../qa/binance-live-probe.json) · [本地 HTTP 与数据隔离验证](../qa/live-market-check.json)

## 每小时怎样更新

```mermaid
flowchart LR
  A[UTC 整点 / 启动恢复] --> B[分别发现 Alpha 和永续币池]
  B --> C[检查数据库中的已存小时]
  C --> D[请求缺失的已收盘 1h K线]
  D --> E[校验时点和 OHLC / 保留原字段]
  E --> F[gzip 原件 + SHA256 + 产品小时索引]
  F --> G[两端立即可查看]
  F --> H[按配置的市场发布完整币池清单]
  H --> I[有最新小时且规则就绪：可提交]
  H --> J[缺数据或费率：保留产品并标零目标限制]
```

- 首次默认补最近 24 小时；每次从数据库寻找缺失区间，按最多 499 根分批补采。正常下一小时只请求新增小时。停机后继续补历史，已存时段不重复写。
- Alpha 保存 API 原始 K 线数组；永续同时保存成交 K 线和标记价格 K 线。保留 OHLC、量额、笔数、主动买量等所有返回列，精度不转为浮点；不从链上当前观察值伪造历史 OHLC。
- 原件保存请求/返回时间、端点、产品和小时，落盘后才提交数据库索引。市场目录、小时原件引用均有追加写保护；唯一约束防止重复产品小时。
- 每轮保存采集进度与心跳。同一数据库只允许一个活跃采集批次；心跳超时后新批次接管，旧批次不能继续提交。小时归档对学生只读。
- 失败批次等 60 秒再补采，连续 5 轮失败才告警。429/418 仍遵守服务端等待时间，451 明确报不可用。**单个目标的执行盘口仍只请求一次**。
- 一个市场失败不会阻止另一个市场已存行情展示。本机配置仅 Alpha；配置内各市场发现成功后发布保留全部产品的清单，缺小时或已核实规则的产品标明原因、只接受零目标。重启可复用未超过一小时的真实目录与观察原件，不延长其时间戳。`not_ready` 时可查输入；`outage` 拒绝业务读取/操作。

Alpha 的代币元数据（链、地址、市值、流动性、持有人等）另外保存为有时间戳的当前观察原件。资金费接口仍是独立事件来源，不能用 1h K 线代替实际结算事件；持续资金费入账调度尚未贯通。

## 收到信号的真实盘口路径

| 环节 | 实现与限制 |
|---|---|
| 行情来源 | live 服务固定使用 `Binance`，代码拒绝注入 `SandboxMarket`；失败没有合成行情回退 |
| 请求 | Alpha `fullDepth` / 永续 `depth`，`limit=1000`；无额外人为延迟、无二次参考盘口 |
| 计算 | 同一份盘口算中间参考价、目标数量差和逐档试算；深度不足整笔零成交 |
| 留证 | 买单留 ask 使用前缀、卖单留 bid 使用前缀；原量、此前消费、买一卖一、来源更新 ID、时点和手续费版本 |
| 当前开放状态 | 服务器已开放公网 HTTPS，已核实输入的 Alpha 支持现金交易；PM 后台结算与风险订单路径已补充，公共规则输入、最大负余额及清算接管仍待完成，见 [最新状态](21-pm-runtime-and-public-access.md)。早期本机停服记录不代表当前服务器状态 |

`probe` 只做真实盘口读取和逐档试算，生成标注 `connectivity_probe_not_execution` 的诊断证据，不修改学生资金，也不展示为学生的成交记录。

## 本机启动与服务器验证

本机双击 [start-backend.cmd](../start-backend.cmd)，或：

```powershell
.venv\Scripts\python.exe -m paper.cli live-local --port 8000
```

该命令仅绑定本机，同时启动小时采集与执行线程；复用 [开发登录文件](../private/sandbox-login.json) 中现有 `@example.test` 身份。新建账户从 10,000 USDT 空仓开始、默认提交关闭；本轮已为 DEV001 打开测试提交并留下真实 Alpha 模拟成交。不复制旧合成账本，不导入 45 名真实学生。旧行情故障的自动恢复条件见[可靠性与故障停服](11-reliability-and-recovery.md)。

服务器使用 Python 3.12、PostgreSQL、持久化证据卷和 HTTPS，环境配置见 [.env.example](../.env.example)。原数据库部署升级时先备份，运行 `init` 创建新增的行情索引表，不改写已有账本：

```bash
python -m paper.cli init
python -m paper.cli probe
python -m paper.cli collect-hour --history-hours 24
python -m paper.cli verify-evidence
# 后续由进程管理器保持单个 collector 常驻
python -m paper.cli collector
# API 单独进程；正式交易仍受就绪检查约束
python -m paper.cli serve --host 0.0.0.0 --port 8000
```

Docker 部署使用：

```bash
docker compose run --rm api python -m paper.cli init
docker compose run --rm api python -m paper.cli probe
docker compose up -d
```

公共币池/K线/盘口和规则来源均无需 Binance 密钥；原有私有接口依赖已移除，见 [公共规则架构](22-public-rules-architecture.md)。程序使用现有环境或 Windows 系统代理，可通过 `BINANCE_PROXY` 显式配置现有代理；不修改系统网络设置。

## 验证范围

新增 8 项测试后共 **53 项通过**：[测试报告](../qa/live-market-tests.xml)。覆盖增量采集、重启复用、缺口补采、缺标记价拒绝发布、451 无替代行情、实时盘口只请求一次、采集租约与过期批次隔离、live 禁止合成源、鉴权与停服。

已在浏览器实际登录学生端和教师端，核对真实 Alpha 图表、点选 OHLC、同源覆盖数及空成交记录。[真实 K 线截图](../qa/live-alpha-kline.png)。已校验入库行情引用的压缩原件 SHA-256；这不等于备份恢复或生产容量测试。

待服务器验证：永续 API 的真实字段与全币池覆盖、长时间小时更新、IP 请求权重协调、退市历史查询/数据修订、PostgreSQL 并发及备份恢复。当前不能据此开放正式 PM 课程交易。
