# Changelog

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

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