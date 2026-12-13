# 贡献指南

## 开发环境

只依赖 Python 标准库，没有 requirements。

```bash
git clone https://github.com/ddtftx1/ggufmm.git
cd ggufmm
python3 -m ggufmm --version     # 验证能跑
```

需要 Python ≥ 3.11（用到 `tomllib`）。

## 改动前请先跑测试

```bash
python3 tests/test_pure.py
python3 tests/test_e2e_local.py
python3 tests/test_tui.py
```

三套合计 127 项，全部离线，不访问任何外部站点。改动后这三套必须仍然全绿。

## 几条架构约束

这些约束来自踩过的坑，改动时请遵守：

### 1. 不做二次解析

家族名只取 `family["name"]`，量化只取 `file["quant_label"]`，类型只取 `file["kind"]`。

**不要**加「从 repo 名猜家族」「从文件名猜量化」的逻辑。v0.1 就是这么做的，命名不规范时分组错乱、量化层整层为空。

### 2. 远程失败不清空缓存

`catalog_store.py` 的失败分支里**不能**出现 `catalog_path.unlink()`。

缓存过期 + 远程拉取失败 → 沿用旧缓存继续工作。只有缓存本身解析失败才改名留档（`catalog.json.bad-<时间戳>`），不直接删除。

### 3. 不删除 `.part`

`download.py` 在中断、校验失败时都保留 `.part`，下次从断点续传。

**不要**加清理 `.part` 的代码。手机上大模型动辄几十 GB，重下代价太高。

### 4. 下载后必须校验

即使是 `quick` 模式，也至少验 GGUF magic + 字节数。不存在「跳过校验」的分支。

`kind == "raw"` 的文件例外 —— 它本来就不是 GGUF，只验字节数。

### 5. curses 绘制留 1 列

终端的右下角单元格写入会返回 `ERR`（自动换行机制）。所有绘制走 `tui.py::_add()`，它统一留 1 列并吞掉 `ERR`。

直接调 `stdscr.addnstr(...)` 会在某些尺寸下崩掉整帧。

### 6. TUI 测试必须用 pty

`tests/test_tui.py` 用 `pty.openpty()` 起子进程。用 `subprocess.run(capture_output=True)` 会永久阻塞 —— curses 在管道里拿不到终端尺寸。

## 测试新功能

新增功能请配套写测试，且必须离线可跑。本地 HTTP 服务用 `http.server` + `socketserver` 起（见 `test_e2e_local.py`），不要依赖真实外网。

## 代码风格

- 中文注释，`from __future__ import annotations` 开头
- 用 `dataclass(slots=True)` 而不是手写 `__init__`
- 错误信息要说明「发生了什么 + 怎么处理」，不要只抛原始异常
- 日志走 `logs.get_logger()`，不要 `print()` 到 stderr（CLI/TUI 自己负责排版）

## 提交

```
<模块>: <一句话说明>

<可选：为什么这么改，踩了什么坑>
```

例：

```
download: 保留校验失败时的 .part

原先校验失败会删掉 .part，导致几十 GB 重下。
改为保留，下次 Range 续传从断点继续。
```

## 发布新版本

1. 改 `ggufmm/__init__.py` 和 `pyproject.toml` 里的版本号
2. `CHANGELOG.md` 加一节
3. 打 tag：`git tag -a v0.2.0 -m "v0.2.0" && git push --tags`
