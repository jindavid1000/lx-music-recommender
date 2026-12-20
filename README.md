# lx-music-recommender (`lxrec`)

为 [LX Music Desktop（洛雪音乐桌面版）](https://github.com/lyswhut/lx-music-desktop) 打造的**本地隐私优先、零核心第三方依赖**的独立音乐推荐与无感续播引擎。

不修改洛雪任何源码，不调用任何音乐平台私有推荐接口。通过洛雪官方开放 API 实时采集细粒度听歌行为，在本地构建个人偏好模型，融合「音频向量 + 标签图谱 + 公开协同关系」生成个性化与相似推荐，并以歌曲元数据形式推送回洛雪播放队列。

---

## 核心特性

- **本地隐私优先**：所有播放行为、偏好权重、软/硬排除均存储在本地 SQLite，不上传任何服务器；Web 服务默认仅绑定 `127.0.0.1`。
- **纯 Python 3.9+ 标准库零核心依赖**：核心引擎、HTTP/SSE 看板、采集器与 307 项单元测试均不依赖第三方包，`git clone` 即可直接运行。
- **14 类细粒度行为学习 + 人性化跳过语义 + 收藏双通道**：
  - 实时经 SSE 识别完播、有效收听、浅收听、中途切走、快速跳过、单曲循环、回退重听、主动点播、显式喜欢/取消/不喜欢、加入歌单、曝光未播、长暂停放弃；内置静音、暂停、卡顿、空闲、音源报错（`source_error`）与断线噪音过滤。
  - **区分「翻歌/暂避」与「真正不喜欢」**：30 秒内连切翻歌（≥2 首）、`<3s` 极短闪过与切走前 20 秒内伴随 `source_error` 的故障跳走自动判中性（零负分、不计跳过）；用户曲库（`origin="library"`）或已有喜欢/加歌单/完播历史的曲目主动跳过仅进入 2 小时短期冷却、绝不扣长期负分或拉黑；库外曲单次/偶发跳过（1–2 次）仅短期冷却，跨不同会话（≥30 分钟）累计跳过 ≥3 次才进入温和 7 天软排除；显式「不喜欢」按钮立即硬排除并可随时撤销，看板支持一键「清空软排除」。
  - 收藏反馈采用双通道：正在播放红心经 SSE 实时结算，同时后台通过 WAL 安全只读快照增量同步洛雪 `love` 收藏与自建歌单新增条目（自动幂等，不重复刷历史存量）。
- **中文公开元数据发现池与自定义「推荐配方（Mix）」**：`./lxrec discover` 基于用户曲库艺人，使用公开 iTunes Search API 歌曲元数据与内置风格同侪表，免密钥扩展库外中文曲目并补齐流派/子流派/年代标签；内置持久化可自定义的「推荐配方（MixProfile）」，支持 4 个快捷预设（`balanced` 日常均衡 / `less_familiar` 少推熟人 / `fresh` 大胆挖新 / `nostalgia` 曲库怀旧）与 4 个微调滑块——**新旧歌比例**（`discover_ratio` 0–100%，与 `发现新歌`/`智能混合`/`曲库重温` 双向联动）、**同歌手每批上限**（`max_per_artist` 1–5，合作曲拆分后按参与歌手合并计数防止单歌手霸屏）、**陌生歌手占比**（`new_artist_ratio` 硬席位保障）与**跨风格探索度**（`explore_ratio` 0–50%），改完配方即时刷新统一队列与 Auto-DJ。
- **无感自动续播（Auto-DJ）与「所见即所播」统一推荐队列**：
  - 看板底部的「推荐连播队列」与 Auto-DJ 共享同一份有序队列与持久化视图配置（`mode` / `scope` / `seed_ids` / `limit` 存在本地 SQLite）；Auto-DJ 严格从队列第 1 首（或用户点击「设为下一首」置顶的曲目）静默预排，无新行为时列表顺序保持稳定，消费/跳过/不喜欢时平滑顺延并在尾部补齐，网页关闭时后台仍按同一队列自动续播。
  - 当前曲目正常播放满 15 秒（短歌按 30% 下限折算）且进入尾声（默认剩余 ≤ 35 秒或进度 ≥ 75%）时，经繁简统一、去冗余副标题/单曲标后缀与多艺人裁剪清洗参数后，通过 `searchPlay(playLater=true)` 静默预排下一曲，不打断当前播放、macOS 下 `open -g` 不抢前台焦点。
  - **手动「下一首」兑现成推荐**：洛雪的播放条按钮 / 快捷键 / 媒体键 / 开放 API `/skip-next` 全部走同一个 `playNext()`，它**第一优先级消费稍后播放列表**，只有列表为空（歌曲还远离尾声预排窗口）时才按列表顺序滑回试听列表。Auto-DJ 开启时会识别这种「非尾声、无报错、切到试听列表顺序下一首」的手动 next，并立刻用后台 `open -g` 播放推荐队列队首，把这次 next 兑现成推荐曲；连续快速翻歌按队列顺序逐首推进并带熔断上限。Auto-DJ 关闭、用户点选具体歌曲、暂停态点 next 时完全不干预。
  - **改主意即时一致（旧预排顶替与 ghost 跳过）**：洛雪没有公开 API 可从稍后播放列表移除指定曲目。当用户在看板点「换一首」「设为下一首」「不喜欢」或切换推荐配方/范围/种子时，若旧预排曲已滞留稍后列表，立即以新队首 `playLater=false` 顶替生效并把旧曲记作 ghost：ghost 滞留期间不再追加预排，待其下次被洛雪消费时自动跳过并接管当前队首；暂停态只记录看板提示、绝不抢播；自动尾充与同队首配方微调不触发顶替。用户在洛雪点选具体歌曲或重播当前曲（`playList` 会清空稍后列表）时旧预排不作 ghost，新歌稳定开播并过同曲冷却后按队首自动补排一次（防风暴）；点上一首（`playPrev` 不清空稍后列表）与单曲循环自然重播则保留原预排、不重复推送。
  - **中途报错脉冲抢救与防滑回试听列表接管**：实时捕获 SSE 原始 `status="error"` 脉冲（绕开 10 秒慢防抖）——若洛雪自行换源并留在原曲恢复播放则零干预；若曲目播放中途爆 `error` 后被洛雪自动跳过滑入试听列表，先优先同歌换健康源/精简关键词抢救同一首歌，抢救耗尽或已播近尾声则立刻推进统一队列队首接管（同时兼容预排落空与 30s 试听截断，带冷却与熔断防循环，严守无报错曲中手切/暂停换歌/单曲循环主权），且看板连播按钮统一走 Auto-DJ 引擎，消除旧电台让位冲突。
  - 播放遇到 `error` 时先给洛雪内部换源留足宽限（默认防抖 10 秒 + 恢复宽限 6 秒），洛雪自行恢复则不打断；确认未恢复时依次尝试同曲其它健康音源与跨源检索，全部耗尽后再从统一队列队首平滑切换下一首。
- **实时零依赖 SSE Web 看板**：单页看板（`http://127.0.0.1:23340`）通过 `/api/stream` SSE 实时同步当前播放进度、统一推荐连播队列（含可折叠「推荐配方」预设/滑块条与本批新旧歌/陌生歌手/最高单歌手分布统计，第 1 首高亮标出「即将自动续播（下一首）」或「已预排进洛雪」，支持「设为下一首」/「跳过」/「立即播放」/「不想听」）、中文行为统计、音源健康度、可撤销排除列表与后台任务进度。
- **macOS `launchd` 常驻守护**：`./lxrec service install` 一键安装登录自启后台服务；当仓库位于 `~/Desktop`、`~/Documents` 或 `~/Downloads` 等受 macOS TCC 保护目录时，自动同步轻量运行态至 `~/Library/Application Support/lxrec/`，且不覆盖已有在线数据。
- **可复现离线评测**：自带固定种子受控基准与可选 Last.fm HetRec 2011 对照。在受控合成基准上，14 条预设验收标准中 **12 条通过**（三层融合 `P@10 = 0.7245` vs 最好单层协同 `0.5855`），**2 条未达标**（惊喜度 C3、单种子冷启动 C5），详见 [`outputs/eval_report.md`](outputs/eval_report.md) 与 [`docs/05_差距与后续优化.md`](docs/05_差距与后续优化.md)。

---

## 快速上手

### 1. 零门槛演示模式（无需启动洛雪）

```bash
git clone https://github.com/jindavid1000/lx-music-recommender.git
cd lx-music-recommender

./lxrec init && ./lxrec serve --demo
```

访问 <http://127.0.0.1:23340> 即可体验合成曲库下的推荐看板、偏好更新与排除撤销；命令行可直接试跑：

```bash
./lxrec recommend --demo --mode personalized --n 5
```

### 2. 日常对接洛雪桌面版（3 步）

1. **开启洛雪开放 API**  
   在 LX Music Desktop 中进入 **设置 → 开放 API → 勾选“启用开放 API 服务”**（保持默认端口 `23330`，不要开启局域网访问），执行探测确认连通：
   ```bash
   ./lxrec probe
   ```
2. **导入曲库并构建发现池**
   ```bash
   ./lxrec import-lx      # WAL 安全只读导入洛雪歌单条目，用于按 ID 精确播放
   ./lxrec discover       # 基于公开元数据扩展中文发现新歌候选池
   ```
3. **启动服务 / 安装常驻守护**
   ```bash
   ./lxrec serve                    # 前台运行，访问 http://127.0.0.1:23340
   # 或（macOS 登录自启后台守护）：
   ./lxrec service install
   ./lxrec service status
   ```

如需开启无感自动续播（Auto-DJ）：

```bash
./lxrec autodj on --scope mixed     # 可选 mixed / discover / library
./lxrec autodj status
```

---

## 常用命令速览

| 命令 | 说明 |
|---|---|
| `python3 -m unittest discover -s tests` | 运行全部 307 项单元测试（纯标准库，实测约 36 秒） |
| `./lxrec init [--force]` | 按固定种子生成受控合成基准到 `data/`（约 1.5 秒） |
| `./lxrec probe` | 检查洛雪开放 API（`127.0.0.1:23330`）连通性 |
| `./lxrec import-lx [--db PATH \| --backup FILE]` | WAL 安全只读导入洛雪本地曲库（或备份 JSON） |
| `./lxrec discover [--offline]` | 通过公开元数据扩展中文发现新歌候选池 |
| `./lxrec enrich-tags [--offline]` | 通过 MusicBrainz / Wikidata 补全艺人元数据与人声性别标签 |
| `./lxrec serve [--demo] [--no-collect] [--port N]` | 启动本地 Web 看板与 API/SSE 服务（默认端口 `23340`） |
| `./lxrec service install \| status \| uninstall` | （macOS）管理 `launchd` 常驻后台服务 |
| `./lxrec autodj on \| off \| status [--scope ...]` | 控制无感自动续播开关与查看下一首预告 |
| `./lxrec mix status \| preset <name> \| set [...]` | 查看或调整自定义推荐配方（新旧歌/同歌手上限/陌生歌手/探索比例） |
| `./lxrec recommend [--demo] [--mode ...] [--push]` | 命令行生成推荐，可选演练或推送至洛雪 |
| `./lxrec collect [--wait]` | 仅在命令行后台采集播放行为（不启看板） |
| `./lxrec export [--days N] [--out FILE]` | 导出本地行为事件为 JSON Lines |
| `./lxrec fetch-hetrec` | 下载可选公开数据集 Last.fm HetRec 2011（不随仓库分发） |
| `./lxrec eval [--quick]` | 运行离线评测（`--quick` 约 45 秒冒烟，完整约 11 分钟） |
| `./lxrec embed-audio [--relaunch]` | 可选：在独立 `.venv-audio` 中运行 LAION-CLAP 流式音频向量计算 |
| `./lxrec livecheck [--launch]` | 后台静音端到端联调脚本（完成后自动恢复播放器状态） |

---

## 架构与文档速览

```text
├── config/default.json          # 全部权重、阈值、采样与路径的唯一配置来源（本地覆盖用 config/local.json）
├── src/lxrec/
│   ├── signals/                 # 14 类行为信号判定、噪音过滤、会话聚合、衰减饱和、排除与 SQLite 存储
│   ├── rec/                     # 音频层 / 标签图谱层 / 公开协同层、三层融合、MMR 重排与探索惊喜位
│   ├── lx/                      # 开放 API (SSE)、Scheme URL 推送、统一队列 & Auto-DJ、WAL 导入、发现池、守护进程、可选 CLAP
│   ├── eval/                    # 受控基准生成、闭环仿真、Bootstrap 置信区间、指标与报告渲染
│   ├── web/                     # 零依赖实时 SSE 单页看板（HTML / CSS / JS）
│   ├── server.py                # 本地 HTTP / SSE 服务、后台任务、音源健康路由与反馈闭环
│   └── cli.py                   # 命令行入口（./lxrec）
├── tests/                       # 307 项自包含单元测试
├── outputs/                     # 受控离线评测报告（eval_report.md）、原始结果（results.json）与收敛曲线 SVG
├── tools/idle_watch.sh          # macOS 键鼠空闲外部噪音上报辅助脚本
└── docs/                        # 架构设计、评测、行为信号与部署文档
```

深度文档：

- [`docs/01_方案选型报告.md`](docs/01_方案选型报告.md) — 洛雪扩展接口调研、外部服务 / 插件 / fork 三条路线对比与整体流水线
- [`docs/02_评测方案与结果.md`](docs/02_评测方案与结果.md) — 受控基准与 HetRec 2011 评测协议、14 条达标标准与实测消融表
- [`docs/03_行为信号与权重配置.md`](docs/03_行为信号与权重配置.md) — 14 类行为信号判定规则、噪音过滤、参数配置表与消融实验
- [`docs/04_部署与洛雪对接.md`](docs/04_部署与洛雪对接.md) — 完整安装、开放 API 与 Scheme URL 细节、HTTP API 参考与排错指引
- [`docs/05_差距与后续优化.md`](docs/05_差距与后续优化.md) — 与主流商业 App 的客观差距、未达标项原因分析与后续优化路线

---

## 平台支持现状

- **macOS**：已在 **macOS（Python 3.9+）配合 LX Music Desktop v2.12.7** 完整实测验证（开放 API SSE 采集、WAL 安全曲库导入与增量同步、Scheme URL 后台无抢焦点推送、Auto-DJ 无感续播、换源宽限与多源抢救、实时看板、`launchd` 常驻守护与 TCC 目录隔离）。
- **Windows / Linux**：**暂未实测**。Windows 与 Linux 下的默认洛雪数据库路径探测、Scheme URL 协议唤起行为以及系统后台守护配置均未经过实机验证，欢迎社区反馈与 PR。

---

## 合规与免责声明

- **无隶属关系**：本项目为独立开源工具，与 `lyswhut/lx-music-desktop` 官方项目没有任何隶属或合作关系。
- **元数据与行为边界**：本项目仅在本地处理用户的听歌行为分析与公开歌曲元数据推荐，**不抓取、不缓存、不分发任何音频文件**，**不内置或提供任何第三方音源脚本**，**不调用任何音乐平台的私有推荐接口**。
- **第三方可选资源**：可选的 LAION-CLAP 音频向量模型（通过用户自行配置的 `.venv-audio` 下载）与 Last.fm HetRec 2011 评测数据集（通过 `./lxrec fetch-hetrec` 下载）均不随本仓库分发，请用户通过上游官方渠道自行获取并严格遵循对应上游许可协议。

---

## 许可证

本项目代码基于 [MIT License](LICENSE) 开源（`Copyright (c) 2026 jindavid1000`）。
