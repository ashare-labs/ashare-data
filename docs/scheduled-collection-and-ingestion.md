# 定时采集与正式入库运维指南

本文档说明日常全市场日线/分钟线增量采集、正式 `MarketRelease` 自动入库，以及 `free-updates` 免费源编排在双机分工下的运行与部署方式。

## 主机角色边界

- **Mac mini（生产采集与正式入库主机）**：挂载外置数据盘，承载正式 `MarketRelease` 根目录、CMES 原始包目录、定时 `launchd` 任务与自动发布。
- **MacBook Air（开发与测试主机）**：仅用于代码开发、单元测试与离线验证，不启用任何后台采集 `LaunchAgents`。

## 全市场日线与分钟线闭环（Track B）

全市场增量模块通过 `ashare_data.cli.daily_increment`（`ashare-data daily-update`）、`ashare_data.market.daily_increment`、`ashare_data.market.increment_schedule` 与 `ashare_data.storage.increment_release` 实现采集到正式 `MarketRelease` 的原子追加：

1. **按正式库目标日真实数据自动发现缺口**：
   - `init --release-root <market_root>` 或 `configure --root <updater_root> --release-root <market_root>` 将增量库绑定到目标 `MarketRelease` 的 `CURRENT.json`。
   - `due_plan` 与 `mark_baseline_covered` 按目标交易日实际已发布的 `(instrument_id, trade_date)` 数据存在性判断覆盖，不会因为后续日期已有数据就跳过中间历史缺口（支持 `--retry-window-days` 最长 366 天）。
2. **分钟线多源衔接、不完整标注与显式缺口标记**：
   - 已由正式库 CMES `bars_1m`（`series_id=7`）实际覆盖的 `(证券, 交易日)` 自动标记为 `baseline_covered`，不重复抓取。
   - 若配置 `--cmes-raw-root`，扫描 `packages/new_stock_minutes`、`packages/split_daily` 与 `packages/a_stock_1min`（含 `by-year/<年份>` 目录）补齐缺口；跨多日的原始包按文件内实际日期集合缓存，逐日调用不会漏扫后续日期；分钟线严格校验 240 根常规时段分钟网格，不足 240 根时诚实标记为 `partial` 而非 `complete`。
   - 新浪 1 分钟滚动窗口（`series_id=6`，`datalen=1970`）覆盖的近期交易日全量入库；超出滚动窗口且无 CMES 原始包可补的历史交易日显式记录为 `window_expired`，绝不伪造或插值分钟线；若后续补充了较早日期的分钟线，`publish` 支持在已有区间前或区间中间切分合并并发布，下游可立即读回。
   - 最近可回溯交易日的残缺、尚未返回或异常分钟线，随收盘采集和晚间任务补试；同一批次每个证券共用一次滚动响应。已有正式库完整日不重复抓取。新浪不可用或返回不全时，可使用东方财富原始分时作为整日备用（`series_id=12`，成交量从手换算为股，成交额为元）。只有东财的 240 根均有效时才能接替有可用分钟的新浪；若新浪没有可用常规分钟，可单独发布东财有效片段并标记 `partial`，以后由完整的新浪或 CMES 整日补齐。不补造缺分钟或旧日零开盘价，不拼接不同来源；完整东财接替残缺新浪时，原新浪部分数据仍可按 `source="sina"` 查询。
   - 可随时通过 `ashare-data daily-update gaps --root <updater_root>` 查看日线/分钟线覆盖与 `window_expired` 缺口明细。
3. **两阶段日常定时与原子发布**：
   - **交易日 16:10（`--phase close`）**：收盘后立即冻结当日可用的全市场代码表，优先将新浪原始 1 分钟滚动窗口落盘；若当日名单源不可用，按正式库与最近一次名单暂采并标明覆盖待核，不因此错过补采窗口。休市日跳过，CMES 离线补包扫描放在晚间。
   - **每日 20:35（`--due --publish-if-mounted`）**：采集 BaoStock 日线、停复牌状态、复权因子及搜狐兜底日线，并在 `ReleaseWriter` 文件锁保护下将共享分片 Parquet 与增量元数据原子发布为新 `MarketRelease`（无需跨盘硬链接，支持 exFAT 外置盘；当父级元数据含超大规模 CMES 暂存表时自动精简非消费端暂存明细并保留原对象哈希引用）。

## 免费源编排与统一运行时升级（Track A）

`scripts/run_daily_update_registry.py`、`scripts/run_legacy_financial_scope.py` 与 `scripts/upgrade_free_update_runtime.py` 负责 198+19 项免费源任务编排：

- **依赖显式声明**：`pyproject.toml` 的 `free-updates` 额外依赖包含 `akshare`、`beautifulsoup4`、`curl-cffi`、`lxml` 与 `requests`。
- **目录迁移自愈与作用域锁定**：`ashare_data.providers.free_updates.free_update_batch` 与 `scripts/run_legacy_financial_scope.py` 在业务品种与哈希一致的前提下自动更新迁移后的本地路径并记录审计日志；任何业务范围篡改仍严格拒绝。
- **周频/月频重试与健康摘要**：`scripts/run_daily_update_registry.py` 将单日尝试耗尽与周期完成解耦，周频/月频任务首日失败后会在同周期后续日期自动重试，并在每次运行后输出 `health-summary.json`。
- **运行时合并**：使用 `scripts/upgrade_free_update_runtime.py` 可将历史分散虚拟环境一键收敛至单一已校验运行时清单。

## Mac mini 部署与首次历史补齐流程

在 MacBook Air 完成验证并构建 wheel 后，将代码与构建产物同步至 Mac mini，并在 Mac mini 上执行：

1. **升级统一免费源运行时（自动校验并迁入 `eltdx 3.0.3`，无需保留旧虚拟环境）**：
   - 构建 `ashare-data` wheel 并安装到 `<free_workspace>/.venv`（启用 `free-updates,local-data` 额外依赖）后，运行 `scripts/upgrade_free_update_runtime.py --workspace <free_workspace> --registry <daily_registry.json> --python <unified_venv_python> --macro-config <macro_config.json> --execute`，脚本会自动从原已校验的 `native_sdk_manifest`（或 `--eltdx-source`）将 `eltdx 3.0.3` 迁入统一 `.venv` 并重写全部运行时与 SDK 清单，旧 `.*runtime*` 与 `.native-sdk*` 目录移走后调度器仍可独立启动。
2. **初始化或迁移已有增量采集目录、执行首次缺口补齐并安装定时任务**：
   - 运行 `scripts/setup_scheduled_collection.py` 指定 `--updater-root`、`--sdk-path`、`--release-root`、`--cmes-raw-root`、`--retry-window-days`、`--market-python`、`--output-plist-dir`（对已有采集目录会自动更新 `CONFIG.json` 并写入 `config-relocations.jsonl`），配合 `--backfill-now` 完成缺口补齐及正式入库，再添加 `--install-launch-agents` 在 Mac mini 上注册定时服务。

## 采集升级：调度与验收

- **基准指数**：新的采集目录默认包含沪深 300、中证 500；旧目录通过
  `ashare-data daily-update configure --root <updater> --benchmarks 000300.XSHG 000905.XSHG`
  接上。指数日线在盘后任务中补采，沿同一个市场版本发布。可单独使用
  `daily-update run --root <updater> --due --phase benchmark --publish-if-mounted`
  恢复指数缺口。自动补采只覆盖配置的 `retry_window_days`，更早的历史日期需单独补档。
  指数价格的单位是点，不把来源的指数成交量当作股票股数；没有可用成交量或成交额时返回缺失值。
- **监控**：盘后任务输出 `market-evening-latest.json`，区分运行中、成功、失败、中断和未挂载待发布。
  `setup_scheduled_collection.py` 默认生成独立 5 分钟监控任务，产出
  `<updater>/collection-status.json`；Mini 把正式库放在外置盘时，应指定内盘 `--collection-state-dir <目录>`，采集日志、监控配置和报告就留在内盘，掉盘仍可记录和告警。可用 `--monitor-config <json>` 改用自定义监控配置。
  将生成的报告路径填入 A 宽 product profile 的 `collection_status_path`，QuantWeb 在主导航「采集水位」展示。
- **分类与公司事项**：调度器生成交易周内 18:00 的 `membership run`，与每天 22:00 的
  `scheduled-facts run`。各自留存采集证据，通过现有市场版本发布锁写入；
  发布锁忙或掉盘时不丢记录，定时检查补发。财报任务可补最近 3 日；成分补发保留实际采集日，
  不把次日现抓名单倒填至昨日。未成功的来源或未披露的事实不会被写成已覆盖；财报采集包括周末披露。
- **盘后分钟线**：保留先采再发的两段式，近期缺口在可回溯窗口内补抓；同一证券同一天只选一个来源。主源没有可用分钟时，备用源有效片段可标记残缺发布，不拼接不同来源；超过窗口且无可靠离线文件则保留缺口。
- **离线补包、Air 样本**：见 [离线行情补包与开发样本](offline-market-tools.md)。

验收至少用一个实际交易日，从同一个已发布版本读取个股与两只指数，再在 A 宽核对基准和超额收益。
Air 验收使用独立测试库，不注册任务、不发送真实告警。接续 Mini 旧版
`daily_metadata_delta` 时，正常行情或离线发布会在新元数据中合入旧层的四张来源关系表与日线摘要。
旧版本仍保留原对象。Mini 有独立的宏观和大宗任务时，保留旧运行时并用
`scripts/run_mini_formal_references.py` 运行参考数据两阶段，不再与新行情任务争写日线。
