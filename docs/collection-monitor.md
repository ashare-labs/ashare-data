# 采集水位与告警

采集监控独立于采集器和正式库写入。它读取任务回执与当前已提交的 `MarketRelease`，原子更新一份小型状态报告。报告里不会把 staging 里的响应、下载日志或待导入文件当作正式库数据。价格水位来自正式分片；覆盖来自同一正式版本的缺口记录，有日期却无覆盖证据时显示「未知」。报表、事件和成分的日期口径分别为披露/观察日期，不代表每天要有新事件。

## 配置示例

将绝对路径替换为当前环境的路径。未安装的任务不要先写到 `jobs`；已启用的市场任务、每日监控和更新时限分别配置，不依赖机器本地时区。

```json
{
  "release_root": "/Volumes/新加卷/ashare-data",
  "fresh_seconds": 900,
  "calendar_db": "/path/to/market-updater/control.sqlite3",
  "jobs": {
    "market": {
      "label": "盘后正式发布",
      "report": "/path/to/market-updater/market-evening-latest.json"
    },
    "registry": {
      "label": "免费源采集",
      "report": "/path/to/daily-state/latest.json",
      "lock": "/path/to/daily-state/registry.lock"
    },
    "facts": {
      "label": "公司事件与财报",
      "format": "dated_facts",
      "report": "/path/to/facts-staging/{day}/result.json",
      "lock": "/path/to/facts-staging/scheduled-facts.lock"
    }
  },
  "feeds": [
    {"id":"equity","label":"个股日线","frequency":"session","due":"22:30","tables":["bars_1d"],"asset_class":"equity","coverage_kind":"daily","job":"market"},
    {"id":"benchmark","label":"基准指数日线","frequency":"session","due":"22:30","tables":["bars_1d"],"asset_class":"index","securities":["000300.XSHG","000905.XSHG"],"coverage_kind":"benchmark","job":"market"},
    {"id":"minute","label":"个股 1 分钟线","frequency":"session","due":"22:30","tables":["bars_1m"],"asset_class":"equity","coverage_kind":"minute","job":"market"},
    {"id":"actions","label":"分红送转","frequency":"event","due":"23:30","scheduled_fact_kind":"distribution","date_columns":{"corporate_action.events":"announcement_date"},"job":"facts"},
    {"id":"factors","label":"复权因子","frequency":"event","due":"23:30","scheduled_fact_kind":"factor","date_columns":{"reference.factor_observations":"trade_date"},"job":"facts"},
    {"id":"status","label":"证券状态","frequency":"session","due":"23:30","scheduled_fact_kind":"security_status","scheduled_fact_date":"effective_date","date_columns":{"reference.security_status":"trade_date"},"job":"facts"},
    {"id":"lifetime","label":"上市与退市","frequency":"event","due":"23:30","scheduled_fact_kind":"security_lifetime","job":"facts"},
    {"id":"filing","label":"财报","frequency":"event","due":"23:30","scheduled_fact_kind":"filing","date_columns":{"financial.disclosure_events":"published_date"},"job":"facts"},
    {"id":"index-members","label":"指数成分","frequency":"session","due":"22:30","membership_kind":"csi_index","membership_groups":["000300","000905"]},
    {"id":"industry","label":"行业分类","frequency":"session","due":"22:30","membership_kind":"sw_industry"}
  ]
}
```

- `session` 优先按正式库的交易/休市日期判断，可选用采集器控制库已经核对的日历补充预期日期，但不把它用作正式库水位。日历没覆盖时，不猜测工作日是否有交易。 `daily`、`weekly`（默认周一，可填整数 `weekday`，周一为 0）、`monthly` 支持按自然日、周、月检查。 `event` 只判断观察任务是否完成，不要求当天有新公告或数据。
- `tables` 读正式分片日期字段，`date_columns` 读取未保存日期字段的正式扩展表。二者都只在版本或配置变化时重新计算。 `membership_groups` 仅填确实在计划中的分组；不填时只会统计当日已经记录的成功/失败组，不假定全量计划已覆盖。
- 状态报告不暴露路径、原始错误栈或 webhook。状态或回执尚不可用时会明确显示未知或不可用。外置盘掉线不会把此前缺口误报为已恢复。
- 推送告警可选。给配置增加 `notifications_file` 指向主机上权限为 0600 的 JSON（`alert_url` 和/或 `heartbeat_url`）。也可通过服务环境传入 `ASHARE_COLLECTION_ALERT_URL`、`ASHARE_COLLECTION_HEARTBEAT_URL`。不在代码库、LaunchAgent 文件或前端填写 URL。 `alert_url` 接收 JSON POST `{"opened": {...}, "recovered": {...}}`，只在状态变化时发送，失败下轮重试。 `heartbeat_url` 每轮收到空 POST，配置在 Mini 之外的监控服务；超过指定心跳间隔加宽限期时，由外部服务发「Mini 或网络离线」告警。Mini 本机不能对自身关机发通知。

## 开发验证与部署

```sh
/path/to/market-python scripts/monitor_collection.py --config /path/monitor.json --output /path/collection-status.json
/path/to/market-python scripts/render_collection_monitor.py \
  --python /path/to/market-python --config /path/monitor.json \
  --report /path/collection-status.json --output /path/local.ashare-data.collection-monitor.plist
```

第一条默认不送通知。第二条只生成 LaunchAgent，不安装；核对配置后以约定的 Mini 用户安装，默认每 5 分钟运行。首次扫描大型发布清单可能较慢，按同一个正式版本复跑只读小型缓存、当前指针和任务回执。

运行 `setup_scheduled_collection.py` 时默认在 updater 根目录生成 `monitor.json` 与监控 LaunchAgent，保留已有自定义配置。将输出的 `collection_status_path` 填入 `deployment.json` 的 product profile（或设置优先级更高的 `ASHARE_COLLECTION_STATUS_PATH` 环境变量）。QuantWeb 的主导航和首页均可进入「采集水位」。公开的账号部署由 quant-service 在既有登录态下代理，不需要客户端配置正式库路径。未配置时页面不伪装为正常，报告过期时会显示上次时间和过期提醒。
