# lx-music-recommender (`lxrec`)

为 [LX Music Desktop（洛雪音乐桌面版）](https://github.com/lyswhut/lx-music-desktop) 打造的**本地隐私优先、零核心第三方依赖**的独立音乐推荐与无感续播引擎。

不修改洛雪任何源码，不调用任何音乐平台私有推荐接口。通过洛雪官方开放 API 实时采集细粒度听歌行为，在本地构建个人偏好模型，融合「音频向量 + 标签图谱 + 公开协同关系」生成个性化与相似推荐，并以歌曲元数据形式推送回洛雪播放队列。

---

## 核心特性

- **本地隐私优先**：所有播放行为、偏好权重、软/硬排除均存储在本地 SQLite，不上传任何服务器；Web 服务默认仅绑定 `127.0.0.1`。
- **纯 Python 3.9+ 标准库零核心依赖**：核心引擎、HTTP/SSE 看板、采集器与 340 项单元测试均不依赖第三方包，`git clone` 即可直接运行。
- **14 类细粒度行为学习 + 人性化跳过语义 + 收藏双通道**：
  - 实时经 SSE 识别完播、有效收听、浅收听、中途切走、快速跳过、单曲循环、回退重听、主动点播、显式喜欢/取消/不喜欢、加入歌单、曝光未播、长暂停放弃；内置静音、暂停、卡顿、空闲、音源报错（`source_error`）与断线噪音过滤。
  - **区分「翻歌/暂避」与「真正不喜欢」**：30 秒内连切翻歌（≥2 首）、`<3s` 极短闪过与切走前 20 秒内伴随 `source_error` 的故障跳走自动判中性（零负分、不计跳过）；用户曲库（`origin="library"`）或已有喜欢/加歌单/完播历史的曲目主动跳过仅进入 2 小时短期冷却、绝不扣长期负分或拉黑；库外曲单次/偶发跳过（1–2 次）仅短期冷却，跨不同会话（≥30 分钟）累计跳过 ≥3 次才进入温和 7 天软排除；显式「不喜欢」按钮立即硬排除并可随时撤销，看板支持一键「清空软排除」。
  - 收藏反馈采用双通道：正在播放红心经 SSE 实时结算，同时后台通过 WAL 安全只读快照增量同步洛雪 `love` 收藏与自建歌单新增条目（自动幂等，不重复刷历史存量）。
- **中文公开元数据发现池与自定义「推荐配方（Mix）」**：`./lxrec discover` 基于用户曲库艺人，使用公开 iTunes Search API 歌曲元数据与内置风格同侪表，免密钥扩展库外中文曲目并补齐流派/子流派/年代标签；内置持久化可自定义的「推荐配方（MixProfile）」，支持 4 个快捷预设（`balanced` 日常均衡 / `less_familiar` 少推熟人 / `fresh` 大胆挖新 / `nostalgia` 曲库怀旧）与 4 个微调滑块——**新旧歌比例**（`discover_ratio` 0–100%，与 `发现新歌`/`智能混合`/`曲库重温` 双向联动）、**同歌手每批上限**（`max_per_artist` 1–5，合作曲拆分后按参与歌手合并计数防止单歌手霸屏；同时扩展到跨刷新的「已播 + 已预排 + 当前队列」滚动窗口，见下文 Auto-DJ）、**陌生歌手占比**（`new_artist_ratio` 硬席位保障）与**跨风格探索度**（`explore_ratio` 0–50%），改完配方即时刷新统一队列与 Auto-DJ。
- **无感自动续播（Auto-DJ）与「所见即所播」统一推荐队列**：
  - 看板底部的「推荐连播队列」与 Auto-DJ 共享同一份有序队列与持久化视图配置（`mode` / `scope` / `seed_ids` / `limit` 存在本地 SQLite）；Auto-DJ 严格从队列第 1 首（或用户点击「设为下一首」置顶的曲目）静默预排，无新行为时列表顺序保持稳定，消费/跳过/不喜欢时平滑顺延并在尾部补齐，网页关闭时后台仍按同一队列自动续播。
  - **同歌手滚动窗口（跨刷新生效，不再「每次刷新最上面一首都是同一位歌手」）**：配方里的「同歌手上限」不再只约束一次生成的批次，而是覆盖「最近 10 首已播 + 已预排 + 当前队列」这个滚动窗口——窗口内某歌手已占满上限（默认 2 首）就不再进入新队列；刚预排 / 刚播完的歌手进入 2 首的队首冷却，不领衔下一次刷新的第 1 首。已预排进洛雪的队首在口味变化触发的全量重建中保持锁定在第 1 位（旧实现会把它挤掉再按分数重选，单批内「同歌手不相邻」的编排因此被绕过），接播后立即消费并进入窗口，刷新后绝不再成为队首。交付序列重启后从事件库（Auto-DJ 推送记录 + 播放结束事件）恢复，6 小时内有效；候选不足的小曲库自动放宽窗口补位（仍守单批上限）；Auto-DJ 关闭时只影响看板队列，零推送。看板 Auto-DJ 区新增「最近已播歌手」（达上限 / 冷却中高亮），`/api/status`、`/api/autodj`、`/api/recommendations` 均带 `recent_artists` 与 `artist_window`。
  - 当前曲目正常播放满 15 秒（短歌按 30% 下限折算）且进入尾声（默认剩余 ≤ 35 秒或进度 ≥ 75%）时，经繁简统一、去冗余副标题/单曲标后缀与多艺人裁剪清洗参数后，通过 `searchPlay(playLater=true)` 静默预排下一曲，不打断当前播放、macOS 下 `open -g` 不抢前台焦点。
  - **手动「下一首」兑现成推荐**：洛雪的播放条按钮 / 快捷键 / 媒体键 / 开放 API `/skip-next` 全部走同一个 `playNext()`，它**第一优先级消费稍后播放列表**，只有列表为空（歌曲还远离尾声预排窗口）时才按列表顺序滑回试听列表。Auto-DJ 开启时会识别这种「非尾声、无报错、切到试听列表顺序下一首」的手动 next，并立刻用后台 `open -g` 播放推荐队列队首，把这次 next 兑现成推荐曲；连续快速翻歌按队列顺序逐首推进并带熔断上限。Auto-DJ 关闭、用户点选具体歌曲、暂停态点 next 时完全不干预。
  - **改主意即时一致（旧预排顶替与 ghost 跳过）**：洛雪没有公开 API 可从稍后播放列表移除指定曲目。当用户在看板点「换一首」「设为下一首」「不喜欢」或切换推荐配方/范围/种子时，若旧预排曲已滞留稍后列表，立即以新队首 `playLater=false` 顶替生效并把旧曲记作 ghost：ghost 滞留期间不再追加预排，待其下次被洛雪消费时自动跳过并接管当前队首；暂停态只记录看板提示、绝不抢播；自动尾充与同队首配方微调不触发顶替。用户在洛雪点选具体歌曲或重播当前曲（`playList` 会清空稍后列表）时旧预排不作 ghost，新歌稳定开播并过同曲冷却后按队首自动补排一次（防风暴）；点上一首（`playPrev` 不清空稍后列表）与单曲循环自然重播则保留原预排、不重复推送。
  - **中途报错脉冲抢救与防滑回试听列表接管**：实时捕获 SSE 原始 `status="error"` 脉冲（绕开 10 秒慢防抖）——若洛雪自行换源并留在原曲恢复播放则零干预；若曲目播放中途爆 `error` 后被洛雪自动跳过滑入试听列表，先优先同歌换健康源/精简关键词抢救同一首歌，抢救耗尽或已播近尾声则立刻推进统一队列队首接管（同时兼容预排落空与 30s 试听截断，带冷却与熔断防循环，严守无报错曲中手切/暂停换歌/单曲循环主权），且看板连播按钮统一走 Auto-DJ 引擎，消除旧电台让位冲突。
  - 播放遇到 `error` 时先给洛雪内部换源留足宽限（默认防抖 10 秒 + 恢复宽限 6 秒），洛雪自行恢复则不打断；确认未恢复时依次尝试同曲其它健康音源与跨源检索，全部耗尽后再从统一队列队首平滑切换下一首。
- **实时零依赖 SSE Web 看板**：单页看板（`http://127.0.0.1:23340`）通过 `/api/stream` SSE 实时同步当前播放进度、统一推荐连播队列（含可折叠「推荐配方」预设/滑块条与本批新旧歌/陌生歌手/最高单歌手分布统计，第 1 首高亮标出「即将自动续播（下一首）」或「已预排进洛雪」，支持「设为下一首」/「跳过」/「立即播放」/「不想听」）、中文行为统计、音源健康度、可撤销排除列表与后台任务进度。
- **macOS `launchd` 常驻守护**：`./lxrec service install` 一键安装登录自启后台服务；当仓库位于 `~/Desktop`、`~/Documents` 或 `~/Downloads` 等受 macOS TCC 保护目录时，自动同步轻量运行态至 `~/Library/Application Support/lxrec/`，且不覆盖已有在线数据。
- **可复现离线评测**：自带固定种子受控基准与可选 Last.fm HetRec 2011 对照。在受控合成基准上，14 条预设验收标准中 **12 条通过**（三层融合 `P@10 = 0.7245` vs 最好单层协同 `0.5855`），**2 条未达标**（惊喜度 C3、单种子冷启动 C5），详见 [`outputs/eval_report.md`](outputs/eval_report.md) 与 [`docs/05_差距与后续优化.md`](docs/05_差距与后续优化.md)。

---

## 一体化网页音乐服务（server 模式，本机 2026-12-26 实测）

不再需要洛雪桌面进程：一条命令起「无头音源解析 + lxrec 网页播放器 + 推荐队列 + Auto-DJ」：

```bash
./lxrec web          # 默认独立端口 23341、独立数据目录 data/server（首次会下载缓存 FeiChangDao 脚本）
./lxrec web --refresh-script          # 强制重新下载最新脚本
./lxrec web --script-url https://example.com/lx-source.js   # 换脚本 URL（也可 --script /本地/脚本.js）
# 浏览器打开（本机免令牌）：
open http://127.0.0.1:23341
# 手机/局域网访问（带持久化令牌；也可让 ./lxrec remote 打印终端二维码）：
./lxrec remote --port 23341 --qr
```

- **默认与线上隔离**：`./lxrec web` 使用 `standalone.port=23341`、`standalone.data_dir=data/server`，首次启动把只读曲库快照（`runtime_catalog.json` 等）复制过去，事件库/偏好/队列/令牌全新隔离；线上 `com.lxrec.daemon`（`23340`、`lx` 模式）保持原样、无损重启约定不变。老洛雪模式仍是 `server.mode="lx"` 默认值，`./lxrec serve --mode server` 可手动用自定义配置跑 server 模式。
- **无头音源解析（Node，独立进程）**：`src/lxrec/lx/source_host.mjs` 加载洛雪同款自定义音源脚本，默认配置 `source.script_url` 指向 **FeiChangDao 多源脚本** `https://raw.githubusercontent.com/pdone/lx-music-source/main/feichangdao/latest.js`（镜像 `https://gh-proxy.org/raw.githubusercontent.com/pdone/lx-music-source/main/feichangdao/latest.js` 作为 fallback），下载后缓存到数据目录 `source_cache/feichangdao.js`（带 `.meta.json`，默认 TTL 24h；网络失败回退旧缓存）。也支持 `./lxrec web --script-url <URL>`、`./lxrec web --script /path/to/lx-source.js`、`--refresh-script` 强制刷新；保留 `source.script_json` 读洛雪 `user_api.json`（gz_ 压缩脚本和普通 `.js` 都支持）。Node shim 提供 `globalThis.lx` 的 `EVENT_NAMES/request/on/send/utils`（crypto/buffer/zlib）、`currentScriptInfo/version/env`；当前 FeiChangDao v5 实测只用到 `EVENT_NAMES/request/on/send`，无需 DOM/Electron。shim 额外做了兼容：跟随最多 5 次 HTTP 重定向；模板接口返回 `audio/*`/302 时返回原模板 URL 供后端代理；兼容溯音 163 把单曲收进 `data.items[0]` 的新响应结构；对溯音酷我/163 返回的直链做 `Range: bytes=0-0` 探活，过期直链抛错触发脚本自身模板回退与跨源降级。限制：脚本若依赖 `window/document/navigator/Electron ipcRenderer`、`lx.utils` 未实现的方法或系统代理，本 shim 不支持。解析服务仅监听 `127.0.0.1:23350`，日志 `data/server/source_host.log`。
- **实测的源可用性（2026-12-26 晚，脚本 URL 与仓库旧脚本解压后 SHA-256 同为 `49486cab…`，声明源 `wy/tx/kw/kg/mg/qs`）**。搜索与解析/播放在 `/api/player/search`、`/api/player/play`、`/api/player/audio` 逐源实测；失败源自动降级到下一个有搜索能力的源，并在响应里返回 `fallback/errors`：

  | 源 | 脚本声明 | 搜索实测 | 解析 + 播放 URL 实测 | 失败原因 / 降级行为 |
  |---|---|---|---|---|
  | kw 酷我 | search, musicUrl | ✅ 「晴天 周杰伦」→ 周杰伦原曲 `MUSIC_228908` | ✅ 320k 直链，经 `/api/player/audio` `Range bytes=0-1023` 返回 `206`（总长 10,792,943）；溯音直链过期（410）时探活失败回退脚本模板 `musicapi.haitangw.net/music/kw.php`（302→Kuwo CDN，实测 Range 206） | 当前唯一全链路可用的源 |
  | wy 网易 | search, musicUrl | ❌ `api.chksz.top/api/163_search` 404 HTML → 脚本「响应解析失败」 | ❌ 最终轮 `oiapi.net/api/Music_163` 返回的直链过期（403，URL 内时间戳已过）；早先一轮新鲜链接曾实测 `206 audio/mpeg`。脚本内 wy 模板 `175.27.166.236`/`music.nxinxz.com` 均 404 | 搜索/解析自动降级 kw（《Cries in a Distance》降级到 kw 搜索匹配并返回 206） |
  | qs 汽水 | search, musicUrl, lyric | ✅ 搜索返回「晴天（杰伦）」/霖（非周杰伦原曲） | ❌ `api.qishui.com/luna/h5/track` 返回 `status_code=1000062 应用版本有风险` | 解析降级 kw；若 kw 按歌名也匹配不到则明确报错，不再错播成另一首歌 |
  | tx QQ | musicUrl | 声明不支持 | ❌ `oiapi.net/api/QQ_Music` 404、`music-api.gdstudio.xyz` 503、`175.27.166.236/kgqq/qq.php` 403、`music.nxinxz.com/kgqq/tx.php` 404 | 解析降级 kw（《愿与愁》→ kw 返回 206） |
  | kg 酷狗 | musicUrl | 声明不支持 | ❌ `music-api.gdstudio.xyz` 503、`music.haitangw.cc/kgqq/kg.php` 超时、`music.nxinxz.com/kgqq/kg.php` 404 | 解析降级 kw（《特别的人》→ kw 返回 206） |
  | mg 咪咕 | search, musicUrl | ❌ `api.xcvts.cn` 返回 502「咪咕搜索接口均不可用」→ 脚本「未找到相关歌曲」 | ❌ 同上 + 模板链路不可用 | 搜索/解析降级 kw |

  说明：仓库机器上旧 `user_api.json` 解压后的脚本与用户给的 FeiChangDao URL 内容**完全相同**，之前只测出 kw 不是脚本版本旧，而是脚本内其它平台的公共接口大面积失效；现在通过 URL 加载/缓存 + 上述兼容与跨源回退，用户实际可播的歌曲都能稳定落到可用源，且不再出现显示歌名与实际播放不一致。
- **Chrome 真实页面实测（server 模式）**：headless Chrome 打开 `http://192.168.3.200:23341/?token=...`，页面显示「网页播放器 · 无头解析」；搜索「晴天」→ 3 条结果的 DOM 渲染；点播后 `<audio>` 经 `/api/player/audio` 播放，`currentTime` 递增、`readyState=4`、`duration≈269.7`；暂停/恢复、下一首、Auto-DJ 预排/接播与推荐队首四项操作均正常（`--mute-audio` 下浏览器静音不影响后端状态）。
- **CarPlay 与 OpenSubsonic 评估（未实现）**：iPhone Safari 打开网页播放时，音频可通过蓝牙/CarPlay 音频通道出声，但需要 iPhone 浏览器页面保持播放（锁屏/切后台是否继续取决于 Safari 后台音频策略），**没有 CarPlay 屏幕 UI/车机原生控制**。若需要车机原生可控，lxrec 后端兼容 **OpenSubsonic/Subsonic** 在技术上可行：已有曲库、待播队列、播放器状态与同源音频流代理，可补最小 `/rest/ping.view`、`getAlbumList2`、`search3`、`stream`、`scrobble` 等子集并用 query `u/t/s` 鉴权映射现有用户令牌；需新增协议层与播放器状态双向映射，本次仅评估未同步实现。
- **网页播放器**：看板新增「播放器」卡片：当前曲/歌手/进度实时刷新，播放/暂停、上一首、下一首、进度拖动、音量/静音，以及推荐队首的「立即播放 / 换一首 / 设为下一首 / 不喜欢」；另支持在卡片内直接搜歌并「▶ 播放 / + 稍后」。浏览器 `<audio>` 只请求同源 `/api/player/audio`（后端带 Referer/UA 转发、支持 Range），不暴露上游直链、避免跨域/防盗链。
- **状态上报替代洛雪 SSE**：网页播放器每秒/事件（play/pause/seek/ended/error/loadedmetadata）向 `POST /api/player/state` 上报状态；后端 `WebCollector` 复用现有 `PlayTracker` 生成 `play_end`/收藏/错误等事件并驱动 Auto-DJ。实测 Auto-DJ 在当前曲稳定开播后把队首预排进后端待播队列（延迟解析 URL），自然播完自动解析并接播下一首，下一首稳定后再预排，循环生效；手动「下一首」在待播队列为空时回退到推荐队首立即播放。
- **适配层开关**：`server.mode = "lx" | "server"`（`src/lxrec/adapters.py`：`LxAdapter` 保持原洛雪行为；`WebAdapter` 使用无头解析 + 网页播放器）。`lx` 模式默认不变，`./lxrec web` / `serve --mode server` 切到 server 模式；无头解析服务失败时错误不静默（搜索/播放/状态 API 返回明确错误，`/api/status`、`/api/player` 给出原因）。
- **远程访问与令牌鉴权**：`server.host` 支持 `0.0.0.0`（`./lxrec web` 默认监听 `0.0.0.0:23341`，本机回环 `127.0.0.1` 免鉴权）。**任何非回环访问强制令牌**：支持 `?token=...`、`Authorization: Bearer <token>`、或首次带 `?token=` 打开 HTML 后种下的 `HttpOnly; SameSite=Lax` Cookie；无/错/已吊销/已禁用令牌返回 `401`。令牌持久化在数据目录 `remote_token`（0600）并绑定用户；`./lxrec remote --port 23341 --qr` 打印本机/局域网带令牌链接与纯标准库生成的终端二维码（已用 macOS Vision 解码验证）。本机实测 `http://192.168.3.200:23341/api/status` 无令牌 401、带令牌 200，HTML 带令牌 200 并种 Cookie，`/api/player/search`、`/api/player/play`、`/api/player/audio` Range 全部通过。**Tailscale 当前为 stopped（未替用户启动/改网络）**：本机实测未启用，因此 `./lxrec remote` 只显示「当前未启用」；若用户自行 `tailscale up`，再运行 `./lxrec remote --port 23341` 会打印 `http://<tailscale-ip>:23341/?token=...`（`tailscale status --json` BackendState=Running 时才列出）。
- **多用户数据模型**：SQLite 新增 `users`、`tokens`、`user_state` 表，`events/settled_plays/pushes` 增加 `user_id`（旧库首次启动自动加列迁移，先备份 `<db>.pre-multiuser.bak`，历史数据归属 `default`；`state` 保留为 default 的兼容镜像，旧代码只读仍可读）；每个用户独立推荐配方、偏好/排除、收藏、Auto-DJ 开关参数、当前队列/待播/预排/ghost、播放器状态与令牌；解析服务共享。旧洛雪模式默认单用户 `default`，旧测试不回归。实测 `alice` 喜欢一首歌后 `bob` 的 `/api/preferences` 仍为 0 事件，`alice` 的令牌在非回环访问看不到 `bob` 的播放器/状态，吊销令牌/禁用用户后立即 401。CLI：`./lxrec users add <id>`、`users list`、`users token <id> [--label]`、`users tokens <id>`、`users revoke --token <t>`、`users disable|enable <id>`（默认连本机运行中服务的回环管理员接口，服务未启动时直接读写 DB）；也支持 `POST /api/users`（仅回环可用，非回环 403）。默认用户令牌来自 `./lxrec remote [--user <id>]`。
- **Docker 化（本机写了 Dockerfile，未在远端部署）**：`Dockerfile` 基于 `node:24-bookworm-slim` + `python3`（核心零第三方 Python 依赖），`config/docker.json` 默认 `paths.data_dir=/data`、`server.host=0.0.0.0:23341`，默认从 FeiChangDao URL 下载脚本到 `/data/source_cache/feichangdao.js`（首次启动需出网；也可挂载本地脚本并设置 `source.script=/scripts/lx-source.js` 覆盖）。运行时挂载数据卷 `/data` 即可。还差：实际 `docker build/run` 验证、HTTPS/TLS 反代（公网必须加）、手机/服务器网络对脚本上游公共接口的可用性监控，以及多用户开放注册策略（尚未定）。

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
| `python3 -m unittest discover -s tests` | 运行全部 340 项单元测试（纯标准库，实测约 41 秒） |
| `./lxrec init [--force]` | 按固定种子生成受控合成基准到 `data/`（约 1.5 秒） |
| `./lxrec probe` | 检查洛雪开放 API（`127.0.0.1:23330`）连通性 |
| `./lxrec import-lx [--db PATH \| --backup FILE]` | WAL 安全只读导入洛雪本地曲库（或备份 JSON） |
| `./lxrec discover [--offline]` | 通过公开元数据扩展中文发现新歌候选池 |
| `./lxrec enrich-tags [--offline]` | 通过 MusicBrainz / Wikidata 补全艺人元数据与人声性别标签 |
| `./lxrec serve [--demo] [--no-collect] [--port N] [--mode lx\|server] [--host H]` | 启动本地 Web 看板与 API/SSE 服务（默认端口 `23340`，默认 `lx` 模式） |
| `./lxrec web [--port 23341] [--no-autodj]` | 一键启动一体化网页音乐服务（server 模式：无头解析 + 网页播放器 + Auto-DJ，独立数据目录 `data/server`） |
| `./lxrec remote [--port N] [--user U] [--qr]` | 打印本机/局域网/Tailscale 访问链接、令牌与终端二维码 |
| `./lxrec users <list\|add\|token\|tokens\|revoke\|disable\|enable> ...` | 多用户与设备令牌管理（优先走运行中服务的回环管理员接口，未启动时读写本地库） |
| `./lxrec service install \| status \| uninstall` | （macOS）管理 `launchd` 常驻后台服务 |
| `./lxrec autodj on \| off \| status [--scope ...]` | 控制无感自动续播开关与查看下一首预告、最近已播歌手与同歌手滚动窗口 |
| `./lxrec mix status \| preset <name> \| set [...]` | 查看或调整自定义推荐配方（新旧歌/同歌手上限/陌生歌手/探索比例） |
| `./lxrec recommend [--demo] [--mode ...] [--push]` | 命令行生成推荐，可选演练或推送至洛雪 |
| `./lxrec collect [--wait]` | 仅在命令行后台采集播放行为（不启看板） |
| `./lxrec export [--days N] [--out FILE]` | 导出本地行为事件为 JSON Lines |
| `./lxrec fetch-hetrec` | 下载可选公开数据集 Last.fm HetRec 2011（不随仓库分发） |
| `./lxrec eval [--quick]` | 运行离线评测（`--quick` 约 45 秒冒烟，完整约 11 分钟） |
| `./lxrec embed-audio [--relaunch]` | 可选：在独立 `.venv-audio` 中运行 LAION-CLAP 流式音频向量计算 |
| `./lxrec livecheck [--launch]` | 后台静音端到端联调脚本（完成后自动恢复播放器状态） |
| `python3 tools/replay_queue_heads.py --data-dir <在线数据目录> --hours 1` | 用真实事件库只读回放最近 N 小时的「刷新后队首」，给出歌手分布（`--no-window` 对照关闭滚动窗口的旧行为；推送全部 mock） |

---

## 同歌手多样性：真实事件库回放（实测）

用户反馈「推荐列表实时刷新后，最上面一首总是林俊杰」。用 `tools/replay_queue_heads.py` 对修复前的在线事件库（905 条事件）做只读回放，查实的根因有三条：

1. **同歌手上限只在单批内生效**：`max_per_artist` / 陌生歌手占比只约束一次生成的 10 首，跨刷新的「最近已播 + 已预排 + 当前队列」没有任何同歌手约束；曲目级的最近 20 首排除只能保证不重复同一首歌。队首 = 候选池里剩余分数最高的发现池曲目，于是同一位歌手的热门曲一首接一首地领衔（真实日志：2026-12-20 当天 12 次 Auto-DJ 推送里 11 次是林俊杰，最后一小时的 6 次预排全部是林俊杰）。
2. **全量重建把已预排的队首挤出了第 1 位**：已预排曲会进入「最近交付历史」，而重建时锁定队首只要出现在排除集里就会被丢弃，于是每次完播 / 红心触发的刷新都重新按分数选「下一首」，单批内「同歌手不相邻」的编排被绕过。
3. **重启后交付历史清空**：运行期历史不落盘，重启后队首立刻回到最近霸屏的歌手。

回放最近 1 小时（7 首真实播放，每首开播稳定 3s 后记录 Auto-DJ 预排的队首）：

| 版本 | 刷新后队首序列 | 歌手分布 | 最长同歌手连续 |
|---|---|---|---|
| 修复前（旧代码，`cf868c9`） | 林俊杰 ×3 → 薛之谦 ×4 | 林俊杰 3 / 薛之谦 4 | 4 首 |
| 修复后（滚动窗口 + 冷却 + 锁定队首） | 薛之谦 → 周杰伦 → 薛之谦 → 任然 → 王力宏 → 任然 → 薛之谦 | 薛之谦 3 / 任然 2 / 周杰伦 1 / 王力宏 1 | 1 首 |

从同一状态出发的闭环推演（假设每首听完，共 12 首）：修复前为薛之谦 9 / 任然 2 / 林俊杰 1（最长连续 8 首）；修复后为 10 位歌手（薛之谦 2 / 林俊杰 2，其余各 1，最长连续 1 首）——林俊杰在最近 10 首的窗口滚过去之后才回到队列。注：回放用的是当前曲库快照，期间被红心收藏的发现曲已升级为曲库歌，所以修复前的回放序列是「先林俊杰后薛之谦」的同一机制，而不是真实日志里的 6 连林俊杰。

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
├── tests/                       # 340 项自包含单元测试
├── outputs/                     # 受控离线评测报告（eval_report.md）、原始结果（results.json）与收敛曲线 SVG
├── tools/idle_watch.sh          # macOS 键鼠空闲外部噪音上报辅助脚本
├── tools/replay_queue_heads.py   # 真实事件库只读回放：连续队首与歌手分布（同歌手滚动窗口的复现 / 验证）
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
