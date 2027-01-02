# ggufmm

**GGUF 模型管理器**：在 Termux / Android 上浏览、筛选、下载 GGUF 模型。

只消费静态 `catalog.json`，不实时爬 HuggingFace，因此索引查询**零网络请求**、不受上游限流影响。

```
索引源  https://github.com/ddtftx1/gguf-catalog
        └─ releases/latest/download/catalog.json
```

零第三方依赖（纯 Python 标准库），要求 **Python ≥ 3.11**。

---

## 它解决什么问题

在手机上找 GGUF 模型通常要做这些事：打开浏览器 → 搜索 → 翻仓库 → 看有哪些量化 → 复制文件名 → 拼 resolve URL → 下载。

这个工具把这些压缩成：

```bash
ggufmm list --family Qwen
ggufmm list --repo unsloth/Qwen4-35B-A3B-GGUF
ggufmm get --repo unsloth/Qwen4-35B-A3B-GGUF --quant Q4_K_M --yes
```

以及一个三级下钻的 TUI，方向键选到文件直接下载。

---

## 安装

### Termux（Android）

```bash
pkg install python git -y
git clone https://github.com/ddtftx1/ggufmm.git ~/ggufmm
cd ~/ggufmm
bash scripts/install.sh
```

装完后**任意目录**直接输入 `ggufmm` 即可：

```bash
cd /sdcard && ggufmm
```

### 桌面 Linux / macOS

```bash
git clone https://github.com/ddtftx1/ggufmm.git
cd ggufmm
python3 -m pip install --user .
ggufmm --version
```

或免安装，源码树内直接跑：

```bash
python3 -m ggufmm list
```

### 卸载

```bash
cd ~/ggufmm && bash scripts/install.sh --uninstall
```

---

## 首次运行

```bash
ggufmm
```

无参数 → 直接进 TUI。首次会拉取 catalog，之后 7 天内不再联网。

如果拉取失败，会按下面顺序兜底，**不会清空已有缓存**：

```
1. 本地缓存（7 天内）      → 完全不联网
2. 远程 catalog_url        → 校验 JSON 合法后原子落盘
3. 内置 seed_catalog.json  → 断网也能打开 TUI
```

### 超大 catalog（≥ 32MiB）

最新一份 catalog 已经 300MB+（5 万多模型 / 80 多万文件），以后还会更大。
这种规模不可能整包 `json.loads`（内存峰值 >1GB），所以超过 32MiB 会自动改走
**mmap 流式扫描 + SQLite 磁盘索引**：

```
catalog.json ──流式扫一遍──▶ catalog.json.idx（只建一次）
                                │
                          之后所有查询走 SQL，不再碰 JSON
```

* 首次建索引需几十秒（317MB 实测 85.9s，RSS 峰值 92MB）
* json 变了（size/mtime）就自动重建，不用手动删索引
* 内存占用与 catalog 大小基本无关（只占「一个模型」）
* 索引文件在 `cache_dir/catalog.json.idx`（317MB → 约 220MB）

---

## CLI

```bash
# 家族总览（默认层）
ggufmm list

# 展开到模型层
ggufmm list --family Qwen --models
ggufmm list --grep 7B

# 单个仓库的量化分组（最常用）
ggufmm list --repo unsloth/Qwen4-35B-A3B-GGUF

# 全站某量化的所有文件
ggufmm list --quant Q4_K_M --files

# 三重分类概览（能力 / 架构 / 开源度）
ggufmm list --taxonomy

# 按能力筛：只要识图模型
ggufmm list --capability vision-chat --gguf-only --models

# 按架构筛：只要 MoE
ggufmm list --arch moe --gguf-only --models

# 按开源度筛
ggufmm list --openness open-weights --gguf-only --models

# 组合：完全开源 + 语音识别
ggufmm list --capability asr --openness fully-open --gguf-only --models

# 下载：精确文件
ggufmm get --repo owner/name --file Q4_K_M/xxx.gguf --yes

# 下载：某量化的全部文件
ggufmm get --repo owner/name --quant Q4_K_M --yes

# 清理未完成的下载残留
ggufmm cleanup

# 校验本地文件（strict 会算全量 sha256）
ggufmm verify ~/model/owner__name/Q4_K_M/xxx.gguf --strict

# 强制刷新索引
ggufmm refresh

# 环境自检
ggufmm doctor

# 查看生效配置 / 配置模板
ggufmm config
ggufmm config --example
```

### `list` 的四个展开深度

| 参数 | 输出层 |
|------|--------|
| 无 | 家族（约 15 行） |
| `--models`，或 `--family` / `--quant` / `--grep` | 模型 |
| `--files` | 文件明细（含 sha256） |
| `--repo <owner/name>` | 该仓库的量化分组 |
| `--taxonomy` | 三个分类维度的分布概览 |

### 三重分类

上游 catalog 把模型分成三个互相独立的维度，可以任意组合筛选。

| 维度 | 参数 | 取值 |
|------|------|------|
| 能力类型 | `--capability` / `--cap` | `chat` `vision-chat` `image-gen` `video-gen` `asr` `tts` `audio-chat` `embedding` `any-to-any` `component` `other` |
| 推理架构 | `--arch` | `transformer` `moe` `mamba` `hybrid-mamba` `rwkv` `linear-attention` |
| 开源透明度 | `--openness` | `fully-open` `open-weights` `unknown` |

模型列表里会带标记，一眼看出这是什么模型：

```
标记  仓库                                                      下载  文件  量化      体积
--------------------------------------------------------------------------------
[V] MoE ☆  unsloth/Qwen4-35B-A3B-GGUF                          251451    57    27  849.1GiB
[A] ☆      handy-computer/whisper-medium-gguf                  163214     6     6    6.7GiB
[I] ☆      unsloth/Qwen-Image-2.1-Turbo-GGUF                    52000    12    12   60.4GiB
```

能力标记：`C`对话 `V`识图 `I`生图 `D`生视频 `A`语音识别 `T`语音合成
`U`音频对话 `E`向量检索 `X`全模态 `K`组件 `?`其他。
开源度标记：`★`完全开源 `☆`开放权重（`unknown` 不显示标记）。
依赖标记：`⚠` 缺必需槽位（如缺 mmproj）或不能独立运行（仅组件 / 需配主模型）。

### 模型依赖（deps / role）

catalog 2026-12 起每个文件带 `role`，每个模型带 `deps`：

| 字段 | 含义 |
|---|---|
| `files[].role` | `main` / `shard` / `denoiser` / `vae` / `text_encoder` / `mmproj` / `codec` / `lora` … |
| `deps.required` | 运行必需槽位（image-gen→vae+text_encoder；vision-chat→mmproj；tts→codec） |
| `deps.missing` | 本仓库没有、要另找的槽位 |
| `deps.standalone` | 能否独立运行（看这个，不是看 `complete`） |
| `deps.component_only` | 仓库全是组件，没有成品权重 |
| `deps.base_model` | `{repo_id, relation, hard}`，adapter 是硬依赖 |

`ggufmm list --repo <repo>` 会多一行「依赖 …」；旧 catalog 没有这些字段时
完全兼容（不显示、不报警）。

### 分片读取（catalog > 1.9 GB）

上游超过 2 GB 硬限时会把 `catalog.json` 切成分片索引（`split: true` + `parts[]`）。
ggufmm 拉取时自动识别：逐片下载 → 按字节拼回完整 catalog → 照常建索引
（不整体 json.loads，内存只占几十 MB）。取消/失败会一并清掉分片临时文件。

**注意 `unknown` 不等于闭源**，只是 catalog 作者没有人工核实。同理 `other`
不等于垃圾，只是元数据缺失、名字也看不出能力。

架构里出现 `mamba` / `rwkv` 等非 Transformer 值时，CLI 会提示
「llama.cpp 需逐模型适配」——因为上游是逐个模型适配的，不是通用能力。

---

## 量化档位说明

每个量化标签在 CLI 和 TUI 里都会附一句说明，直接告诉你体积与质量的取舍：

```
量化        说明               文件      体积  状态
-----------------------------------------------------
IQ2_XXS     很小，勉强可用        2   21.8GiB
IQ3_S       小体积，可用          2   26.8GiB
Q4_K_M      中等，最推荐          3   33.0GiB  ✓全 3
Q5_K_M      偏大，质量好          2   39.5GiB
Q8_0        很大，几乎无损        4   58.1GiB
F16         半精度无损            1  857.6MB
```

说明只描述「多大 / 多好」，不展开技术细节，最长 14 显示宽度，40 列窄屏也能同排显示。

选择建议：

| 场景 | 推荐 |
|------|------|
| 手机内存紧，先跑起来 | `Q3_K_M` / `IQ3_S` |
| 通用，质量与体积平衡 | **`Q4_K_M`** |
| 追求质量，不在乎体积 | `Q5_K_M` / `Q6_K` |
| 需要几乎无损 | `Q8_0` / `F16` |
| 只做评测基准 | `F16` / `F32` |

---

## 已下载检测

程序会扫描 `model_dir`，记住里面已有哪些文件。再次浏览时会直接告诉你这个模型已经下载过：

```bash
$ ggufmm get --repo unsloth/Qwen4-35B-A3B-GGUF --quant Q4_K_M --yes
  跳过（已存在）：unsloth/Qwen4-35B-A3B-GGUF :: Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00003.gguf
    → /data/data/com.termux/files/home/models/unsloth__Qwen4-35B-A3B-GGUF/Q4_K_M/xxx.gguf

全部 3 个文件都已在本地，无需下载。
```

TUI 里量化层右列显示 `已下2/3`，文件层显示 `✓已下载`。

### 三种命中方式

因为模型目录里常混着两类文件，检测不只认一个固定路径：

| 方式 | 路径 | 场景 |
|------|------|------|
| 规范路径 | `MODEL_DIR/<owner>__<repo>/<path>` | ggufmm 自己下的 |
| 同名平铺 | `MODEL_DIR/<file_name>` | 手工下载的 |
| 子目录同名 | `MODEL_DIR/**/<file_name>` | 手工分过目录的 |

命中后还会比对**文件大小**：

- 大小一致 → 视为同一文件，跳过
- 大小不同 → 标记「同名但大小不同」，仍然重新下载（不静默当成已有）

`.part` 和 `.incomplete/` 里的文件不计入已下载。

索引按 30 秒 TTL 缓存，下载完成后自动失效重建。

---

## TUI

```
ggufmm            # 或 ggufmm tui
```

三级下钻：`families → models → quants → files`

```
┌──────────────────────────────────────────────────────────────────────┐
│ ggufmm · families              全部模型 › Qwen › Qwen4-35B-A3B       │
├──────────────────────────────────────────────────────────────────────┤
│ Qwen                                195 模型  4603 文件  53.3TiB   █ │
│ Gemma                                41 模型   695 文件   6.3TiB     │
│ DeepSeek                             22 模型   534 文件  21.2TiB     │
│ GLM                                   8 模型   337 文件  13.4TiB     │
│ 其他/未归类                         185 模型  2241 文件  23.8TiB     │
├──────────────────────────────────────────────────────────────────────┤
│ 本地缓存 · 缓存 0.0 天，未超过 7 天                        缓存 7天   │
│ Enter进入 ←返回 ↑↓移动 /搜索 d下载 r刷新 ?帮助 q退出                 │
└──────────────────────────────────────────────────────────────────────┘
```

### 按键

> `f` 打开分类筛选，连按会在 **能力 → 架构 → 开源度** 之间循环；
> `F` 一次清空所有分类条件。

| 键 | 作用 |
|----|------|
| `Enter` | 进入下一层；文件层＝打开下载设置页 |
| `←` `h` `Backspace` | 返回上一层 |
| `↑` `↓` `k` `j` | 移动 |
| `PgUp` `PgDn` | 翻 10 行 |
| `g` `G` | 首行 / 末行 |
| `/` | 搜索当前层（Esc 取消） |
| `Space` | 标记 / 取消标记（文件层） |
| `a` | 标记整个列表（文件层） |
| `c` | 清空标记 |
| `d` | 下载设置（有标记则批量） |
| `r` | 更新索引（进「索引来源」设置页） |
| `s` | 设置页（下载源切换 / 手动更新索引 / 外链） |
| `?` `i` | 帮助 |
| `q` / `Esc` | 返回上一层；家族层退出 |
| `Q` | 直接退出 |

---

## 设置页（`s`）

按 `s` 打开，↑↓ 选、Enter 执行、`s`/Esc 返回：

| 项 | 行为 |
|---|---|
| 手动更新索引 | 先进「索引来源设置页」（同下一节） |
| 下载源 | 进子菜单三选一：**镜像源**（hf-mirror.com）／**官方源**（huggingface.co）／**自动**（跟随 catalog 的 endpoint，失败换另一个源重试）。选中后写进 `config.toml` 的 `download_base`，本次也立即生效 |
| 打开项目仓库 / 索引仓库 / 作者主页 | 系统浏览器打开 |

设置页底部提示行会列出当前生效的下载源。

---

## 索引来源设置页

按 `r`（或设置页「手动更新索引」）不会立即联网，先进这个页：

| 选项 | 说明 |
|---|---|
| 默认源 | `cfg.catalog_url`（GitHub Releases latest 的 `catalog.json`） |
| 自定义链接 | 手填 `http://` / `https://`，指向 `catalog.json` 或等价 json |

* 输入态下 `j` / `k` / `q` 是链接里的普通字符，切回默认源用方向键 `↑`
* 离线模式（`--offline`）不开放这个页，直接提示「未发起索引更新」
* `Enter` 后进入独立进度页（同上一节）
* 页面里会列两行可选链接（供填「自定义链接」用）：
  * 镜像 `catalog-YYYYMMDD`：`.../releases/latest/download/catalog.json`（默认源）
  * 官方 `catalog-hf-YYYYMMDD`：同一路径只是 tag 带 `-hf` 后缀；
    直链形如 `.../releases/download/catalog-hf-YYYYMMDD/catalog.json`

### 默认源失败会自动换最近资产

默认源指向 `releases/latest/download/catalog.json`（latest 可能指向任一 flavor，
也可能被坏资产 404）。失败时会用 GitHub API 列出最近 8 个 `catalog*` Release，
各取 `catalog.json` 逐个重试（最多 4 个，界面上显示「换最近资产重试 2/5…」）。
都失败才退到旧缓存 / 种子。

---

## 下载连接数：固定 32

模型动辄几十 GB，单连接太慢。现在每个文件拉 **32 条连接并行**：

* 按 Range 把文件切成小块丢进队列，**谁下完谁抢下一块**（不均分，避免慢连接拖全队）
* 写盘用 `pwrite` 按偏移写，中间有空洞也没关系
* 进度记在 `<文件>.state`，取消或断网后下次接着下
* 小文件（< 4 MiB）或服务器不支持 Range 时，自动退回单连接

**连接数不可配置**：`net.CONNECTIONS = 32` 是写死的常量。
旧版的 `max_concurrent` 实际从未被下载器使用，已删除。

### 索引下载残留会自动清理

之前更新索引中途取消会留下 `catalog.json.part`，下次进度页把它当成「已下好的字节」，
看起来像一进页就突然下了几十 MB。现在取消或失败后会直接清掉
`.part` / `.part.state` / `.part.tmp`；超过 64 MiB 的坏档不再改名留档，直接删。

---

## 下载设置页

文件层按 `Enter`（或 `d`）不会立刻下载，而是先进入设置页选源：

| 选项 | 说明 |
|---|---|
| 默认源 | 按清单拼 `resolve` 直链（base = 下载源，见下一节）；主源失败会自动换备选源重试 |
| 自定义直链 | 手填 `http://` / `https://` 直链，仅限单文件 |

自定义直链**不比对清单体积与 sha256**（换镜像、换量化、别人分享的直链都可能对不上），
但仍校验 GGUF 文件头；落盘名按清单取，保证本地库能认出来。
批量多选时只允许默认源，填了自定义直链会被拦下并说明。

填「自定义直链」时页面底部会显示可填的格式与例子：
`<源>/<owner>/<repo>/resolve/main/<文件路径>`（源 = `https://hf-mirror.com` 或
`https://huggingface.co`），当前文件会直接拼出示例。

### 默认源会换备选源重试

下载源模式为「自动」（`download_base` 空）时，默认源的候选 base 是
**[主源] + [另一个]**：主源失败（非取消）会自动换另一个再试：

* 主源 = catalog 的 `endpoint`（hf-mirror 或 huggingface.co），缺则 `hf-mirror.com`
* 备选 = `huggingface.co` ↔ `hf-mirror.com` 之中不是主源的那个

在设置页把下载源钉成「镜像源」或「官方源」时只有一个 base，不换。
（`Downloader.base_urls` 这个列表；取消时不会换源重试。）

### 取消是立即的

按 `Esc` 会直接掐断在途 TCP（`HttpClient.abort_all()`），
并按 `read1` 逐包读取，不再为凑满 1MiB 阻塞——
龟速链路上实测掐断后 **0.01s** 内退出。

取消后**自动删除本次任务的全部残留**（`.part` 与可能已落盘的成品），
已成功的任务不动，也不再弹「是否删除残留」的 `y/n` 确认。

---

## 独立进度页

刷新索引（`r` / 设置页「手动更新索引」）和下载都会切进一个全屏进度页，
不再挤在主列表底部。页里两条进度条：

| 场景 | 第 1 条 · 当前项（单项） | 第 2 条 · 总进度（整段） |
|---|---|---|
| 拉取 catalog | 当前 catalog.json 已下 / 总字节 + 速度 | 已下 / 2×总字节（下载段） |
| 建索引 | 当前正在解析的模型：字节偏移 / 总字节 | (总字节 + 偏移) / 2×总字节 |
| 下载模型 | 当前文件字节 + 速度 | 所有任务累计字节 / 累计总量 |

catalog 更新时下载与解析处理的是同一份 S 字节，因此把「下载 + 解析」
视作 2S 的整段工作量：总进度条跨阶段连续推进，右侧标注
「下载 42% · 解析 0%」的阶段占比；上面一条只显示当前这一个东西的进度。

* 后台线程跑，主循环继续转 —— 不再「看着像卡死」
* `Esc` 中断：索引丢弃临时库（旧索引不动），下载保留 `.part` 可续传
* 完成后任意键返回

---

## 下载行为

```
1. 目标已存在且校验通过        → 跳过，不发请求
2. 磁盘剩余 ≥ 文件大小 × 1.10  → 否则直接失败并说明
3. 下载到 MODEL_DIR/.incomplete/<owner>__<repo>/<path>
4. 校验（quick: magic+size / strict: +sha256）
5. os.replace() 原子移入 MODEL_DIR/<owner>__<repo>/<path>
6. 中断或校验失败 → .part 原样保留，下次 Range 续传
```

几条硬约束：

- **不删除 `.part`**：中断、校验失败都保留，下次从断点继续
- **不绕过校验**：`quick` 也至少验 GGUF magic + 字节数
- `kind == "raw"` 的文件不做 magic 校验（它本来就不是 GGUF）
- 跨文件系统 `os.replace` 失败时退化为「复制 + 重命名」

落盘结构（**平铺，不套文件夹**）：

```
~/models/
├── qwen2.5-0.5b-instruct-q4_k_m.gguf          ← 直接躺在这一层
├── gemma-2b.Q4_K_M.gguf
├── Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00003.gguf
└── .incomplete/                               ← 点目录，ls 默认看不见
    └── unsloth__Qwen4-35B-A3B-GGUF/
        └── Q4_K_M/
            └── ....part
```

正式文件直接放在 `model_dir` 根下，没有 `owner__repo` 子目录。

**重名处理**：catalog 里 9937 个文件中有 747 个文件名重复，但其中 278 个
大小完全一致（同一文件放在多个镜像仓库），这类共用原名不会丢东西。
只有 469 个「同名且大小不同」才真的会互相覆盖，它们会加 owner 前缀：

```
Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf        ← 89%，干净原名
huihui-ai__Qwen4-35B-A3B-UD-IQ2_XXS-00001-...gguf   ← 10%，真冲突才加
```

未完成的 `.part` 仍然留在 `.incomplete/`（点开头，`ls` 不显示），
这样半截文件不会和正式模型混在一起。

---

## 中断与清理

### TUI

下载过程中按 `Esc` 立即中断：

```
┌──────────────────────────────────────────────────────────────┐
│ ggufmm · files         全部模型 › Qwen › Qwen4-35B › Q4_K_M   │
├──────────────────────────────────────────────────────────────┤
│ ● Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00003.gguf  16.5GiB  gguf │
│ ○ Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00003.gguf  16.5GiB  gguf │
├──────────────────────────────────────────────────────────────┤
│ ⠹ [1/3] Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00003.gguf          │
│ ██████████░░░░░░░░░░░░░░░░  38%  6.3GiB/16.5GiB  3.1MiB/s    │
│ 下载中…  Esc 中断下载  （中断后可选择删除残留）                │
└──────────────────────────────────────────────────────────────┘
```

中断后**自动**弹出询问，不需要再按键：

```
┌──────────────────────────────────────────────────────────────┐
│ 下载已中断                                                    │
│                                                              │
│   已取消 1 个文件，残留约 6.3GiB                               │
│                                                              │
│   删除残留？                                                  │
│      [y] 删除，释放 6.3GiB 空间                                │
│      [n] 保留，下次续传（推荐）                                │
│                                                              │
│   位置：~/models/.incomplete                                  │
│                                                              │
│  y删除  n/Esc保留                                             │
└──────────────────────────────────────────────────────────────┘
```

### CLI（Ctrl+C）

```bash
$ ggufmm get --repo owner/name --quant Q4_K_M --yes
准备下载 3 个文件，共 33.0GiB
  …
^C

已中断下载。
残留 1 个文件，共 6.3GiB：
  Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00003.gguf
位置：/data/data/com.termux/files/home/models/.incomplete

删除这些残留？[y/N] 
```

随时手动清理：

```bash
# 列出残留并询问
ggufmm cleanup

# 直接清掉
ggufmm cleanup --yes
```

### 默认行为：保留而非删除

中断、失败都**默认保留** `.part`，因为手机上几十 GB 的模型重下代价太高。

- 中断 → 保留，下次 Range 续传从断点继续
- 校验失败 → 保留，可排查后重试
- 只有你明确选 `y` 才会删除

删除只在你确认时发生，且只删你自己那次的残留，不碰 `.incomplete` 以外的任何东西。

---

## 配置

优先级：**默认值 < 配置文件 < 环境变量 < 命令行**

配置文件查找顺序：`$XDG_CONFIG_HOME/ggufmm/config.toml` → `config.json` → 当前目录 `config.toml`

```toml
model_dir = "~/models"
cache_dir = "~/.cache/ggufmm"

catalog_url = "https://github.com/ddtftx1/gguf-catalog/releases/latest/download/catalog.json"
cache_ttl_days = 7

# 模型文件下载源（resolve 直链的 base，默认源用）。
#   留空 -> 自动：跟随 catalog 的 endpoint（缺则 hf-mirror.com），失败换另一个源重试
#   mirror / official  -> 也可以直接写这两个预设名（设置页里切换就是写 URL）
download_base = ""
# download_base = "mirror"    # -> https://hf-mirror.com
# download_base = "official"  # -> https://huggingface.co

verify_mode = "quick"        # quick | strict

# 连接数固定 32，不提供配置项（见下方「下载连接数」）
http_timeout = 30
max_retries = 3
user_agent = "ggufmm/0.2 (+llama.cpp; termux)"

tui_default = true
```

### 环境变量

| 变量 | 作用 |
|------|------|
| `GGUFMM_MODEL_DIR` | 模型目录 |
| `GGUFMM_CACHE_DIR` | 缓存目录 |
| `GGUFMM_CATALOG_URL` | 覆盖 catalog 地址 |
| `GGUFMM_DOWNLOAD_BASE` | 覆盖下载源（如 https://huggingface.co） |
| `GGUFMM_TTL_DAYS` | 缓存天数 |
| `GGUFMM_VERIFY_MODE` | quick / strict |
| `GGUFMM_HOME` | 启动器指向的程序目录 |

### 命令行覆盖

```bash
ggufmm --model-dir /sdcard/models list
ggufmm --cache-dir /sdcard/.ggufmm refresh
ggufmm --catalog-url https://example.com/catalog.json refresh
ggufmm --offline list
```

---

## 换成你自己的索引

`catalog.json` 是纯数据，任何人都可以自己生成一份。格式见
[gguf-catalog](https://github.com/ddtftx1/gguf-catalog)，schema 版本为 `1`：

```
family : name, downloads, models[]
model  : repo_id, downloads, likes, last_modified, sha, files[]
file   : path, file_name, size, kind(gguf|raw), quant_label, quant_raw, sha256
```

程序**不做任何二次解析**：家族名直接取 `family.name`，量化标签直接取 `quant_label`，
文件类型直接取 `kind`。不存在"从仓库名猜家族"或"从文件名猜量化"的逻辑。

指向自己的：

```bash
ggufmm --catalog-url https://your.host/catalog.json refresh
```

---

## 兼容性

| 环境 | 状态 |
|------|------|
| Termux (Android, Python 3.14) | ✅ 主要目标平台，实测通过 |
| Debian/Ubuntu (Python 3.11+) | ✅ |
| macOS | ✅ 需要 `import curses` 可用（系统自带） |
| Windows | ⚠️ CLI 可用，TUI 需要 `windows-curses` |
| Python 3.10 及以下 | ❌ 缺 `tomllib` |

TUI 在 40×14 到 100×30 之间实测正常，小于 24×8 会显示提示而非崩溃。

---

## 测试

全部离线，不访问任何外部站点。

```bash
python3 tests/test_pure.py         # 60 项：数据模型 / 查询 / 导航 / 路径安全 / 校验 / 三级兜底
python3 tests/test_e2e_local.py    # 28 项：本地 HTTP 服务，断流续传 / 校验失败 / 磁盘预检
python3 tests/test_tui.py          # 40 项：状态机 + 4 种尺寸真 curses 渲染（pty）
python3 tests/test_library.py      # 27 项：本地已下载检测 / 量化描述长度
python3 tests/test_cancel.py       # 38 项：取消 / 残留清理 / 续传
python3 tests/test_layout.py       # 26 项：平铺落盘 / 重名消歧 / 临时路径
```

合计 219 项。

`tests/test_tui.py` 用的是真 pty —— curses 在管道里会阻塞，必须绑 pty 才能测。

---

## 项目结构

```
ggufmm/
├── bin/ggufmm                 源码树内直接运行的入口
├── ggufmm/
│   ├── cli.py                 7 个子命令
│   ├── config.py              配置（含 seed 路径常量）
│   ├── models.py              catalog 只读数据模型
│   ├── catalog_store.py       三级兜底 + TTL + 原子落盘
│   ├── net.py                 HTTP / Range 续传 / 429 退避
│   ├── download.py            .part → 校验 → 原子落盘
│   ├── verify.py              magic / size / sha256
│   ├── (download.py 内含取消与清理逻辑)
│   ├── paths.py               路径清洗与穿越防护
│   ├── query.py               过滤（CLI 与 TUI 共用）
│   ├── layout.py              平铺落盘路径 / 重名消歧
│   ├── library.py             本地已下载检测（三种命中 + 大小比对）
│   ├── quant_desc.py          量化档位一句话说明
│   ├── tui.py                 三级下钻 + 下载视图
│   ├── tui_draw.py            宽度计算 / 进度条 / 面包屑
│   └── data/seed_catalog.json 内置种子（15 家族 / 38 模型 / 149 文件）
├── tools/lmarun               启动整模型（llama.cpp 封装）
├── scripts/
│   ├── install.sh             安装/卸载启动器
│   └── make_seed.py           从完整 catalog 生成种子
├── tests/
└── pyproject.toml
```

---

## 故障排查

| 现象 | 原因 | 处理 |
|------|------|------|
| `catalog 加载失败` | 网络不通且无种子 | 检查网络；确认 `ggufmm/data/seed_catalog.json` 存在 |
| `schema 版本不支持` | catalog 结构升级 | 升级 ggufmm |
| `TUI 启动失败` | `TERM` 不对 | 改用 `ggufmm list`；或 `export TERM=xterm-256color` |
| 下载停在 0% | 上游限流 | 等一会重试，`.part` 会续传 |
| `磁盘空间不足` | 剩余 < 大小×1.1 | 清理后重试，`.part` 保留 |
| 中文搜索没反应 | 输入法未注入 curses | 用 CLI 的 `--grep` |
| `ggufmm: 程序目录无效` | 项目被移动过 | 到新位置重跑 `bash scripts/install.sh` |

---

## 相关项目

- [gguf-catalog](https://github.com/ddtftx1/gguf-catalog) —— 本工具的索引数据源

## 许可

MIT
