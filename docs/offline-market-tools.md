# 离线行情补包与开发样本

这两条命令互相独立：补包向指定正式库追加缺行；样本仅从固定正式版本读取，写到新目录，不改正式库。

## 补包投递与正式发布

`ashare-data offline` 支持沿用 CMES 的 `packages/split_daily`、`packages/a_stock_1min`、`packages/new_stock_minutes` 目录结构（可带年份子目录），或把 CSV / ZIP 放进 `daily-lots-kcny`、`minute-shares-cny`、`minute-lots-cny` 其一。需要指定不同成交量口径时用显式目录。未知布局或类型列在 `ignored_paths`，不会当作行情写入。

```sh
ashare-data offline preview --release-root "$MARKET" --inbox "$INBOX"
ashare-data offline publish --release-root "$MARKET" --inbox "$INBOX" \
  --confirm "$IMPORT_ID" --parent "$PARENT_MANIFEST_SHA256"
```

`preview` 按包列识别类型和实际日期范围，对照正式库逐键报告会追加多少、相同多少、冲突多少、还缺多少个常规分钟。如需检查一个明确区间，可增加 `--start`、`--end`、`--security`，发布时使用同样参数；对有输入的标的/频率，区间内同时比对正式日历中整个包都漏掉的日期。日历未覆盖的范围不推断；行情缺失也不推断为停牌。

发布只追加正式库未有的键。相同已发布记录、包内冲突、正式价格冲突均不覆盖。若分钟同一天已用别的规范系列，该日不混源，显示在 `alternate_series_rows`，应走专门的分钟补缺流程。已发布的同一输入重复投递不会产生版本；输入变化或正式库前进需要重新预览。原包可继续保存在投递目录以便沿来源成员和行号追溯。

投递箱当前处理股票日线和 1 分钟行情，不接收未经识别的财报、指数或其他表。如果父版本使用旧式 `daily_metadata_delta` 分层索引，预览仍可读行情，正式发布拒绝切换，以免漏掉索引层；待正式发布器兼容后再开通。

## 只读导出 Air 开发样本

```sh
ashare-data offline export-sample --release-root "$MARKET" \
  --release-id "$RELEASE_ID" --manifest-sha256 "$SOURCE_SHA256" \
  --security 600900.XSHG 000300.XSHG --start 2026-11-02 --end 2026-11-13 \
  --types bars_1d bars_1m calendar security_status --destination "$OUTPUT"
```

可选择日线、分钟线、交易日历和 SQLite 内已有的证券状态/上市记录。价格复制保留物理精度和有效逻辑分片范围，输出按标的、日期裁切，不把巨大的正式库副本拷到 Air。命令会报告零数据范围；没有补值。旧式分层正式版本仍支持从独立发布层导出新采集事实、成分及行业快照和行情，但暂不能从旧 SQLite 层导出日历或证券状态。

如果要测试新采集事实，如分红、财报版本、ST/停复牌或供应商复权事件，可添加 `scheduled_facts` 类型。同一事实的各个已观测版本会原样保留，查询仍按原始观测时间判断可见性。默认导出该类型全部事实种类，也可用重复的 `--fact-kind` 选取，例如 `--fact-kind distribution --fact-kind filing`。历史 CMES 财报全表及外部复权因子资产不属于该类型。上市/退出事实是其他数据的历史上下文，如选中则保留指定证券的原始观测（不裁掉日期区间外但会影响判断的记录）。

可用 `--types bars_1d scheduled_facts membership --fact-kind distribution --membership-group csi_index/000300 --membership-group sw_industry/801010.SI` 导出指定组别的成分与行业快照。观测点按日期筛选，覆盖请求区间的审核档案整体保留。快照不按样本证券截断，否则会伪造完整成分名单；失败记录也保留。组别无已发布记录时计数为 0。

将输出整个目录复制到 Air，用里面的 `SAMPLE.json` 查看源版本和样本 SHA；把其中 `binding.market_release.root` 设置为移动后的目录即可通过标准 MarketRelease / product 读取器查询。样本自成版本链；其中 batch 保留 source batch ID，SQLite 的 `sample_source_batch_releases` 记录源批次原先对应的正式发布版本。样本不是正式库的可写替代。
