# 指数成分与申万行业按日留痕

定时任务在盘后执行（北京时间），正常情况下每天只需要下列一条命令。工作目录需持久保留，不能指向临时目录。发布器与其他行情发布共用现有写锁，不改变已有行情、财报或其他正式资产。

```sh
ashare-data membership run --staging "$MEMBERSHIP_WORK" --release-root "$MARKET_ROOT"
```

默认采集沪深 300（000300）、中证 500（000905）和申万一、二、三级分类各成员表。中证指数使用中证官方当前名单工作簿，先对齐已知成分数；申万按当前目录发现行业，各组对齐同次目录中公开的成员数。你可以用 `--industry-level 1` 只跟一级行业，或用 `--industry-group 801010.SI=1` 指定明确范围，避免把样本覆盖说成全市场覆盖。其他中证基准用 `--benchmark 指数代码=正式成分数` 配置。

北交所成分证券统一返回行情使用的 `BJ.830799` 格式；旧快照中的 `830799.XBSE` 读取时转换，不重写历史对象。定时任务使用安装了 `[local-data]` 的行情解释器，包含中证 XLS 和申万 HTML 解析依赖。

源失败或数据不齐时不覆盖旧数据、不猜缺项。同一天的失败重试保留为采集记录，不替换此前已可见的完整快照。一轮可同时发布完整组和失败记录，命令返回非零，便于告警。定时任务盘后按正式日历或行情采集日历判断开闭市，日历未知才按工作日；同一盘后按调度周期重试失败组或失败的行业目录，已成功组不重复下载。若外置盘未挂载或发布锁正忙，回执标注 `publication.deferred`，记录保留在 staging，下次定时运行自动补发，也可直接运行 `membership publish --staging … --release-root …`。发布日期不改变实际观察日期。

## 日期和覆盖

- `observed_at` 是实际成功结束采集（或记录失败）的时间，带时区。当前源的 `available_at` 等于观察时间。源文件或网页上的日期保留为 `source_date_label`，不冒充分类历史生效日期。
- 查询必须选定目标日和当时的知识截止时间。缺少当天完整证据时，允许沿用目标日之前、截至查询时已可见的最近一次现场成功快照，最多相差 7 个自然日。遇已知的审阅生效或失效边界不沿用，也不会把目标日之后观察到的名单倒填。沿用时返回 `stale=true`、`snapshot_date`、`age_days` 与 `exact_day_status`；如要求严格同日证据，`membership read` 可加 `--exact`。覆盖报告仍把精确日的缺采记作 `missing` 或 `failed`，另列可沿用的成员数 `usable_members`。
- 由操作员明确审阅原档后可回填：用 `membership backfill ARCHIVE.json --staging …` 暂存，之后仍通过 `membership publish`。归档 JSON 需使用 `schema: ad.reviewed_historical_membership.v1`，提供 `kind`（`csi_index` / `sw_industry`）、`group`、名单 `members: [{security, name}]` 和 `expected_count`、档案原始披露时间 `published_at`（带时区）、能证实的覆盖区间 `effective_from`、`effective_through`，及 `evidence: {authority, document_id, archive_url}`。只有能证实完整名单和有效区间的归档才应进入此流程，普通当前名单不能倒填。版本内保留引用和人工审阅后的归档内容；没有归档的区间仍报告缺口。
- 正式发布对当前源快照复核原始回包与清单一致，查询只从选定的正式市场发布读。独立保留发布前证据便于排查；采集成功不等于已发布可读。

```sh
ashare-data membership read --release-root "$MARKET_ROOT" csi_index 000300 \
  --date 2026-11-27 --as-of 2026-11-27T23:00:00+08:00
ashare-data membership coverage --release-root "$MARKET_ROOT" sw_industry 801010.SI \
  2026-11-26 2026-11-27
```

Python 从同一个发布读取：`ReleasedMembership(release_root, release_id, manifest_sha256=...)`，或使用已固定的 `ReleasedMembership.from_release(release)`。A宽的回测与研究均支持 `get_index_stocks`、`get_industry_stocks`；回测默认上一交易日、使用策略时钟，研究要求日期并可指定精确截止时间。
