# Global IPTV Checker

全球公开 IPTV 频道连通性检测：GitHub Actions 每 12 小时抓取
[iptv-org](https://github.com/iptv-org/iptv) 与
[Free-TV](https://github.com/Free-TV/IPTV) 的公开播放列表，合并去重后逐条实测，
只保留真正能播的频道，电视 App 直接订阅生成的链接即可，不需要服务器。

## 订阅链接

把 `<owner>` 换成仓库所有者（首次运行完成后生效）：

- 精选版（每台一条最佳源，推荐）：
  `https://raw.githubusercontent.com/<owner>/global-iptv-checker/main/output/best.m3u`
- 完整版（所有测通的源，含备用线路）：
  `https://raw.githubusercontent.com/<owner>/global-iptv-checker/main/output/online.m3u`
- 按国家/地区拆分：`output/by-country/<国家代码>.m3u`，文件内按分类分组。
  例：美国 `.../output/by-country/us.m3u`、英国 `uk.m3u`、日本 `jp.m3u`、中国 `cn.m3u`
- 按分类拆分：`output/by-category/<分类>.m3u`，文件内按国家分组。
  例：新闻 `.../output/by-category/news.m3u`、体育 `sports.m3u`、电影 `movies.m3u`、纪录片 `documentary.m3u`
- 中国版：`output/china.m3u`。测通的中国频道 + `sources/china-official.m3u`
  里人工整理的广电官方域名 HLS 流（央视+/CGTN、浙江/广东/江西/山东等卫视
  与地方台），按央视/卫视/地方分组，带 fanmingming EPG。官方流多为大陆
  地区限制，GitHub 机房测不通也保留，需在国内网络播放。
- 拆分索引：`output/index.json`（每个国家/分类的频道数与路径）
- 检测报告：`output/report.json`（汇总：总数、测通数、按状态/来源统计；逐条记录不入库，避免 git 历史膨胀）

在 VesperTV / Kodi / IPTVnator 等播放器里添加 M3U 链接，设置每 12–24 小时自动更新。

## 检测方法

只看 HTTP 200 不算数。每条源要通过三级才算在线：

1. 拉取 HLS 清单（master 清单则选最高码率 variant 再拉 media 清单）；
2. 下载第一段真实分片（Range 请求，最多 128 KB）；
3. 校验分片确实是媒体数据（MPEG-TS 同步字节 / fMP4 / FLV），返回网页的一律判失效。

评分综合延迟、分片下载速度、分辨率和 HTTPS；同名频道在 `best.m3u`
里只留评分最高的一条。

状态分类：`online` 在线、`blocked` 401/403/451（多为地区限制）、
`http_error` 其他 HTTP 错误、`timeout` 超时、`invalid` 返回的不是流、`error` 连接/SSL 错误。

## 注意

- 检测在 GitHub 机房进行：测通不保证你家网络能播（地区限制、运营商线路），
  测不通也可能只是机房 IP 被拦。本地精测可用桌面工具再筛一遍。
- 只收公开/免费频道源，不含付费订阅。不要把带账号、密码或 token 的
  私人源放进这个公开仓库。
- 礼貌限流：全局并发 48、单主机并发 3、每条源最多拉清单 + 128 KB 分片。
  不要把定时改得太密，避免给源站造成负担。
- EPG 节目单：`sources.json` 的 `epg_url` 默认为空。全球一份 EPG 太大，
  建议按常看地区填 iptv-org/epg 的区域指南，或在播放器里单独添加。

## 本地运行

```bash
python3 src/check_iptv.py --limit 200        # 先小批量试
python3 src/check_iptv.py                    # 全量全球检测
python3 -m unittest discover -s tests        # 单元测试
```

纯 Python 标准库，无第三方依赖。源列表在 `sources.json`，可自行增删公开源。

## 手动触发

仓库 Actions 页 → “Check global IPTV streams” → Run workflow。
首次推送后请手动跑一次，生成 `output/` 下的订阅文件；之后每 12 小时自动更新。
