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
   - 可随时通过 `ashare-data daily-update gaps --root <updater_root>` 查看日线/分钟线覆盖与 `window_expired` 缺口明细。
3. **两阶段日常定时与原子发布**：
   - **交易日 16:10（`--phase close`）**：收盘后立即冻结当日全市场代码表并采集新浪 1 分钟滚动窗口。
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
