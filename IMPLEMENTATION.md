# 稳定性限流实施记录

工作树内缺少 config/global-rules.md。按任务消息实施，遵守工作树边界，未读取树外规格及背景，报告保存在工作树根目录。

## 信号

paper/service.py 在原提交事务和锁内先处理幂等，再保留 10 秒 MIN_SIGNAL_INTERVAL。按账户查询最近 3600 秒内第 60 新的受理时间，达到上限返回 429 SIGNAL_HOURLY_LIMIT。重放和失败不扣次数，已入库的 target 和 not_generated 均计入，后续状态变化不退回额度。恰满一小时释放，提交与契约的 next_allowed_at 均取两项限制的较晚时间。提交按该时间向上取整计算 Retry-After。小时边界更晚时返回 SIGNAL_HOURLY_LIMIT，间隔更晚或两者相同时返回 MIN_SIGNAL_INTERVAL。

## 读取

paper/api.py 和 paper/limits.py 对通过认证的 GET 共用每账户滚动 60 秒 180 次、并发 8 的额度。Cookie 和 Bearer 共用，无账户的教职人员按认证邮箱区分。包括 portal 和 data-center API，排除静态页、健康检查及登录。超限返回 429 READ_RATE_LIMIT 或 READ_CONCURRENCY_LIMIT。时间窗口按剩余秒数向上取整发送 Retry-After，并发超限建议等待 1 秒。请求处理结束或异常时释放并发名额。

读计数保存在应用实例内，重启清零，多实例不能合并额度。历史队列每个身份最多保留 180 条，空闲身份在下次访问时清理过期时间戳。

## 执行与运行负载

paper/service.py 的 execute 每个任务新建 books，逐产品调用 market.book。market_recovery.fetch 共享冷却状态，每次允许取样时调用传入操作，不复用盘口。未改执行代码。

paper/worker.py 常规循环等待 0.2 秒，live 路径检查激活、PM 和任务。paper/storage.py 的 SQLite 写入排队等候 10 秒超时可触发 DATABASE_BUSY，worker 也会处理 SQLite 忙异常。没有现场 CPU 采样、写锁持有时长及同时段日志，无法确定占核或锁等待根因。未改轮询、锁、数据库结构及交易规则。后续可对照繁忙时段线程采样和 sqlite_writer 的操作名与持锁时长。

## 验证

第 60 次受理后立即重放仍返回 200，新提交返回 429 SIGNAL_HOURLY_LIMIT，Retry-After 为 3010 秒，next_allowed_at 与契约一致。修正前新增断言失败，修正后运行 .venv/bin/python -m pytest -q tests/test_limits.py tests/test_api.py tests/test_service.py，33 项全部通过，仅有 Starlette TestClient 的 httpx 弃用警告。
