# Changelog

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [0.5.4] — 2027-01-02

**下载源：设置页里可切镜像/官方/自动；默认源失败自动换备选；catalog 默认地址失败换最近资产。**

### 一、设置页多一个「下载源」子菜单

按 `s` → 选中「下载源」→ Enter 进三项子菜单（当前那个会标「← 当前」）：

| 项 | 写的 download_base | 含义 |
|---|---|---|
| 镜像源 | `https://hf-mirror.com` | 默认源 resolve 直链只用 hf-mirror |
| 官方源 | `https://huggingface.co` | 只用 huggingface.co |
| 自动 | ``（空） | 跟随 catalog.endpoint，失败换另一个源 |

选完立刻写回 `config.toml`（`save_download_base`，其它行原样保留）并马上生效；
状态行提示「下载源已设为 …」。设置页底部信息多一行 `下载源 <当前 base>`。

`config.toml` 的 `download_base` 现在也接受预设名 `mirror` / `official`
（`load_config` 里会换成 URL）。

### 二、默认源失败自动换备选源重试

`download_bases(cfg, catalog)`：

* `download_base` 非空（钉了镜像/官方）→ **只有一个 base**，不换
* 空（自动）→ `[catalog.endpoint 或 hf-mirror, 另一个源]`（hf-mirror ↔ huggingface.co）

`Downloader.base_urls` 存这个列表；`fetch()` 默认源（没给自定义直链）失败且**未取消**时，
换下一个 base 再下（`task.detail` 会先提示「主源失败，换备选源重试（…）」）。自定义直链不参与。

### 三、catalog 默认地址失败 → 换最近几次 Release 的资产

`CatalogStore._fetch_remote`：默认 `catalog_url` 拉取失败时，调 GitHub API
（`releases?per_page=8`）取最近 `catalog*` Release，逐个换它们的 `catalog.json`
重试（最多 4 个），状态显示「远程失败，换最近资产重试（2/5）…」。
全部失败才退到旧缓存/种子。自定义 url 不参与。

### 四、页面提示

* 索引来源页 →「自定义链接」下面列两行可选链接：镜像 `catalog-*` / 官方
  `catalog-hf-*`（同一路径，tag 带 -hf）。
* 下载设置页 →「自定义直链」下面列出可填格式
  `<源>/<owner>/<repo>/resolve/main/<文件路径>` + 当前文件的例子。

### 测试

新增 `tests/test_v054_download_source.py`（38 项）：download_bases 各模式、
Downloader.base_urls、设置页子菜单切换写 config.toml、_norm/save、
404 主源→备源成功、取消不换源。修改 `test_settings.py`（设置页 5 项）。
全部 23 套通过。

## [0.5.3] — 2027-01-02

**搜索后按返回先关搜索；下载源可配；catalog 分片快路径。**

### 一、搜索后退一层：先清搜索筛选，再按一次才回上一层

用户反馈：进家族 → 搜索 → 进模型 → 退出来筛选还在 → 再退直接回家族页，
而不是「关掉搜索结果」。

| 位置 | 改动 |
|---|---|
| `tui.App.back()` | 当前层有搜索过滤（模型层 `filter.keyword`、家族层 `fam_kw`）时，
先 `clear_search()` 清掉筛选、停在当前层；再按一次才真的往上退 |
| `tui.App.has_search_filter()` / `clear_search()` | 新方法（只在模型/家族层算「有搜索」；
量化/文件层里 keyword 不参与过滤，不拦） |
| `fam_kw` | 家族层搜索关键字单独存（family 层不走 filter.keyword），
面包屑显示 `搜「xx」` |
| `q` 键 | 同口径：搜索挂着时先清搜索，不退出 |
| Esc 取消搜索 | 顺手也清 `fam_kw` |

### 二、下载源可配置（config.toml）

之前下载链接 base 写死 `https://hf-mirror.com`；现在：

```toml
# config.toml
download_base = ""   # 留空 = 跟随 catalog 的 endpoint（再不行 hf-mirror）
```

* 优先级：`cfg.download_base` → `catalog.endpoint` → `https://hf-mirror.com`
* 环境变量 `GGUFMM_DOWNLOAD_BASE` 也能改
* `ggufmm config` 打印 download_base；TUI 下载设置页的「默认源」跟着它走
* 新增 `download.resolve_download_base()`；CLI/TUI 构造 Downloader 时传入

### 三、catalog 分片（>1.9GB split 索引）快路径与修正

* `peek_split()`：不再 `top_level_ranges` 全盘扫（1.7GB 上 ~9s），改成
  mm.find 定位顶层 `split` / `part_count` / `parts`，并加 8MB 大小门（分片索引
  只有几十~几百KB，完整 catalog 直接返回 None）。1.7GB 上 0.006s。
* `merge_split_parts`：分片的 families 定位改快路径 `_part_families_range()`
  （families 是 payload 最后一个键 → 从它量到文件尾巴，不再扫 1.9GB）；
  倒着看字节不复制整个分片。
* `_fetch_split_parts()`：
  * 本地临时名改为 `catalog.json.part-0001.json`（跟 `split_part_paths()` 约定对齐，
    否则取消/失败后 purge 找不到导处残留）
  * 下载后校验 `parts[].sha256`（之前完全不验）；sha 不符删文件并报错
  * 缓存里已有完整分片也要过 sha 验证

### 测试

新增 `tests/test_v053_search_base.py`（28 项）：搜索返回清筛选的完整序列、
家族层 fam_kw、分类筛选不拦、download_base 优先级/config.toml/TUI 直链、
peek_split 快路径。全部 22 套通过。

## [0.5.2] — 2027-01-02

**修 lmarun 启动模型就秒退：加载了 $PREFIX/lib 里的旧 llama 库。**

### 现象

lmarun 能开、模型列表正常、选中模型按 g 启动 → 只打了命令行就回 shell：

```
· /data/data/.../llama-cpp/build/bin/llama-cli -m .../qwen2.5-0.5b-instruct-fp16.gguf -c 4096 -t 4 -n 256 --temp 0.7

~ $
```

没有任何报错。

### 根因

`~/llama-cpp/build/bin/llama-cli` 的 DT_RUNPATH（readelf -d 可看）：

```
RUNPATH: [/data/data/com.termux/files/usr/bin/../../usr/lib : .../home/llama-cpp/build/bin:]
```

**`$PREFIX/lib` 在前**。而 Termux 的 llama-cpp 包（12-16 装）在那儿放了
`libllama-cli-impl.so`、`libllama-server-impl.so`、`libllama.so` 等旧库 —— 运行时
优先加载了这批旧库，跟 12-27 自编的二进制 ABI 对不上 → **段错误**。
（`./llama` 更直白：`cannot locate symbol _Z25server_service_create_dirv`，
该符号只在 build/bin 的新 `libllama-server-impl.so` 里有。）

实测：

* `LD_LIBRARY_PATH=$PWD ./llama-cli --version` ✅ `1.2.0-dev (build 13713, commit db5c03862)`
* 不带 LD_LIBRARY_PATH → `Segmentation fault`
* `~/llama-cpp/core`、`build/bin/core` 两个 core 文件（1-1 22:00、1-2 08:49）

### 修法

`tools/lmarun` 的 `_inject_first_prompt` 子进程分支里，execv 前把
`argv[0]` 所在目录插到 `LD_LIBRARY_PATH` 最前面（**LD_LIBRARY_PATH 优先级高于
DT_RUNPATH**）。顺带处理了「已有值」「重复插入」两种情况。

### 测试

新增 `tests/test_lmarun_ldpath.py`（8 项）：静态检查 + 假 llama 打印
`LD_LIBRARY_PATH` 验证顺序/保留/不重复 + 真 llama-cli --version 能跑。

## [0.5.1] — 2027-01-02

**大目录 TUI：进 4.4 万模型的家族从 5~6 秒降到 0.02s；搜索不再是盲打。**

### 现象

用户：进 Qwen 这种大分区要等很久，搜索也很卡，按下去没反应，必须盲打。
（实测本机 4.4 万模型 / 24 万文件：进 Qwen 模型层 4.5s，搜 `qwen3.8` 6.1s、
搜无命中（`zzzz`）5.4s。）

### 三个根因

| # | 在哪 | 问题 |
|---|---|---|
| 1 | `tui.App.rebuild` 模型层 | `select_models()` 把 4.4 万 `ModelSummary` 全 materialize，每行还 `json.loads(series)` + `json.loads(deps)`（85k 次 json，4.7s）。 |
| 2 | `tui._handle_key` 搜索/筛选 | 同步执行 `apply_search()`→`rebuild()`，这时 curses 还没重画——屏幕 5~6 秒什么都不变，只能盲打。 |
| 3 | `catindex.select_models` keyword | 条件里套了 `LOWER(f.path) LIKE ...`，SQLite 用不上索引；无命中时要扫 384 万条 files（6.5s）。 |

### 做法

**1）模型层分页（`MODEL_PAGE = 200`）**

* `catindex.select_models(..., limit=None, offset=0)` —— SQL 末尾 `LIMIT ? OFFSET ?`。
* `IndexedCatalog.select_models` 透传；新增 `count_models_matching(flt, family_name)`（判分页用）。
* `tui.rebuild()` 模型层：`select_models(..., limit=201, offset=page*200)` →
  多取 1 行判有没有下一页；无 keyword 时顺手 `count_models_matching` 取总数
  （0.01s；有 keyword 时不数，扫全表太贵）。
* 按键：`[` 上一页 / `]` 下一页；`PgDn` 翻到行尾自动下一页。
  面包屑加「第 N 页」，状态行右侧显示「第 N 页 / 共 M 个模型」。
* 进 / 出家族时 `page` 归 0；搜索/筛选也归 0。从量化层 back 回模型层保留页码。

**2）搜索/筛选先画帧再干活**

* 新增 `App.busy_text` + `_draw_busy()`「ggufmm · 处理中」页。
* 新增 `App.pending_work`：`_handle_key` 只记录闭包就返回；主循环先 `draw()`
  这一帧（所以用户立刻看到「正在搜索…」），再跑闭包。
* 搜索 Enter / Esc、筛选确认 / F 清除，全部改走 `pending_work`。
* **搜索框终于画出来了**：之前 `app.searching=True` 时没有任何渲染，用户看不到
  自己打的字。现在最后一行变成 `/ 关键字_`（光标闪烁）。

**3）去掉 keyword 条件里的 LOWER(...)**

* SQLite 的 `LIKE` 对 ASCII 本就大小写不敏感（`'ABC' LIKE 'abc'` → 1），
  而 `repo_id` / `file_name` / `path` 都是 ASCII。去掉三层 `LOWER()` 后：
  `qwen3.8` 0.11s，无命中 6.1s → 2.7s（EXISTS 那部分）。

### 实测（本机 23.9 万模型）

| 操作 | 修前 | 修后 |
|---|---|---|
| 进 Qwen（4.46 万模型） | 4.5s | **0.02~0.09s** |
| 翻页 | — | 0.02s |
| 搜索 `qwen3.8` | 6.1s | **0.11s**（只取 200 行）|
| 搜索无命中 | 5.4s | 3.3s（还是要扫，但先弹「正在搜索…」）|
| 按 Enter 到有反馈 | 5~6s 无反应 | **立刻**（busy 页）|

### 测试

新增 `tests/test_tui_big.py`（31 项）：分页 API、去 LOWER 后大小写仍不敏感、
TUI 只取一页 / 翻页 / `[` `]` 按键 / pending_work / busy 渲染 / 搜索框渲染。
全部 21 套通过。

## [0.5.0] — 2027-01-01

**依赖补全：缺 vae / text_encoder / mmproj 的模型，现在能直接看到候选并下载。**

### 背景

catalog 2026-12 的 `deps` 已经标了「image-gen 缺 vae+text_encoder」「vision-chat 缺
mmproj」这类信息（12-28 快照：image-gen 1237 个里 979 个缺、tts 1118 个里 991 个缺、
vision-chat 10095 个里 3808 个缺）。但之前只会打一个 `⚠`，不告诉你去哪补。

`dependency_index.roles.<slot>.repo_ids` 本来就有「哪些仓库提供该槽位」的名单，
但 ggufmm 建 SQLite 索引时为了省空间把它瘦掉了（jsonstream._skim）。

### 做法

| 位置 | 改动 |
|---|---|
| `ggufmm/depends.py`（新） | 按需从 catalog.json 拾取带 repo_ids 的 dependency_index（mmap 找 key + 字节级 skip，只 json.loads ~1.3MB），缓存到 `cache_dir/dependency_index.json`；`rank_providers()` 按「仓库名 token 重合数 + 槽位同义词 + 同 owner」排序候选；`pick_files()` GGUF 优先、小的在前 |
| `ggufmm/cli.py` | 新子命令 `deps <repo>`（看缺什么 + 候选）；`list --repo` 缺依赖时列出候选；`get --with-deps` 自动补每个缺槽位的首选文件；`get` 缺依赖时会提醒 |
| `ggufmm/tui.py` | 量化/文件层按 `p` 打开「依赖补全」页（↑↓ 选候选，Enter 下载，Esc 返回）；帮助里加了 `p` |
| `ggufmm/jsonstream.py` | 公开 `skip_value()`（`_skip_raw` 的别名） |

### 候选怎么排

1. 仓库名 token 重合（`Qwen-Image-2.1-Turbo` 只会配到同系列仓库）
2. 槽位同义词加分（text_encoder ↔ encoder / t5 / clip …）
3. 同 owner +0.5
4. 同分按下载量降序

只是**候选**，不保证是配套那一份——界面上也这么写。

### 测试

新增 `tests/test_depends.py`（22 项）：name_tokens / candidates / pick_files /
has_repo_ids / cmd_deps / --with-deps / TUI 依赖页开合。全部 20 套通过。

## [0.4.2] — 2026-12-28

**修好 0.4.1 的「静默建索引」（进度一行都不打），并干掉两个把 CLI 卡成几十秒的 N+1。**

### 一、0.4.1 的 TTY 进度是死代码（真 bug）

`catindex.build_index` 只在 `progress is None` 且 stderr 是终端时打
`正在建立本地索引… 42%`。但真实调用链永远是：

```
CatalogStore.load()  →  def progress(ev) 闭包      （永远不是 None）
  → load_catalog_file()  →  def on_index(ev) 闭包  （又包一层）
    → build_index(progress=闭包)  → _tty = False   → 一行都不打
```

所以升级后首次启动（`INDEX_SCHEMA` 1→2 重建，实测 191.9s，另一台设备 558s）
依然静默黑屏。修法：`on_progress is None` 时**不要造闭包**，把 `None`
一路透传到 `build_index`：

| 位置 | 改动 |
|---|---|
| `CatalogStore.load()` | `on_progress is None` → `progress = None` |
| `load_catalog_file()` | `progress is None` → 直传 `load_indexed_catalog(..., progress=None)` |
| `_fetch_remote_stream()` | `on_index = None`，只有有 `progress` 时才造闭包 |

真 TTY 测试（伪造 `isatty` + 真 `build_index`）已验证打印，非 TTY 仍不打印。

### 二、`ggufmm list` 家族层 18.7s → 4.4s

`cli.py` 家族表用 `len(f.models)`。对 SQLite 索引版，这会**把 21.5 万个模型
全捞出来**，每个都 `json.loads(deps)`（217k 次，累计 17.7s）。
`IndexedFamily` 本来就有预聚合的 `model_count`。

### 三、`list --models` 40s → 10.7s（N+1 SQL）

模型层每个模型调 `len(m.files)` / `len(m.quant_labels())`，
`IndexedModel` 上这两个是有 × 一次 SQL 的惰性加载——4 万模型 4 万次查询。
改用预聚合字段 `file_count` / `quant_count`。

| 命令 | 修前 | 修后 |
|---|---|---|
| `ggufmm list` | 18.7s | **4.4s** |
| `ggufmm list --family Qwen` | 40.4s | **10.7s** |
| `ggufmm list --grep qwen3` | 43.0s | **18.2s** |

（剩下的耗时主要在 `select_models` 回表 4 万行 + 逐行 `json.loads(deps)`，
不是这一轮的目标。）

### 四、lmarun 不再写死目录名

`LLAMA_BIN_DIR` 写死 `~/llama-cpp/build/bin`、`MODEL_DIR` 写死 `~/models`。
另一台设备是 `~/llama.cpp/build/bin` + `~/model` → `lmarun` 永远报
「找不到 llama.cpp 二进制目录」。改为按候选探测：

* `LLAMA_BIN_DIR`：`~/llama-cpp/build/bin` → `~/llama.cpp/build/bin`（有 llama-cli/server 才算）
* `LMARUN_DIR`：`~/models` → `~/model`（目录里有 *.gguf 才算）
* 环境变量仍然最高优先级

### 测试

新增 `tests/test_v042_fixes.py`（15 项）：progress=None 透传、TTY 打印、非 TTY 不打印、
CLI 不碰 `fam.models`、`IndexedModel.file_count/quant_count`、lmarun `_pick_dir` 候选。
全部 19 套件通过。

## [0.4.1] — 2026-12-26

**建索引不再静默黑屏。**

`INDEX_SCHEMA` 1 → 2 之后（0.4.0），升级后首次启动要重建 215,930 个模型的
索引，实测 **191.9 秒**。之前这段时间**什么也不显示**，看起来就像卡死。

`catindex.build_index` 在没传 `progress` 回调且 stderr 是终端时，每秒往
stderr 打一行 `正在建立本地索引… 42%  (90000/215930 个模型)`，结束后把
那一行擦掉。TUI、CLI、脚本都受益；非 TTY（管道/CI）不受影响。

重建是一次性的：索引建好之后启动只要 0.03 秒。

## [0.4.0] — 2026-12-25

**对齐 gguf-catalog 20261220 快照：模型依赖（role/deps）、component 类型、分片读取。**

### 一、新字段：files[].role 与 models[].deps

catalog 2026-12-20 起每个文件多了 `role`（main/shard/denoiser/vae/
text_encoder/mmproj/codec/lora/controlnet/...），每个模型多了 `deps`
（required / provided / missing / complete / standalone / component_only /
optional / optional_missing / base_model）。

| 位置 | 改动 |
|---|---|
| `models.CatalogFile` | 新增 `role` 字段（默认空串 = 旧 catalog） |
| `models.CatalogModel` | 新增 `deps` 字段 + `deps_known/standalone/component_only/missing_slots()/required_slots()/base_model()/files_of_role()` |
| `models.Catalog` | 新增 `dependency_index` 顶层字段 |
| `catindex` | SQLite 加 `models.deps` 与 `files.role` 两列，`INDEX_SCHEMA` 1 → 2（旧索引自动重建） |
| `IndexedModel` | 同 API：`deps` / `standalone` / `component_only` / `missing_slots()` / `base_model()` / `files_of_role()` |
| `IndexedCatalog` | 透出 `dependency_index` |

旧 catalog（没有这些字段）完全兼容：`deps_known=False`、`standalone` 保守返回 True、
`missing_slots()` 为空，一切表现与以前一样。

### 二、新能力类型 component

纯组件仓库（只有 LoRA / mmproj / 编码器，没有成品权重）的 `kind` 会被 catalog
标成 `component`。`taxonomy.py` 补上：中文名「组件」、说明、标记 `K`，
排在 `other` 之前；`--capability component` 现在可以筛。

### 三、依赖可视化

* CLI `list --repo <repo>`：新增一行「依赖 必需 vae+text_encoder · ⚠缺 text_encoder」
* CLI `list --models`：不能独立运行的模型在标记列加 ⚠
* TUI 模型列表：同样加 ⚠（`dep_warning()`），README 已更新标记说明

### 四、分片读取（catalog 撞 2 GB 之前先打好）

catalog 超 1.9 GB 时上游会把 `catalog.json` 切成索引（`split: true` + `parts[]`）。
现在 `_fetch_remote_stream` 下载完先 `peek_split()`：

* 不是分片 → 原路走
* 是分片 → `_fetch_split_parts()` 逐个拉分片（带进度）→ `merge_split_parts()`
  按字节拼接回完整 catalog（不整体 json.loads）→ 再走原来的建索引流程

另外 `jsonstream` 新增 `top_level_ranges()`（纯字节级顶层字段定位，
分片探测用）；`dependency_index` 加入「瘦身」名单：`repo_ids` 大数组在
流式扫描时整段跳过（同 taxonomy_index 的处理），不会撑大索引。

`purge_catalog_partial()` 一并清理 `catalog.json.part-*` 分片临时文件。

### 测试

新增 `tests/test_deps_split.py`（65 项）：jsonstream 瘦身、role/deps 读入、
索引 schema 2 往返、component 类型、CLI/TUI 文案、分片探测/合并/purge。
全部 18 个套件通过。

## [0.3.9] — 2026-12-19

**进度页两条进度条职责分开（下载+解析一段到底）；量化描述补齐。**

### 一、总进度条 = 下载 → 解析的整段进度

之前的下载阶段把 `tot_done/tot_total` 直接抄成 `cur_done/cur_total`，
两条进度条长得一模一样。现在：

| 条 | 下载阶段 | 解析阶段 |
|---|---|---|
| 上面（单项） | 当前 catalog.json 的字节 | **当前正在解析的那个模型**的字节偏移 / 大小 |
| 下面（总进度） | 整段的 `已下 / 2S` | 整段的 `(S + 偏移) / 2S` |

S 是 catalog.json 总字节数：下载处理 S 字节、解析也处理同一份 S 字节，
所以整段工作量按 2S 计，进度在阶段交接处连续、不回头。
总进度条右侧额外标出「下载 42% · 解析 0%」这样的阶段占比。

两条进度条单位统一为字节；`ProgressJob` 新增 `tot_note` 与 `span` 两个字段。

### 二、量化描述从 32 条扩到 57 条

对照 llama.cpp `include/llama.h` 的 `LLAMA_FTYPE_*` 枚举与
`tools/quantize/quantize.cpp` 的选项表，以及 catalog 归一化脚本
`quant.py` 的 token 表，补上原来缺的：

* 极低 bit：`Q1_0`（1.125 bpw）、`Q2_0`（2.25 bpw）、`TQ1_0`/`TQ2_0`（1.69 / 2.06 bpw 三值）
* 浮点 / 微缩放：`MXFP4`、`MXFP4_MOE`、`NVFP4`、`F8_E4M3`、`FP8`
* 裸 K 别名：`Q3_K`、`Q4_K`、`Q5_K`、`Q6_K_L`、`Q5_K_L`、`Q8_K`、`Q8_1`
* 已废弃分块：`Q4_0_4_4`、`Q4_0_4_8`、`Q4_0_8_8`（旧文件名仍会命中）
* 浮点 / 其他：`FP16`、`FP32`、`INT8`、`INT4`、`AWQ`、`GPTQ`

同时 `models._QUANT_ORDER` 排序表按 bit 从低到高补齐，
量化层不再把 `MXFP4`、`Q4_K` 这类标签排到 UNKNOWN 旁边。
全部描述仍 ≤ 16 显示宽度。

## [0.3.8] — 2026-12-19

**下载改为 32 连接并行；索引残留自动清。**

### 一、下载连接数固定 32（不可配置）

之前每个文件只用一条连接顺序读，几十 GB 的模型很慢。现在：

* 按 Range 把文件切成小块丢进队列，**谁下完谁抢下一块**
  （不按连接数均分：均分会让一条慢连接拖住全队）
* 写盘用 `pwrite` 按偏移写，文件中间有空洞也正常
* 进度记在 `<文件>.state`（每 0.25s 落盘），取消/断网后下次接着下
* 小文件（< 4 MiB）或服务器不支持 Range 时，自动退回单连接

`net.CONNECTIONS = 32` 是写死的常量。旧版 `max_concurrent` 配置实际
**从未被下载器使用**（只有 `config` 命令打印它），已从配置、CLI、文档删除。

实测（16 MiB 本地服务器，每块 64 KiB 延迟 20ms）：峰值并发 5 条连接（块数决定），
内容与单连接结果一致。

### 二、「一进索引页就下了几十 MB」的原因

不是重新下，是**上一次没下完的残留被当成了进度**。
设备上实测存在 `~/.cache/ggufmm/catalog.json.part` = **38.3 MiB**，
下次拉取时从这个长度开始 Range 续传，进度条一上来就是 38MB/316MB。

修正：

| 位置 | 改动 |
|---|---|
| `purge_catalog_partial()` | 新增：删 `.part` / `.part.state` / `.part.tmp` |
| 索引取消（Esc） | 自动清理残留，并在结果里标注释放字节 |
| 索引失败 | 同样清理，不留半截文件 |
| `_quarantine()` | 超过 64 MiB 的坏档直接删，不再改名堆着 |

设备上已积压一份 **200 MB** 的 `catalog.json.part.bad-*`，新版不会再产生这种废文件。

### 测试

| 套件 | 结果 |
|---|---|
| 新增 `tests/test_parallel.py` | 33 项 |
| `test_cancel` 改写续传断言（分段语义） | 39 项 |
| 全量 17 套件 | **655 项全过** |

## [0.3.7] — 2026-12-19

**更新索引也先选来源。**

上一版只把「下载模型」改成先进设置页；更新索引（`r` / 设置页「手动更新索引」）
仍然是一按就联网。现在它也要先进一个「索引来源」页：

| 选项 | 说明 |
|---|---|
| 默认源 | `cfg.catalog_url`（GitHub Releases latest 的 catalog.json） |
| 自定义链接 | 手填 `http://` / `https://`，指向 catalog.json 或等价 json |

### 改动

| 位置 | 改动 |
|---|---|
| `catalog_store.load(url=)` | 本次拉取可覆盖 `cfg.catalog_url`；不传则行为不变 |
| `App.open_index_setup()` | `r` / 设置页 refresh 项 → 进入索引来源设置页 |
| `start_catalog_refresh(url=)` | 支持自定义链接；进度页标题标出「自定义来源」 |
| `_draw_index_setup()` | 新增设置页绘制 |

离线模式（`--offline`）下按 `r` 直接提示「未发起索引更新」，不进设置页。

### 顺带修掉的输入缺陷

设置页处于「输入链接」态时，`j` / `k` / `q` 曾被当作切换选项与退出键抢先处理，
导致 `catalog.json` 输成 `catalog.son`、链接里的 `k` 丢失。下载设置页同一问题一并修正：
输入态下只用方向键切回默认源，`j/k/q` 当普通字符。

### 测试

新增 `tests/test_index_setup.py` 43 项；13 个套件 **571 项全过**。

## [0.3.6] — 2026-12-19

**下载先选源；Esc 立即停并清干净。**

### 一、下载不再「按 Enter 就下」

文件层按 `Enter`（或 `d`）先进入**下载设置页**：

| 选项 | 说明 |
|---|---|
| 默认源 | 按清单拼 `resolve` 直链（原逻辑） |
| 自定义直链 | 手填 http/https 直链，用于换镜像、换量化、别人分享的直链 |

自定义直链不比对清单体积与 sha256（链接内容本来就可能和清单不一致），
但仍校验 GGUF 文件头，落盘名依旧按清单取，保证本地库能认出来。
自定义直链只对单文件开放；批量多选时会被拦下并说明原因。

### 二、Esc 立即停止（不再等慢速网络）

旧实现的真实问题：`download_file` 里 `resp.read(1MiB)` 会阻塞到凑满
1MiB 或连接结束。龟速链路上读完 1MiB 要几分钟，`cancel` 标志只有到
块边界才被检查——用户按 Esc 恰恰就是因为慢，结果还得干等。

两处修改：

1. `net.HttpClient` 记录在途下载的底层 socket，新增 `abort_all()`；
   按 Esc 时直接 `shutdown + close`，连接立刻断。
2. 读取改用 `resp.read1(chunk)`：只做一次底层读就返回，不为凑满
   1MiB 阻塞。

实测（4MiB / 20KiB/s 的龟速链路）：掐断后 **0.00–0.01s** 退出。

### 三、取消后自动删除残留

按 Esc 的人就是要立刻止损，再弹一个「删不删」只是多一道阻断。
现在取消即自动删除**本次任务**的全部残留（`.part` 与可能已落盘的成品），
已成功的任务不动，也不再进入 `y/n` 确认页。

### 四、顺带修掉的一个真实缺陷

`abort_all()` 掐断连接后，`read()` 返回空字节，与「正常读完」
无法区分。自定义直链不校验体积，于是 24576 字节的残文件会被当成
完整下载 `moved` 落盘。已在 EOF 分支补一次取消标志检查，现在残文件
一律判为 `cancelled`、不会落盘。

### 测试

| 套件 | 结果 |
|---|---|
| 新增 `tests/test_download_setup.py` | 44 项 |
| 新增 `tests/test_cancel_fast.py` | 14 项 |
| 全量 | 15 套件 **507 项全过** |

## [0.3.5] — 2026-12-19

**独立进度页**：索引更新与下载不再挤在主列表底部那条小进度条里，
改成切进一个全屏页，两条进度条——①当前项 ②总进度。

### 为什么改

旧实现里 `refresh_catalog()` 是主循环 `draw()` 之后同步阻塞调用的：
网络重试最长能卡约 3 分钟，期间界面完全不刷新，看着像死机；
下载虽然走后台线程，但进度只画在主列表底部一行，看不出「整体还剩多少」。

### 做法

| 位置 | 改动 |
|---|---|
| `catindex.build_index(progress=)` | 新增进度回调（`prepare/index/finalize/done`），带 `done/total/offset/size/label`；回调抛 `IndexBuildCancelled` 即中止，临时库丢弃、旧索引不受影响 |
| `catalog_store` | `load(on_progress=)` 全链路透传；远程下载阶段发 `phase=download`，建索引阶段发 `phase=index` |
| `tui.ProgressJob` | 独立进度页的数据体：两条进度条各自的 done/total/名字 + 阶段 + 结果 |
| `tui.App.start_catalog_refresh()` | 把强制刷新扔进后台线程，主循环继续转（`timeout(120)`），界面不再卡死 |
| `tui._draw_progress()` | 全屏进度页：标题、阶段说明、当前项、进度条、总进度、进度条、结果、底栏 |
| `tui._sync_download_progress()` | 下载也走同一条进度页，总进度按所有任务字节聚合 |

### 两条进度条的语义

| 场景 | 第 1 条（当前项） | 第 2 条（总进度） |
|---|---|---|
| 拉取 catalog | 已下/总字节 + 速度 | 同左（只有一项） |
| 建索引 | 当前模型在 json 里的字节偏移/总字节 | 已解析模型数/`stats.models`（`个模型`） |
| 下载模型 | 当前文件字节 + 速度 | 所有任务累计字节/累计总量 |

### 交互

* `r` / 设置页「手动更新索引」→ 切进进度页，后台跑
* 进度页：`Esc` 中断（索引：丢弃临时库；下载：保留 `.part`），完成后任意键返回
* 下载中断后仍会弹「是否删除残留」确认

### 实测

| 项 | 结果 |
|---|---|
| 合成 30,000 模型 / 22MB 样本建索引 | 18.4s，30,000 个 index 事件（1,631 事件/秒，TUI 侧节流到 8 帧/秒） |
| 合成 16,000 模型 / 5.7MB 走 store.load | 10.2s，`phase` 全部正确标记为 `index` |
| 全量测试 | 12 个套件 488 项全过（新增 `tests/test_progress.py` 66 项） |

## [0.3.4] — 2026-12-19

**支持超大 catalog.json**：最新一份已经 317MB（53,865 模型 / 846,986 文件 /
32 家族），以后还会更大。

之前整包 `json.loads`：317MB 的内存峰值超过 1GB，手机必 OOM；
`MAX_CATALOG_BYTES = 128MiB` 更是直接拒收；`net.get_bytes` 用 `resp.read()`
整包读进内存；`NameIndex.from_catalog` 遍历 84 万文件建 Python 字典。

### 做法

新增两层：

| 新模块 | 职责 |
|---|---|
| `ggufmm/jsonstream.py` | mmap + 流式扫描 catalog.json，内存只占「一个模型」 |
| `ggufmm/catindex.py` | SQLite 磁盘索引 + 与 `Catalog` 同 API 的 `IndexedCatalog` |

当 catalog 文件 >= `LARGE_CATALOG_BYTES`（32MiB）时自动走索引路径：

1. `catindex.build_index()` 流式扫一遍 json，把 families / models / files
   写进 `catalog.json.idx`（只建一次；以后按 size+mtime 判新鲜度，json 变了就自动重建）
2. `IndexedCatalog` 的家族、模型、文件全部是惰性视图：`select_models(flt)` 用 SQL 筛，
   `IndexedFamily` 带预聚合的 model/file/gguf 计数与能力标签，不再 `len(fam.models)`
   触发上万模型的全量加载
3. 查询层（`query.list_models / list_families / query_files / capability_counts`）
   自动识别索引版，条件直接下推到 SQL
4. `layout.index_for()` 对索引版直接返回 `CatalogIndex` 的 collides() 包装，不再建字典

### 实测（8 核 / 7.6GB 设备，317MB 真实样本）

| 阶段 | 结果 |
|---|---|
| 首次建索引（流式扫描 + 写 SQLite） | 85.9s，RSS 峰值 92MB，索引 220MB |
| 家族层 TUI 重建 | 0.00s |
| Qwen 家族 12,993 模型层 | 1.99s |
| 量化层 / 文件层 | 0.06s / 0.01s |
| 过滤（capability / arch / quant / keyword） | 0.7-5.8s |

对比：原来 317MB 整包 `json.loads` 峰值 >1GB（必 OOM）。

### 流式扫描的坑

* `raw_decode` 从 idx 0 起就必须是值（不跳空白）——调用前必须 `skip_ws`，
  否则会进入「加倍缓冲 -> 直到 OOM」的死循环（实测把整个进程打挂了）
* `errors="ignore"` 会丢字节、字符偏移换算回字节会错位，必须 strict 解码
* `taxonomy_index` 里的 `repo_ids` 白占 8MB 且客户端用不到，扫时直接丢掉

### 其他

* 远程拉取改流式下载（`download_file` 分块 + Range 续传），不再 `resp.read()` 整包进内存
* `MAX_CATALOG_BYTES` 128MiB -> 2GiB（流式下载后的兜底上限）
* `cli doctor` 对大文件改轻量 probe（读首尾字节），不再 `json.loads`
* `cmd_verify` 对索引版按文件名走 SQL 定位，不遍历全量模型
* 新增 `tests/test_bigcatalog.py`（89 项）：扫描一致性、索引/统计/过滤/家族/重名/
  分类统计一致性、失效重建、schema 拒绝、阈值分流、probe

## [0.3.3] — 2026-12-13

**修复 lmarun 的终端转发**：输入重复回显、方向键显示成 `^[[D`、Ctrl+C 没反应。

这三个现象是同一个根因：父进程起了 pty 之后，**没有把真实终端从 shell 的
canonical + echo 模式切出来**。行规程于是干了三件不该干的事：

| 现象 | 机制 |
|---|---|
| 输入出现两遍 | 行规程 echo 一次 + llama 在子 pty 上 echo 一次 |
| 要按回车才生效 | ICANON 缓冲整行，不是逐字符交付 |
| 方向键变 `^[[D` | ESC 序列被当普通字符回显 |

正常（不经包装）跑 llama-cli 之所以没问题，是因为 llama 直接操作真实终端，
自己把它切成 raw 并接管回显与行编辑。加了 pty 之后，真实终端没人管了。

### 修复

`_inject_first_prompt` 在转发前对真实终端 `tty.setraw()`，退出时用
`finally` 还原。之后只做字节级搬运：回显、行编辑、方向键全交给 llama，
效果与直连一致。

顺带补上 `TIOCSWINSZ` 同步 —— `pty.fork()` 的子 pty 默认 0×0，llama 的
提示框和进度条在 0 宽下会算错布局。直连时不存在这个问题（它读的就是
真实终端）。

### Ctrl+C：两层坑

**第一层**：raw 模式关掉了 `ISIG`，`\x03` 不再是中断信号，只是个普通字节。
子进程那边同样 setraw，也不解释它。所以必须由父进程手动
`os.killpg(pgid, SIGINT)`。

**第二层**（真正的 bug）：宽限期检查放错了位置。原来写在
`if not r: ... continue` **之后**，意味着只有 select 有事件时才检查。
用户按完 Ctrl+C 如果不继续敲键盘，select 一直超时走 `continue`，
检查点永远到不了 —— 表现就是「按了没反应，得再敲个键才退出」。

现在检查提到循环顶部，每轮都跑，包括超时分支：

```
单按 Ctrl+C        → SIGINT，进入宽限期（给 llama 自己收尾的机会）
0.8s 未退出        → SIGTERM
2.5s 未退出        → 放弃等待，finally 的 _kill_tree 强杀整棵树
宽限期内再按一次    → 立刻认输退出，直接强杀
```

### 新增测试：test_lmarun_tty（7 项）

`pty` 嵌套精确复现判据，假 llama 像真 llama 一样自己 `setraw`，
这样才能区分「父终端回显」和「子 pty 回显」：

```
--- A. 输入不重复回显 ---
 ✓ 不带换行的输入立刻到达子进程（终端已非 canonical）
 ✓ 屏幕上 abc 只出现 1 次（父终端 ECHO 已关）
--- B. 方向键原样转发 ---
 ✓ 方向键 ESC[D 原样到达子进程
 ✓ 屏幕上不出现 ^[[D 字面量
 ✓ 方向键 ESC[A 原样到达
--- C. Ctrl+C 单次即终止 ---
 ✓ Ctrl+C 后父进程退出
 ✓ 无残留子进程
```

### 真机实测

```
用户输入 abc  ->  只显示一次，且未按回车就已显示
                  （光标可左右移动，插入位置正确）

用户输入 Can you speak chinese?  ->
Yes, I can speak Chinese. How can I help you today?

[ Prompt: 13.7 t/s | Generation: 8.2 t/s ]
```

按 Ctrl+C 后 **不敲任何键**，4 秒内 `pgrep llama-cli` → NONE，
终端恢复为正常模式（`echo restored_ok` 正常输出）。

全套 **338 项**通过。

## [0.3.2] — 2026-12-13

**把「只适配我这一台设备」的限制全部拆掉**，同时补上一个更严重的进程泄漏根因。

### 设计纠错

上一版我把自己的设备约束（8 核手机、会卡死）直接写进了项目上限，
这是错的 —— 这是给别人用的开源工具，别人的设备不是我的机器。

| 项 | 0.3.1（错） | 0.3.2（对） |
|---|---|---|
| 线程上限 | 写死 4，8 核设备也只能选 4 | **= 本机核数**，8 核到 8，128 核到 128 |
| 线程候选 | `[1,2,3,4]` | `THREAD_STEPS ∩ (1..本机核数)`，并补上本机核数本身 |
| 上下文候选 | 只到 8192 | 到 32768，且可用 `--ctx` 填任意值 |
| 输出上限默认 | 256 | 256（保持不变，但候选扩到 8192 与 -1） |
| 参数值 | 只能从候选档里选 | **Enter 手输任意值** |

**默认值与上限是两件事**，这点我上一版混了：

- 默认值保守（`threads = min(核数, 4)`、`predict = 256`、`ctx = 2048`）
  是为了「第一次打开不会把机器拖死」
- 上限跟随设备（`max_threads() = 本机核数`）是为了「有能力的设备能跑满」
- 只保留一个 `THREADS_SANITY_MAX = 256` 挡住「配置被手改成 9999」这类笔误

手输越界不拒绝，而是**夹到边界并告知**：4 核设备输入 8 会变成
「核心数 = 4（本机只有 4 核，已夹紧）」。

### 更严重的根因：`os.execv` 让清理逻辑永远不执行

这是本次真正的大坑。0.3.1 虽然写好了 `_kill_tree` + 信号 handler，
但 `exec_launch` 用的是 `os.execv` —— **execv 会把当前进程整个替换掉**，
之后的代码一行都不会跑，包括所有清理逻辑。

实测证据：`-t 8` 启动后按 Ctrl+C，`pgrep` 仍然能查到 llama-cli 进程。

修复：`exec_launch` 不再 execv，**统一走 pty 守护**（首句只是可选注入，
首句为空时就是纯守护模式）。现在无论 Ctrl+C、SIGTERM 还是子进程自行退出，
三条路径都验证过不留孤儿。

### 新增回归测试

`test_lmarun_args` 从 15 项扩到 **48 项**，其中 G 段专门盯着这件事：

```
--- G. exec_launch 必须守护，不能 execv ---
 ✓ exec_launch 调用 _inject_first_prompt（有守护层）
 ✓ exec_launch 里没有真正的 execv 调用
 ✓ exec_launch 会调用 _inject_first_prompt
```

用 AST 找真正的 Call 节点判断，而不是按行 grep —— 否则 docstring 里
一句「不用 os.execv」就会让测试误报。

B/C/D/E 段用 `fake_cpu(n)` 模拟 2/4/6/8/12/16/32/128 核设备，逐一验证
`max_threads` 与候选档都跟着核数走。

### 实测

- 本机 8 核：候选 `[1,2,3,4,6,8]`，默认 4，能调到 8
- TUI 里按 `3` 跳到核心数、`l` 三次 → `threads: 8` 写入配置
- 启动命令确认为 `-c 4096 -t 8 -n 256 --temp 0.7`
- Ctrl+C 后 `pgrep llama-cli` → NONE

全套 **331 项**通过。

## [0.3.1] — 2026-12-13

**lmarun 重做**：恢复模型启动器的完整功能，并堵上「全核跑满把手机拖死」这个坑。

### 事故复盘

上一版 lmarun 有真实缺陷，导致孤儿 llama 进程吃满 CPU，前台应用和输入法被
LMK 杀掉。根因三层，缺一不可：

| 层 | 问题 |
|---|---|
| 默认值 | `threads=0` 被解释成「用全部核心」，`predict=-1` 是「不限输出」 |
| 首句 | 用 `-p` 传，会进入非交互续写模式且绕过 chat template |
| 清理 | 父进程被 SIGTERM 时 Python 直接终止，`finally` 根本不执行 |

### 默认值与硬上限

| 项 | 旧 | 新 |
|---|---|---|
| 上下文 | 4096（候选到 32768） | **2048**（候选 512~8192） |
| 单次输出 | -1 不限（候选到 4096） | **256**（候选 64~1024） |
| 核心数 | 0 = 全部核心（候选到 16） | **4**（候选只到 4） |

核心数还有硬闸门：`compose_args` 里无条件 `min(threads, THREADS_HARD_MAX)`。
即使配置文件被手改成 16，实际传给 llama 的也是 `-t 4`。

### 首句：不能用 `-p`

llama.cpp 的 help 写明「will not be interactive if first turn is predefined
with --prompt」——`-p` 会进入非交互续写，且不套 chat template，实测表现是
模型吐 `<|im_end|>` 之类的模板标记而不是正常回答。

改为用 `pty.fork` 起子进程，父进程转发 IO，检测到 `> ` 提示符后写入首句。
父进程同时把用户的键盘输入转发给子进程，否则注入模式下打不了字、
Ctrl+C 也没反应。

### 进程清理：三层保险

| 保险 | 作用 |
|---|---|
| `signal.signal(SIGTERM/SIGHUP)` → 抛 `SystemExit` | 让 `finally` 有机会执行 |
| 子进程里 `os.setpgid(0, 0)` | 自成进程组 |
| `_kill_tree()` 遍历 `/proc/*/stat` | 连孙进程一起清 |

第三层必须有的原因：假 llama 是 shell 脚本，它 fork 出 `sleep`；只 kill
leader，`sleep` 就变孤儿。llama 本身也会 fork worker。
`_kill_tree` 直接读 `/proc/<pid>/stat` 自己算父子关系，不依赖 `ps --ppid`，
Android 和 Linux 都能用。

### TUI 与 CLI

无参数 `lmarun` 进全屏界面：模型列表 → 参数面板 → 启动。
参数面板可改上下文 / 单次输出上限 / 核心数 / 温度 / 首句 / 额外参数 / 模式，
按 `←→` 调整，按 `g` 启动，按 `?` 看帮助。配置按模型名分别记住。

CLI 保留快路径：`-l` 列表、`-m` 关键词匹配、`--first` 首句、
`-c/-n/-t` 调参、`-S` 起服务。命令行优先于配置文件。

### 新增测试（18 项）

| 文件 | 项数 | 覆盖 |
|---|---|---|
| test_lmarun_args | 15 | 默认值合规 / 硬上限夹紧 / 首句不进 argv / server / extra 透传 |
| test_lmarun_leak | 3 | 子进程自退 / 父进程 SIGTERM / 子进程被 SIGKILL |

`test_lmarun_leak` 是事故回归测试，三种路径都验证没有孤儿进程。
全套 **300 项**通过。

### 顺带修掉的两个渲染 bug

1. `addnstr` 按**字节**截断中文，中文被从中间切断导致整行布局散掉。
   改成先用显示宽度裁好再 `addstr`。
2. 模型列表行宽错位：`_fit` 裁过后宽度不等于目标宽度，`_padl` 补不够，
   体积列挤到文件名上。改成先算 `name_w = usable - size_w - 1` 再拼。

## [0.3.0] — 2026-12-13

**跟进 catalog 三重分类**：上游 `gguf-catalog` 新增了模型能力 / 推理架构 / 开源透明度
三个维度，本版把这套分类接进 CLI 与 TUI。数据仍来自 `catalog.json`，没有新增任何爬取行为。

### 为什么是 0.3.0 而不是 0.2.4

不是修 bug，是数据契约扩展：`CatalogModel` 新增 5 个字段，`Filter` 新增 3 个维度，
TUI 多了一套筛选菜单。按语义化版本这属于 minor。

### 新增字段

| 位置 | 字段 | 说明 |
|---|---|---|
| `CatalogModel` | `capability` | 能力类型，**对应 catalog 的 `kind`** |
| `CatalogModel` | `arch` | 推理架构数组 → tuple |
| `CatalogModel` | `openness` | 开源透明度 |
| `CatalogModel` | `pipeline_tag` | HF 官方标签 |
| `CatalogModel` | `series` | 家族元信息（仅白名单命中时有） |
| `Catalog` | `endpoint` | 镜像基址，拼下载 URL 用 |
| `Catalog` | `taxonomy_index` | 作者算好的分类索引 |

### 命名冲突的处理

`file["kind"]` 是文件类型（`gguf`/`raw`/`other`），`model["kind"]` 是能力类型
（`chat`/`vision-chat`/…）。**同名但语义无关**。

本版把模型层字段命名为 `capability`，`Filter.kind` 保持指文件类型不变，
从而不破坏任何既有调用方。`taxonomy.py` 里所有函数名都带 `capability` 前缀。

### 新增 `taxonomy.py`

只做查表：键 → 中文名 + 一句话说明 + 排序权重。**不推断**某个模型属于哪一类——
那是 catalog 生成器的职责。查不到的键原样显示，绝不编造。

能力类型：对话 / 识图 / 生图 / 生视频 / 语音识别 / 语音合成 / 音频对话 /
向量检索 / 全模态 / 其他。

### 两层过滤分离

这是本版最容易写错的地方：

- **文件层**条件（`quant` / `kind` / `gguf_only`）→ 落到单个文件
- **模型层**条件（`capability` / `arch` / `openness`）→ 落到整个模型

如果让模型层条件参与「文件是否命中」的判定，选一个能力类型会把该模型的
所有文件筛空。`Filter.has_file_condition()` / `has_model_condition()` 把两者分开。

### CLI

```bash
ggufmm list --taxonomy                                   # 三个维度的分布概览
ggufmm list --capability vision-chat --gguf-only --models
ggufmm list --arch moe --gguf-only --models
ggufmm list --openness open-weights --gguf-only --models
```

单仓库视图新增一行分类摘要：

```
  能力 识图（看图问答、OCR）  ·  架构 MoE  ·  开源度 开放权重
```

### TUI

- 家族行尾追加能力标记（如 `Qwen VCA`，最多 3 个）
- 模型行前缀：`[能力] 架构 开源mark`，如 `[V] MoE ☆ unsloth/Qwen4-35B-A3B-GGUF`
- `f` 打开分类筛选菜单，连按在 **能力 → 架构 → 开源度** 之间循环
- `F` 一次清空所有分类条件
- 底部提示显示当前筛选：`筛选中[生图] F清除`

标记对照：`C`对话 `V`识图 `I`生图 `D`生视频 `A`语音识别 `T`语音合成
`U`音频对话 `E`向量检索 `X`全模态 `?`其他；`★`完全开源 `☆`开放权重。

### 兼容性

- **旧 catalog 照常能用**：没有 `taxonomy_index` 时统计回落到遍历；没有
  `kind`/`arch`/`openness` 时字段取兜底值 `other` / `()` / `unknown`。
- **schema 检查放宽**：从「必须等于 1」改成「不得高于 1」。上游只会加字段，
  升个版本号不该让所有老客户端集体罢工。

### 顺带修掉的两个真 bug

1. **TUI 崩溃（NameError）**：`open_picker` 里用了 `arch_label` / `arch_desc` /
   `openness_desc`，但只 import 了 `arch_text`。按 `f` 进到架构维度就崩。
   这类「只在某个分支触发」的缺失靠单一路径测试查不出来，所以
   `test_taxonomy.py` 的 E 段专门把**三个维度**的菜单全打开一遍。
2. **菜单关闭后按键透传**：菜单里按 Esc 关闭后，紧跟着的方向键残尾（`[B` 等）
   会继续被主界面消费，可能触发「返回上一层」甚至退出 TUI。修法是关菜单时
   设一个抑制窗口，但**只吞方向键序列的尾字节**，不能无差别吞键——否则
   用户按 Esc 后立刻按 `f`，`f` 会被白白吃掉。

### 测试

新增 `tests/test_taxonomy.py` 66 项。全套 **285 项**：

| 文件 | 项数 | 覆盖 |
|---|---|---|
| test_pure | 60 | 数据模型 / 查询 / 导航 / 路径安全 / 校验 / 三级兜底 |
| test_e2e_local | 28 | 本地 HTTP：断流续传 / 校验失败 / 磁盘预检 |
| test_tui | 40 | 状态机 + 4 尺寸真 curses |
| test_library | 27 | 已下载检测 + 描述长度 |
| test_cancel | 38 | 取消 / 清理 / 续传 |
| test_layout | 26 | 平铺 / 消歧 / 临时路径 |
| test_taxonomy | 66 | 三重分类 / 菜单三维度 / 旧 catalog 兼容 |

CI 新增一条红线：`taxonomy.py` 与 `query.py` 里不得出现按 `pipeline_tag`
或 `repo_id` 自行推断分类的代码。

## [0.2.3] — 2026-12-13

**落盘布局改为平铺**：下载完的文件直接躺在 `model_dir` 里，不再套 `owner__repo` 子目录。

### 变更

- 正式文件：`MODEL_DIR/<owner>__<repo>/<path>` → `MODEL_DIR/<file_name>`
- 新增 `layout.py` 统一管理落盘路径
- 临时文件仍在 `MODEL_DIR/.incomplete/`（点目录，`ls` 不可见）

### 重名处理

catalog 里 9937 个文件中有 747 个文件名重复。但不能简单地「重名就加前缀」：

| 类别 | 数量 | 处理 |
|------|------|------|
| 文件名唯一 | 7297 | 直接原名 |
| 同名 + 同大小（多镜像） | 278 | **也直接用原名** |
| 同名 + 大小不同（真冲突） | 469 | 加 `owner__` 前缀 |

判定键改成 `(file_name, size)` 而非单纯 `file_name`。结果：**89% 文件用干净原名**，
只有 10% 真冲突才加前缀。

### 修复

- **删除残留后留空文件夹**：`_prune_empty_dirs()` 原先只处理一层，
  `.incomplete/owner__repo/Q4_K_M/` 这种多层空目录删不干净。
  改为循环向上删到 `.incomplete` 为止。

### 新增

- `tools/lmarun` —— 启动模型的封装脚本（原 `~/bin/lmarun` 丢失后重做）。
  支持交互选择、关键词模糊匹配、`-S` 起 HTTP 服务、自动过滤多分片、
  非对话模型（vad/whisper/embed）标注。
- `tests/test_layout.py` 26 项。

### 注意

`--chat-template` 在新版 llama.cpp 里接收的是 **Jinja 模板字符串或文件**，
不是 `chatml` 这类名字；它默认从模型元数据读取，无需手动传。`-cnv` 标志也已被移除，
新版默认就是对话模式。lmarun 因此不传这两个参数。

---

## [0.2.2] — 2026-12-13

### 新增

- **下载中断**：TUI 下载中按 `Esc` 立即中断；CLI 用 `Ctrl+C`。
  之前 `Esc` 只是「返回上一层」，下载并不会停。
- **残留清理确认**：中断后自动弹出「是否删除残留」，`y` 删、`n/Esc` 保留。
  删除只删 `.incomplete` 内的 `.part`，不碰正式文件。
- **`ggufmm cleanup`**：随时手动清理未完成下载，`--yes` 跳过确认。
- **`STATUS_CANCELLED`**：取消与失败分开统计。

### 修复

- **汇总漏统计取消**：`_job_summary()` 只统计 moved/skipped/failed，
  取消的任务两边都不算，界面显示「成功 0，失败 0」——看不出发生了什么。
  并修复「取消后必须按一次键才弹清理询问」，改为 worker 结束时主动触发。
- **`DownloadReport.summary()` 同样漏统计**：补上 cancelled 与 pending 计数。

### 保持不变

- 中断、失败**默认保留** `.part`（可续传）。只有明确选 `y` 才删。
- 校验失败仍保留残留，不被取消逻辑误删。

### 测试

`tests/test_cancel.py` 38 项。全套 193 项。

> 测试里 payload 定为 16MB 而非 3MB：`download_file()` 的读块是 1MB，
> 3MB 只迭代 3 次，cancel 回调来不及在「文件已下完」之前触发，
> 测出来全是「下完了再取消」。

---

## [0.2.1] — 2026-12-13

### 新增

- **量化档位说明**：每个量化标签在 CLI 与 TUI 里附一句人话说明（`Q4_K_M` → 「中等，最推荐」）。
  最长 14 显示宽度，40 列窄屏可同排显示。见 `quant_desc.py`。
- **本地已下载检测**：扫描 `model_dir` 判断 catalog 文件是否已在本地，命中则跳过下载。
  三种命中方式（规范路径 / 同名平铺 / 子目录同名）+ 文件大小比对。见 `library.py`。
- CLI `list --repo` 新增「说明」「状态」两列；`get` 前先从待下载列表剔除已存在文件。
- `tests/test_library.py` 27 项。

### 变更

- 默认 `model_dir` 说明改为可用配置文件覆盖；本机已配为 `~/models`。
- TUI 量化层右列显示 `已下2/3`，文件层显示 `✓已下载`。
- 量化层 `Row.label` 改为「补空格标签 + 描述」，纯标签移至 `payload[0]`。

### 修复

- CLI 表格用 f-string `:<N` 按字符数对齐，中文占 2 列导致表格歪斜。改为按显示宽度 `pad()`。

---

## [0.2.0] — 2026-12-13

**架构变更：从「自己爬 HuggingFace」改为「消费静态 catalog.json」**

### 移除

| 文件 | 原职责 | 移除原因 |
|------|--------|----------|
| `sources.py` | 分页拉取 HF 仓库列表、`/tree` 接口取文件清单 | 全部改为读 catalog |
| `sync.py` | 全量/增量同步编排 | 不再需要 |
| `families.py` | 用正则从 repo 名猜家族 | 直接取 `family.name` |
| `quant.py` | 用正则从文件名猜量化 | 直接取 `quant_label` |

旧实现的问题：`/tree` 接口限流严重，翻页到几百个仓库后频繁 429，导致索引长期只覆盖一小部分模型；家族与量化靠猜测，命名不规范时分组错乱或整组为空。

### 新增

- `models.py` — catalog 只读数据模型，字段与 JSON 一一对应
- `catalog_store.py` — 三级兜底（缓存 → 远程 → 种子）+ TTL + 原子落盘
- `query.py` — 过滤层，CLI 与 TUI 共用
- `tui_draw.py` — 宽度计算 / 截断 / 进度条 / 面包屑
- `data/seed_catalog.json` — 内置种子，断网也能打开 TUI
- `scripts/install.sh` — 安装/卸载 `$PREFIX/bin/ggufmm` 启动器
- `scripts/make_seed.py` — 从完整 catalog 裁出种子
- `bin/ggufmm` — 源码树内直接运行的入口
- `list --repo <owner/name>` — 查看单仓库的量化分组（v0.1 缺失）

### 修复

- **curses 最后一列写入崩溃**：`addnstr` 在右下角单元格返回 `ERR`，抛 `_curses.error: addnwstr() returned ERR` 导致整帧渲染失败。新增 `_add()` 包装统一留 1 列并吞掉 `ERR`。4 种终端尺寸（40×14 / 60×20 / 80×24 / 100×30）实测不再崩。
- **搜索匹配不到仓库名**：`file_matches` 只看文件路径，搜 `1b` 时仓库名 `qwen-1b-GGUF` 命中不到任何文件。改为仓库名命中即整模型入选。
- **量化层被搜索清空**：`model_quants` 把 keyword 传给文件过滤，导致搜仓库名后量化层变空。改为量化层始终展示该模型全部量化。
- **绝对路径未被拒绝**：`sanitize_relative_path` 会把 `/etc/passwd` 的斜杠剥掉后当相对路径接受。改为直接抛 `UnsafePathError`。

### 数据

catalog 实测规模：15 家族 / 498 模型 / 9937 文件 / 8188 GGUF。

### 测试

127 项，全部离线：

| 套件 | 项数 | 覆盖 |
|------|------|------|
| `test_pure.py` | 60 | 数据模型 / 查询 / 导航状态机 / 路径安全 / 校验 / 三级兜底 |
| `test_e2e_local.py` | 28 | 本地 HTTP 服务：断流续传 / 校验失败 / 磁盘预检 / 已存在跳过 |
| `test_tui.py` | 39 | 状态机 + 4 种尺寸真 curses 渲染 |

`test_tui.py` 必须绑真 pty —— curses 在管道里会阻塞。

---

## [0.1.0] — 2026-12-12

首个可运行版本。自己爬 HF-Mirror，自带家族正则与量化解析。

因限流与解析准确性问题，已被 0.2.0 取代。