# 定时公司事件、财报和证券状态

`ashare-data scheduled-facts run --release-root MARKET --updater-root UPDATE --stage RECEIPTS`

- 在日行情任务之后执行；每天（含休市日）检查东方财富最近 3 个自然日的全市场公告索引。相关公告触发对应公司财报或分红送转刷新；固定 30 日轮询为漏匹配及源同步滞后的补充。未读完索引、未匹配证券、采集失败都单独报告，不能视为市场无变更。
- 沿用 Sina 三表及分红送转解析器。原始资料和回执保留在 RECEIPTS；财报公开日与实际看到该具体版本的时间分别记录。报告期不是可用日期；隔天看到的更正不回填到公告日。缺少准确历史版本时，时点查询返回空，不猜测。
- 复用 UPDATE 中的当日 BaoStock 捕获记录获取日级 ST、停复牌、上市和退市日期及原生复权因子。分红公告、因子事件以及轮询发现的现金分红都会补查对应实施年度的 BaoStock 派息日。预案公告和实施公告分别记录；送转股到账日读取新浪实施详情的到账字段，与红股可交易日分开。没有明确记录的日期不补写。
- 原生复权因子的口径仍是 BaoStock，不拼入 CMES，不覆盖未复权价格，不凭收盘价反推。正式 CMES 复权口径缺因子仍须报错。
- 持有同一个正式库写锁，把新事实发布成不可变的版本增量。旧版本仍可读。查询 `ashare-data scheduled-facts query --release-root MARKET --security 600900.XSHG --kind filing --statement lrb --date 2026-09-30 --as-of 2026-11-30T15:00:00+08:00`。
- 现有研究的 `get_dividends` 继续走正式库；只补入尚未覆盖的分红送转，不改已有 CMES 事件。同一事件的多份来源按字段核对，不重复计入。研究脚本也可用 `get_financial_report(security, 'lrb', period, as_of=...)`、`get_security_status(security, session, as_of=...)` 与 `get_adjustment_factor_event(security, session, as_of=...)`；回测回调 `get_financial_report(security, 'lrb', period)` 自动以上下文时钟作截止。
- 深沪是 Sina 三表目前支持范围；北交所缺该财报口径需要覆盖告警和其他经确认的来源。证券状态及因子的覆盖受现行 BaoStock 批次范围约束。
