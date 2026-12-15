# 数据中心的 Scope 与工作流

[返回总览](../README.md) · [信号中心](08-signal-center.md) · [模拟执行](09-simulated-execution.md)

客户端展示与读取权限见[数据中心页面与图表](16-data-center-ui.md)：两端共享小时行情，执行盘口按账户和课程授权。

**实现更新（2026-12-07）**：[真实 Binance 接入状态](17-live-binance.md)。本页是完整目标规范；已实现的小时归档、当前本机覆盖、服务器联调项及未完成的交易依赖，以接入状态文档为准。

2026年12月6日 · 当前规则：**小时研究数据共享；每个实际订单只保存一份执行盘口；资金费与 PM 规则共享保存。** 不在信号刚收到时另外抓一份盘口。一个学生只有一个统一资金账户，Alpha 与永续分别采集、共同供账户计算。

[字段](#fields) · [小时更新](#hourly) · [执行盘口](#orderbook) · [复核](#audit) · [最小留存](#storage)

## Scope

| 负责 | 交给其他模块 |
|---|---|
| 接入 Alpha、永续及课程研究源；按小时发布数据 | 学生在平台之外计算策略 |
| 保存实际成交使用的单份盘口证据及质量 | 信号中心负责接收、限频、校验和去重 |
| 提供资金费事件、标记价、PM 抵押及档位规则 | 模拟执行负责成交、资产和账户盈亏 |
| 保存时间、来源和版本，供历史复算 | 故障由 admin 按停服流程处理 |

研究采集可按市场分开运行，必需交易/估值/PM 数据异常须通知全站停服；不再设计故障期间继续减仓的分支。[故障处理](11-reliability-and-recovery.md)

## 接什么接口

Alpha 使用 `https://www.binance.com`，永续使用 `https://fapi.binance.com`。下表是官方接口名称与路径；定时频率、用途和保存办法是本平台设计。

| 市场 | 接口路径 | 平台用途 |
|---|---|---|
| Alpha | `/bapi/defi/v1/public/wallet-direct/buw/wallet/cex/alpha/all/token/list` | 身份映射 |
| Alpha | `/bapi/defi/v1/public/alpha-trade/get-exchange-info` | 产品状态与精度限制 |
| Alpha | `/bapi/defi/v1/public/alpha-trade/klines` | `interval=1h` 研究数据 |
| Alpha | `/bapi/defi/v1/public/alpha-trade/fullDepth` | 买卖盘价格和数量 |
| 永续 | `/fapi/v1/exchangeInfo`、`/fapi/v1/klines` | 合约规则、小时数据 |
| 永续 | `/fapi/v1/markPriceKlines` | `interval=1h` 标记价格数据，供小时盈亏估值 |
| 永续 | `/fapi/v1/depth` | 独立的合约盘口 |
| 永续 | `/fapi/v1/premiumIndex`、`/fapi/v1/fundingRate` | 标记价格、资金费结算依据 |
| 永续 | `/fapi/v1/fundingInfo` | 保存接口返回的资金费周期与上下限调整信息 |

Alpha 的交易对先由代币列表和交易信息匹配，不能只按显示币名拼接；公开数据不需要学生实盘密钥。依据：[Alpha General Info](https://developers.binance.com/en/docs/products/alpha/general-info)、[Alpha Market Data](https://developers.binance.com/en/docs/catalog/advanced-trading-alpha-trading/api/rest-api/market-data)。永续接口依据：[USDⓈ-M Market Data](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data)。

官方 Alpha `fullDepth` 包含 UI 和 API 委托；普通 `depth` 流只展示 UI 委托。本方案初版用 REST `fullDepth`，不将两种深度口径混用。后续若维护本地盘口，应按 Alpha 自己的连续性规则处理断流，不能照搬现货规则。[Alpha WebSocket 文档](https://developers.binance.com/en/docs/products/alpha/websocket-market-data)

<a id="fields"></a>

## Alpha 与永续分别保存哪些字段

以下是**拟建的内部数据表**，不是直接照搬接口响应。研究与规则响应完整保存；执行盘口按下文最小证据方案裁剪保存，常用字段映射成标准列；选用字段未返回时记为空并说明原因，不能用零代替未知。价格、数量、费率使用十进制字符串或数据库 `NUMERIC`；时间统一保存 UTC 毫秒，页面显示北京时间。

### 产品档案：先确认“是哪一个币、哪一种合约”

| 字段组 | Alpha 现货 | USDT 线性永续 |
|---|---|---|
| 内部身份 | `instrument_id`、`market_profile=alpha_spot` | `instrument_id`、`market_profile=usdt_perp` |
| 接口身份 | `source_symbol`、`alpha_id`、`token_id`；显示名另存 | `source_symbol`、`contract_type`；只纳入允许的线性永续 |
| 资产身份 | `chain_id`、`contract_address`、`base_asset`、`quote_asset` | `base_asset`、`quote_asset`、`margin_asset`，明确报价与保证金币种 |
| 可交易状态 | 交易对状态；代币上下线标记、上市时间按实际返回保存 | 合约状态、上线时间、接口中的交割或终止时间字段 |
| 下单规则 | 价格刻度、数量步长、最小数量、最小金额、允许订单类型 | 同类限制，另按规则类型区分市价数量限制等 |
| 规则版本 | 两者均保存 `instrument_version`、`observed_at`、完整原始过滤器与来源引用 | 同左；不能把当前规则套回旧成交 |

例如 `BINANCE_ALPHA:ALPHA_175USDT:SPOT` 和 `BINANCE_UM:BTCUSDT:PERP` 是两个不同命名空间。链上代币精度、接口展示小数位、下单数量步长分别保存，不能混用。合约地址保留原值，规范化方式按链定义。身份和规则映射依据：[Alpha 产品信息](https://developers.binance.com/en/docs/catalog/advanced-trading-alpha-trading/api/rest-api/market-data#get-exchange-info)、[永续产品信息](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#exchange-information)。

### 小时研究数据：两边共用一套 K 线字段

| 保存字段 | 含义与用途 |
|---|---|
| `instrument_id`、`interval`、`open_at`、`end_at` | 确定哪根 K 线；标准区间为左闭右开，`interval=1h` |
| `open`、`high`、`low`、`close` | 这一小时的成交价，不是执行报价或永续标记价格 |
| `base_volume`、`quote_volume` | 基础币成交量、报价币成交额；不能用收盘价乘成交量替代成交额 |
| `trade_count`、`taker_buy_base_volume`、`taker_buy_quote_volume` | 成交笔数和主动买入统计 |
| `source_close_at`、`is_closed` | 保留源收盘时间；平台根据区间、截止时间及校验结果判断闭合 |
| `revision`、`first_observed_at`、`received_at`、`raw_ref` | 区分首次观察与后续修订，追溯到原始响应 |

Alpha 与永续分别存自己的成交 K 线。永续同时接入标记价格小时 K 线，存入独立的 `mark_klines_1h` 数据集，不覆盖成交价列。标记 K 线中的占位成交量等列只保留原件，不映射为真实交易统计。字段来源：[Alpha Klines](https://developers.binance.com/en/docs/catalog/advanced-trading-alpha-trading/api/rest-api/market-data#klines)、[永续 Klines](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#kline-candlestick-data)、[永续标记 K 线](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#mark-price-kline-candlestick-data)。

### 各市场特有的数据

| 数据集 | 保存内容 | 更新方式与要求 |
|---|---|---|
| Alpha 代币观察表 | `marketCap`、`fdv`、`liquidity`、`holders`、供应量、24 小时指标及其余返回字段；同时保存单位说明与观察时间 | 每小时随代币列表默认完整保存；字段缺失保留原因，不填零 |
| 永续估值观察表 | `mark_price`、`index_price`、接口返回的最新资金费率、`next_funding_at`、源时间与接收时间 | 对持仓短周期更新；小时研究快照可固定引用一份当时已收到的观察 |
| 永续已结算资金费表 | `funding_at`、`funding_rate`、对应 `mark_price`、返回的费率类型及原件引用 | 按实际结算事件补齐，作为账本资金费的依据 |
| 永续资金费规则表 | 返回的周期、费率上下限及观察时间 | 定期刷新；调整接口没有返回某合约，不等于它没有资金费 |
| 永续补充研究表 | 已接入接口可获得的持仓量等指标及其全部返回字段、时间、单位、来源 | 纳入小时采集清单；接口覆盖与历史窗口分别记录，不能冒充已经接通 |

Alpha 的 `volume24h` 等属于采集时观察到的指标，**每小时采一次也不会变成一小时成交量**；流动性指标也不能当作订单簿。来源语义或币种单位未核实时，只保留原始值，不用于跨币比较。接口字段参考：[Alpha Token List](https://developers.binance.com/en/docs/catalog/advanced-trading-alpha-trading/api/rest-api/market-data#token-list)。

### 链上、链下数据统一按小时组织

采集原则确定为：**课程标的相关、已接入且有权访问的行情 API，返回字段全部原样保存；标准表逐项映射已明确语义的字段，未知新增字段也不丢弃。** 不只挑开高低收几列，也不把“完整返回”误写成已覆盖所有链、交易所或历史。

| 数据来源 | 小时组织方式 | 必须保留的区别 |
|---|---|---|
| Binance Alpha 与永续交易接口 | 直接取得 `1h` K 线，保存完整数组及字段定义 | 分别代表各自交易市场，不能声称是一份全链成交汇总 |
| 独立链上 DEX 数据接口 | 优先取得已聚合的小时 OHLCV；无原生小时接口时，只有在较细粒度数据覆盖完整后才聚合 | 按链、池地址、代币地址、价格币种与成交量单位分别标识 |
| 市值、流动性、持币人数等时点指标 | 每小时取得并保存当时完整观察值，与该批研究快照关联 | 带自己的观察时间；一小时只有一次观察就不能制造小时最高、最低值 |
| 资金费等事件 | 原始事件完整保存，可另生成小时统计，固定引用事件集合 | 不把没有结算的小时说成发生过零费率结算 |

链上小时 K 线可以使用独立的池级适配器，例如 CoinGecko 的 `.../networks/{network}/pools/{pool_address}/ohlcv/hour?aggregate=1`。该官方接口按池返回 OHLCV，价格币种和代币方向可配置，时间戳以秒提供；进入本平台时换算成 UTC 毫秒并保留原单位。当前这里只确定接入方式，凭证、覆盖与历史权限尚未联调。[链上池级 OHLCV 官方文档](https://docs.coingecko.com/reference/pool-ohlcv-contract-address)

链上数据增存 `dataset_id`、`provider`、`chain_id`、`pool_address`、`token_address`、`price_currency`、`volume_unit`、原始区间及抓取时间。池映射按版本固定，不能把不同池、不同报价币或不同来源的量直接相加。链上研究数据不是新增交易账户；Alpha 模拟成交仍使用 Alpha 盘口，永续仍用永续盘口。

若从更细 K 线生成小时数据，开盘取首条、最高/最低取极值、收盘取末条，成交量仅对单位相同且无重叠的完整区间求和；聚合版本和输入文件一并保留。源接口跳过无成交区间时，区分“已确认无成交”与“采集缺失”，不自动补出真实成交。没有历史接口的时点指标只能从开始采集后逐小时积累。

研究快照的清单增加 `dataset_manifest`，列出每个链上/链下数据集的源、版本、覆盖和可用状态。课程策略声明依赖哪些数据集；必需数据缺失则该策略快照不就绪，非必需源失败单列说明。学生引用整个快照编号即可固定跨来源输入，不用在信号里上传行情。

永续当前报价中的资金费率与下一次时间只用于观察、调度；实际记账必须引用已结算事件。费率保存小数比例，例如 `0.0001` 表示 `0.01%`。资金费事件以市场、合约、结算时间及源提供的类型区分；重复同值去重，异值另存修订，不悄悄改旧账。依据：[Mark Price](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#mark-price)、[Funding Rate History](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#get-funding-rate-history)、[Funding Rate Info](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#get-funding-rate-info)。

每种数据还带一份来源信息：`source`、请求参数、`requested_at`、`received_at`、`raw_ref`、`raw_sha256`、`schema_version`、`adapter_version`、质量状态及原因。源时间缺失就明确缺失，不用本地接收时间冒充交易所事件时间。


## 更新节奏

| 数据 | 触发方式 | 保存方式 |
|---|---|---|
| 小时研究 / 小时盈亏输入 | 整点后 60 秒整理上一闭合小时 | 共用文件与不可变版本，不逐学生复制 |
| 执行盘口 | 有效目标轮到该账户执行时，按产品一次取样 | 同份用于数量换算与成交；一产品订单一份证据 |
| 标记价 / PM 指数 | 正常运行时按持仓短周期采集 | 日常缓存；实际决策引用的输入固定保存 |
| 资金费 / PM 规则 | 事件补取、定时更新及变化检测 | 全平台共享事件和规则版本 |

盘口新鲜度与采集预算在服务器联调后冻结版本。页面小时收益不意味着可以每小时才检查一次永续保证金。

<a id="hourly"></a>

## 工作流一 每小时发布研究快照

```mermaid
flowchart LR
    A[整点定时任务] --> B[发现全部可交易 USDT 产品和映射]
    B --> C[取已闭合小时线并回查]
    C --> D[原件保存 标准化 去重 补缺]
    D --> E{完整性和质量通过}
    E -->|通过| F[发布新快照与版本]
    E -->|未通过| G[保存缺口报告 不推进最新可用版本]
```

例如在 **北京时间 10:01（UTC 02:01）** 启动任务，新增的是北京时间 `[09:00,10:00)`，对应 UTC `[01:00,02:00)` 的小时线，不能把仍在形成的下一个小时当作完整数据。

1. 固定本批 `cutoff_at=02:00Z`、全部可交易 Alpha USDT / USDT 永续的币池版本与产品映射。两个市场分别建任务，以“市场＋币池版本＋截止时点”加锁，避免重复调度并发发布。
2. 读取上一成功位置，重叠回查最近两个已闭合小时，再分页补取缺口；查询结束边界不越过截止前一毫秒。首次历史长度按策略需要配置，可先准备 90 天，此后只增量写入及保存修订，不每小时复制全部历史。
3. 先保存原始响应、请求参数、请求与接收时间、业务错误码和文件哈希，再生成标准表。接口返回成功不等于数据完整。
4. 以“市场＋产品＋周期＋小时起点”去重；同键同值只存一份可用记录，同键异值保存修订版本和冲突原因，不覆盖旧快照。缺失不能补成零成交。
5. 核对每个课程必需标的的时间覆盖、闭合状态和数值。新上市币仍属于已确认的全币池；历史不足明确标记可用窗口，不能静默删去产品。必需闭合小时输入缺失时本批不标 ready，保留缺口待补。
6. 数据文件、质量报告和清单均写完后，再原子更新该市场、该课程币池的 `latest_ready` 指针和成功进度。失败批次可以查看，旧版本继续带原截止时间展示；补齐后另发新版本。重启从成功进度与缺口表继续，较旧截止的补档不能把最新指针倒退。

快照清单保存 `snapshot_id`、`market_profile`、`universe_version`、`cutoff_at`、`published_at`、必需数据覆盖、每份文件的地址/哈希/修订版本、产品规则版本和质量报告。清单固定引用具体版本，不能只写“读最新表”。

`cutoff_at` 只说明 K 线覆盖到哪里；采集时取得的代币指标、合约规则或标记价仍带各自观察时间，不能伪称它们在整点已经可知。已发布快照不可变。信号只能引用在它生成之前已经发布的快照；后来补齐的历史数据不能倒填成学生当时已知。

这沿用[第七课数据工作流](../../lesson-07/详细大纲.md)的获取、保存、整理、检查、补缺与增量更新口径。


两个市场发布后，再生成统一的研究清单，固定引用 Alpha、永续及课程所需其他数据集；`data_snapshot_id` 指向这份组合清单。它只引用已经发布且学生当时有权读取的数据。小时盈亏则按每个账户实际持仓需要的价格单独检查，不被无关产品缺项阻塞。

<a id="orderbook"></a>

## 只抓并保存实际执行盘口

```mermaid
sequenceDiagram
    participant S as 信号中心
    participant E as 模拟执行
    participant D as 数据中心
    participant B as Binance
    S->>S: 保存目标和执行待办
    S-->>E: 投递目标编号
    E->>D: 轮到该账户执行 按产品一次取样
    D->>B: 获取 Alpha fullDepth 或永续 depth
    B-->>D: 返回盘口
    D->>D: 检查来源 时间 档位 形成候选快照
    D-->>E: 固定这一次观察的盘口
    E->>E: 同份盘口固定 P0 换算数量并试算
    E->>D: 指定需归档的单边前缀
    D->>D: 持久保存证据和哈希
    D-->>E: 返回可引用证据编号
    E->>E: 再校验状态 原子提交结果
```

每个计划对每个产品只绑定一个候选快照 ID；数量换算、参考中间价、成交试算与证据保存均引用它。一次信号有多个产品时分别采样，不能把 Alpha 盘口用于永续；也不能先抓“参考盘口”，执行时再抓一份。反手共用该产品同一快照。

候选盘口在持久化前只能试算，不能成交。盘口过期或新目标替代时结束该笔未提交订单，不在旧计划里换盘口继续执行；学生发送新目标才开始新计划。网络请求失败只记录错误，没有可用快照，不形成额外盘口证据。

目标为零且当前无仓位的产品直接跳过。其他产品在取得候选后计算差额；若差额为零，只留参考价、源编号和无需调仓的判定，不保存深度数组。存在订单时，成功保存使用侧前缀；深度不足保存全部已观察相关侧；资金不足保存本次完整试算所用前缀，实际成交量均按结果记录。

买入读取 `asks` 从低到高，卖出读取 `bids` 从高到低；不限 30 bps 保护，深度要覆盖整笔。反手在同一个产品订单内共用该份盘口，不能平仓一份、开仓另一份。

### 最小的盘口证据包

| 内容 | 必须保存的原因 |
|---|---|
| 产品、市场、端点、请求档数、源更新编号 | 确认是哪一份市场观察，不能跨市场混用 |
| 请求 / 接收 / 证据保存时间，源时间（若有） | 复核采样与保存顺序；实际成交提交时间另存账本，关联同一证据 ID |
| 买单 ask 前缀，或卖单 bid 前缀 | 从最好价到最后消费档，每档原可用数量完整保存；不能只存被吃掉的量 |
| 买一和卖一价格 | 证明固定参考中间价以及非交叉盘口；不要求保存完整对侧深度 |
| 当前账户此前对同源更新的虚拟消耗 | 防止反复使用同一档深度；原盘口数量不修改 |
| 请求量、已观察单边档数、深度不足原因 | 整笔失败时保存已取得的全部相关单边深度，能复算不足 |
| 信号 / 计划 / 订单引用、解析器版本、质量结果、证据哈希 | 从结果回到输入，避免关联错证据 |

证据中的档位分配是**试算量**；实际成交量和虚拟深度消耗只认已提交账本。证据保存成功而提交失败时，保留同一证据及失败状态，不计仓位或费用，也不改写证据哈希。成交时间不预写进不可变证据。

例如买 500 枚，ask 为 `10.01×200、10.02×200、10.05×500`：保留这三档的原数量及实际使用 `200、200、100`；第三档原数量仍是 500，不能改成 100。对侧保留买一价格即可复算中间参考价。若买 1,000 而只观察到合计 900，则保存这 900 的全部单边深度，返回零成交。

此包是从响应提取的**执行证据片段**，不是完整 HTTP 原件。哈希校验保存片段的完整性，不能声称能还原没有保留的其他档位。数据中心在内存验证完整响应的身份、数值和档位顺序，然后固定片段与验证结果；历史复核针对确定的模拟算法和被使用输入。

<a id="audit"></a>

## 怎样复核

**原始信号 → 固定 E0/P0 和目标数量 → 执行盘口证据 → 逐档成交或失败 → 统一账户账本 → 小时成绩。** 不请求今天的盘口解释过去的成交。

执行的“虚拟深度消耗”单独保存，按账户、市场、产品、端点口径及源更新编号关联。同一账户在 10 秒后遇到相同源更新，仍不能重复使用已经吃掉的深度；不同学生各自模拟，不互相扣流动性。共同原始数据可共享，账户关联只向有权限的人展示。

固定 E0 时所需标记价、现货参考价、PM 指数及规则版本也要保留输入值或共享版本引用。这些是小型估值记录，不是第二份信号盘口。研究快照与交易规则一份供全班复用。

<a id="storage"></a>

## 最小保存范围

| 保存对象 | 是否逐学生保存 |
|---|---|
| 原始信号、校验记录、账户序号、执行计划 | 是，属于各自意图 |
| 实际订单单边盘口证据、使用量、失败原因 | 按订单引用；相同内容可按哈希去重 |
| 成交、手续费、现货数量/成本、永续数量/成本、现金变动 | 是，账本事实不能只保留最终持仓 |
| 1h 现货 / 成交研究线、1h 永续标记线 | 否，全班共用版本化文件 |
| 资金费：产品、时刻、费率、结算标记价、版本 | 否，共享事件；每账户只存对应收付与历史持仓依据 |
| PM 抵押阶梯、资产映射、指数和杠杆档位 | 否，共享规则；实际决策固定版本 |
| 利息/自动偿还规则与实际触发事件 | 公共输入共享，账户账目分别保存 |

**不保存：**信号到达盘口、无交易时的连续全档盘口流、每个学生一份重复小时 K 线、没有消费的完整对侧盘口。

浮盈亏复用现货 `1h` 收盘与永续 `markPriceKlines` 的小时收盘；资金费复用共享 `fundingRate` 事件。普通成交 K 线不含资金费结算依据，也不能代替永续标记价。资金费事件在没有学生新信号时仍要补齐，结算时有仓而后来平仓的账户同样需记账。

PostgreSQL 保存索引、引用和账本，压缩文件保存证据、共享数据。文件完整写入并确认持久化，再提交数据库可用索引；不存在“先成交后补证据”。备份覆盖所有被引用文件，保留期限尚未决定，暂不自动删除。

新 PM 数据路径、凭证和计算边界见[保证金文档](12-portfolio-margin.md)。本轮没有实际采集 Binance 私有响应；上线须在目标服务器验证访问、频率、延迟与完整性。
