# 信号中心的 Scope 与工作流

[返回总览](../README.md) · [数据中心](07-data-center.md) · [模拟执行](09-simulated-execution.md)

2026年12月6日 · 一人一个统一账户，Alpha 与永续共用本金、序号、提交间隔和策略目标。协议升级为 **v3**，替代旧 v2 独立市场账户设计。接口已有开发实现；正式行情与 PM 上线状态见[实现进度](15-implementation.md)。

[格式](#format) · [示例](#examples) · [校验](#validation) · [去重与限频](#dedup) · [交接](#handoff) · [回执](#receipts)

## Scope

学生程序在平台之外读取小时研究快照、计算完整目标，再发到信号中心。本模块只做身份、格式、目标、限频、去重与可靠投递；不自己抓盘口，不修改仓位，不运行学生上传代码。

<a id="format"></a>

## 学生发送什么

接口为 `POST /api/v3/signals`。网页用邮箱＋平台密钥登录，程序用平台密钥认证，服务器绑定唯一模拟账户；凭证不写在信号正文或 URL 中，不是 Binance 密钥。

正式币池覆盖所有可交易 Alpha USDT 现货与 USDT 永续，不固定为两个示例产品。学生先读取 `GET /api/v3/accounts/{account_id}/signal-contract`，取得币池、必填产品、策略/规则版本、最后序号、`next_allowed_at` 与服务状态。一条完整目标包含两个市场的所有必填行；退出币池但尚有持仓的产品保留零目标行，不能默默漏掉。

网页和 API 是同一信号中心的两个入口。网页让学生填写完整目标百分比，按十进制精确换成协议权重，例如 55% → `"0.55"`、−20% → `"-0.20"`；其他契约字段从当前版本读取。学生程序直接发送同样的 JSON。网页请求和 API 请求共用认证账户、序号、去重和 10 秒间隔，不能轮换入口绕过。

网页自动建议新 ID 与下一序号，但不能承诺序号已被预留；与 API 并发提交发生冲突时，重新读取契约并让学生提交新目标。`source_channel=web/api` 由服务端记录为接收元数据，不加入学生正文，也不改变相同信号的幂等判定。

| 字段 | 要求 |
|---|---|
| `schema_version / account_mode` | 固定 `"3" / "portfolio_margin"` |
| `account_id` | 必须属于认证学生；每人一个 |
| `strategy_id / strategy_version / rule_version` | 已登记且当前允许的不可变版本 |
| `signal_id / sequence` | 账户内唯一 ID 和严格递增正整数；跨市场共用；序号不超过 JSON 安全整数上限 |
| `data_snapshot_id / universe_version / data_cutoff_at` | 统一研究清单和完整币池版本；截止时间与清单一致 |
| `generated_at / valid_from / expires_at` | UTC ISO 时间，以 Z 结束；首版不接受预约未来或回填过去成交 |
| `status` | `target` 或 `not_generated` |
| `targets` | 每行 `instrument_id`＋十进制字符串 `weight`；产品 ID 明确市场 |
| `reason_code / reason` | 只在 `not_generated` 时必填 |

权重以执行建立计划时固定的整个账户净权益 E0 为分母。Alpha 权重非负；永续正数做多、负数做空，名义权重不再乘一次杠杆。真正资金与 PM 可用抵押由执行模块检查。账户协议里的课程风险限额另有版本，不再写死 1 倍敞口上限。

<a id="examples"></a>

## 完整目标示例

下面假设课程币池仅含这两个产品，10:00 截止的数据已于 10:01（北京时间）发布，学生 10:05 发送目标。产品与数字均为合成示例。

```json
{
  "schema_version": "3",
  "account_id": "S001",
  "account_mode": "portfolio_margin",
  "strategy_id": "combined-hourly",
  "strategy_version": "code-v1",
  "rule_version": "course-pm-v1",
  "signal_id": "S001-21",
  "sequence": 21,
  "data_snapshot_id": "hour-10-r1",
  "universe_version": "combined-class-v1",
  "data_cutoff_at": "2026-12-06T02:00:00Z",
  "generated_at": "2026-12-06T02:05:00Z",
  "valid_from": "2026-12-06T02:05:00Z",
  "expires_at": "2026-12-06T03:05:00Z",
  "status": "target",
  "targets": [
    {
      "instrument_id": "BINANCE_ALPHA:ALPHA_175USDT:SPOT",
      "weight": "0.50"
    },
    {
      "instrument_id": "BINANCE_UM:BTCUSDT:PERP",
      "weight": "-0.20"
    }
  ]
}
```

它表示 Alpha 目标名义市值为 E0 的 50%，BTC 永续目标为 −20%。不是分别动用两份本金。10 秒后可以发新 ID、新序号和更高目标逐步建仓；每次仍发送完整目标，不能只发增量买入量。比例相同但权益变化时，仍可能需要调仓。

| 意图 | 表达 |
|---|---|
| 清仓一个产品 | 对应权重填 `"0"`，其他行仍完整 |
| 全部清仓 | 所有必填行都是零，正常服务时生成市价订单 |
| 本轮没算出目标 | `status=not_generated`，`targets=[]`，填写原因 |
| 缺研究数据 | `not_generated` 的快照与截止可同时为 null；如引用真实快照仍验证归属 |
| 分批建仓 | 至少间隔 10 秒发下一份完整目标，按实际仓位重新计算差额 |

`not_generated` 不替换、取消或续期旧有效目标，不抓盘口、不建执行任务；它仍是新提交，受同一 10 秒间隔约束。权重最多 12 位小数，不接受浮点数、百分号、科学计数或重复产品；重复 JSON 键、未知字段均拒绝。

<a id="validation"></a>

## 接收流程

```mermaid
flowchart LR
    A[检查服务正常 身份 报文] --> B{同 ID 已存在}
    B -->|同正文| C[返回原回执]
    B -->|正文不同| D[409 冲突]
    B -->|新信号| E[10 秒间隔 版本 序号 时间 完整目标]
    E --> F[事务保存信号和执行待办]
    F --> G[返回接收回执]
    F --> H[执行时由数据中心取单份盘口并复用]
```

服务端记录可信接收时点。新目标要求 `snapshot.published_at ≤ generated_at ≤ valid_from ≤ received_at < expires_at`；研究清单的 cutoff 与正文一致。建议有效期最多 60 分钟、研究截止最多落后 75 分钟，正式值由实验配置发布，不能当作已获用户确认的常量。

检查顺序：服务可用 → 认证与账户 → 严格解析 → 查重 → 提交权限 → 10 秒间隔 → 序号与版本 → 研究依据与时间 → 全量产品行/权重 → 事务内重查后提交。现货负目标、未授权产品、缺行、非法规则版本整条拒绝。正常服务下的资金或深度不足属于执行失败，不把接收事实删掉。

<a id="dedup"></a>

## 去重与 10 秒间隔

| 情况 | 行为 |
|---|---|
| 同账户、同 ID、同规范化正文 | 返回原回执，不消耗新额度，不再抓盘口或成交 |
| 同 ID 不同正文 | 409 `IDEMPOTENCY_CONFLICT` |
| 新 ID 与上次成功接收新信号相差不足 10 秒 | 429 `MIN_SIGNAL_INTERVAL`，返回 `next_allowed_at` / `Retry-After`，不排队 |
| 恰好间隔 10 秒 | 可进入其余校验；两个并发请求只能有一个推进时点 |
| 旧序号 / 相同序号新 ID | 409 `STALE_SEQUENCE / SEQUENCE_CONFLICT` |
| 服务故障 | 503 `EXCHANGE_UNAVAILABLE`，包括重试；修复后可读原结果 |

间隔按整个账户计算，不能轮换市场或策略版本绕过。只有成功接受的新 `target / not_generated` 推进 `last_new_signal_accepted_at` 和序号；拒绝不占用额度。同内容重试在正常服务下优先返回原记录，已过期也不重新执行。

规范化固定版本：键顺序固定、目标按产品 ID 排序、十进制等值归一化、UTC 时间规范化；所有业务字段参与哈希。原始正文保留，不保存 Authorization。数据库唯一键为 `(account_id, signal_id)` 和 `(account_id, sequence)`。

在账户状态短事务中重查限频、序号、服务代次、权限与版本，再提交信号及待办。50 人每 10 秒同时发信号的突发须单独验收，不能只测平均 5 个/秒。

<a id="handoff"></a>

## 如何交给执行

有效目标只写一个 `signal.target_accepted` 待办，带信号记录 ID、统一账户、`target_generation`、全站 `service_epoch`、账户 `execution_epoch`、最早执行时点及期限。信号与待办同事务提交后回 202；重复投递按事件 ID 去重。**没有 arrival_capture 事件，也没有接收时盘口。**

执行按账户串行重新读当前目标及账本，轮到该账户计划时，由数据中心按产品一次取样。同一份盘口用于该产品的参考价、目标数量换算和成交试算，不在数量算完后再次抓取。信号记录只关联执行结果的 `execution_snapshot_id`，不复制盘口正文；一个信号的不同产品各有自己的盘口引用。新有效目标推进 `target_generation`，旧计划未提交订单结束；`not_generated` 不推进目标代次。

用户已确认不设人为延迟：任务可靠入库后即可取盘口执行。开发版原计划截止为 `min(expires_at, received_at+30秒)`，不随重试续期；这个期限不是等待 30 秒才成交。每产品订单原子提交前再检查当前目标、服务代次、账本版本和证据时效。故障期间不收新目标；恢复只接新目标，不补做旧计划。

<a id="receipts"></a>

## 回执分开显示

| 状态 | 含义 |
|---|---|
| 202 accepted | 新目标已保存，未代表成交 |
| 201 not_generated | 只记录没有生成目标，无订单 |
| 200 duplicate | 原结果重读，不新增订单 |
| execution completed | 该产品整笔成功，列目标量、成交量、均价、费用、证据 ID |
| execution failed | 该产品零成交，列 depth_insufficient / insufficient_funds / margin_insufficient / invalid_lot / quote_expired / invalid_equity 等原因 |
| plan incomplete | 多产品中有订单失败；列出每笔结果，不暗示每笔都部分成交 |

`GET /api/v3/accounts/{account_id}/signals/{signal_id}` 在服务正常时返回原目标、校验、每笔结果与执行证据引用。错误包括 request_id、code、message、server_time，以及有权限时的当前序号和 next_allowed_at。学生只查自己，教师只查所管理课程。

网页提交后先显示 202 接收回执，再通过结果查询更新等待、完成或失败状态；不能直接把表单目标写成实际持仓。提交历史显示网页 / API 来源，点击一条记录查看原始请求、每个产品订单、逐档成交、费用与单份盘口引用。教师通过课程列表进入同一学生的只读历史。分页读取接口与页面关系见[两端功能设计](13-portal-workflows.md)。

原始信号、版本、回执和拒绝日志不可原地改写；服务器故障前已入账的结果保留，其他计划恢复时失效。授权、幂等、并发与停服已有开发测试；PostgreSQL、全币池持续压力与恢复仍待上线验收，见[实现与证据](15-implementation.md)。
