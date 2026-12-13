# Changelog

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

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