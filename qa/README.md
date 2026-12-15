# 检查记录说明

当前代码版检查入口：[后端验证范围](backend-check.json)、[38 项测试](backend-tests.xml)、[实际 HTTP 联调](backend-http-check.json)。覆盖 SQLite 事务、精确账本、权限、50 账户同时接收、故障与资金费；HTTP 联调包含学生 / 教师独立会话、提交至持仓与历史同步。没有使用真实学生凭证。

[原视觉演示与主题](shared-demo-theme-check.json)另有 27 项检查，本轮取消人为延迟后重新通过。两组结果均不代表真实浏览器排版、PostgreSQL 部署、Binance 联调或完整 PM 验收。

其余设计检查 JSON 是对应旧修订的历史测量，文件中保留原结果，并标注 `document_revision_status=historical`。[单份盘口复审](single-book-review-check.json)记录前一轮规范清理，不代表本次重写的角色页面已经通过浏览器实测。旧记录的“通过”或文件哈希不能作为当前验证。

[凭证准备记录](credential-preparation-20261206.json)只记录此前本地准备情况；本次文档复审不读取或重生成学生密钥，不导入账户、不发送邮件。


2026年12月7日数据中心更新：[45 项测试](data-center-tests.xml)、[实际 K 线截图](data-center-kline.png)、[执行盘口截图](data-center-order-book.png)。本轮已用实际浏览器检查两端数据中心入口、K 线切换与明细、缺口展示、本人盘口与教师学生筛选；此前的“未做浏览器检查”仅指当时修订。
