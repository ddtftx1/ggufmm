"""catalog 三重分类的元数据：能力类型 / 推理架构 / 开源透明度。

**唯一职责**：把 catalog 里的分类键翻译成人话（中文名 + 一句话说明）。
不解析、不推断、不猜测某个模型属于哪一类——那是 catalog 生成器的事，
本模块只做查表。查不到就原样显示键名，绝不编造。

命名隔离：
  * 文件层 `file["kind"]` = gguf / raw / other（文件类型）
  * 模型层 `model["kind"]` = chat / vision-chat / ...（能力类型）
两者同名但语义完全不同。本模块只处理**模型层**，函数名统一带 `capability`
字样以免混淆。
"""

from __future__ import annotations

# ---------------------------------------------------------------- 能力类型
# 顺序即 TUI/CLI 里的展示顺序：先常用，再专用，最后兜底。
CAPABILITY_ORDER: tuple[str, ...] = (
    "chat",
    "vision-chat",
    "image-gen",
    "video-gen",
    "asr",
    "tts",
    "audio-chat",
    "embedding",
    "any-to-any",
    # catalog 2026-12 新增：纯组件仓库（只有 LoRA/mmproj/编码器等，没有成品权重）
    "component",
    "other",
)

#: 键 -> (中文名, 一句话说明)
#: 说明控制在 14 显示宽度以内，窄屏（40 列）也能放下。
_CAPABILITY: dict[str, tuple[str, str]] = {
    "chat": ("对话", "纯文本问答与补全"),
    "vision-chat": ("识图", "看图问答、OCR"),
    "image-gen": ("生图", "文生图、图生图"),
    "video-gen": ("生视频", "文生视频、图生视频"),
    "asr": ("语音识别", "语音转文字"),
    "tts": ("语音合成", "文字转语音"),
    "audio-chat": ("音频对话", "语音进语音出"),
    "embedding": ("向量检索", "RAG、语义相似"),
    "any-to-any": ("全模态", "任意模态互转"),
    "component": ("组件", "LoRA/编码器等，需配主模型"),
    "other": ("其他", "元数据缺失未归类"),
}

#: TUI 里给每类配的单字符标记，方便一眼扫出类型
CAPABILITY_MARK: dict[str, str] = {
    "chat": "C",
    "vision-chat": "V",
    "image-gen": "I",
    "video-gen": "D",
    "asr": "A",
    "tts": "T",
    "audio-chat": "U",
    "embedding": "E",
    "any-to-any": "X",
    "component": "K",
    "other": "?",
}


def capability_label(key: str) -> str:
    """能力类型的中文名；未知键原样返回。"""
    hit = _CAPABILITY.get(key)
    return hit[0] if hit else key


def capability_desc(key: str) -> str:
    """能力类型的一句话说明；未知键返回空串。"""
    hit = _CAPABILITY.get(key)
    return hit[1] if hit else ""


def capability_mark(key: str) -> str:
    """能力类型的单字符标记；未知键返回 '?'。"""
    return CAPABILITY_MARK.get(key, "?")


def capability_sort_key(key: str) -> tuple[int, str]:
    """按 CAPABILITY_ORDER 排序，未知类型排最后。"""
    try:
        return (CAPABILITY_ORDER.index(key), key)
    except ValueError:
        return (len(CAPABILITY_ORDER), key)


# ---------------------------------------------------------------- 推理架构
ARCH_ORDER: tuple[str, ...] = (
    "transformer",
    "moe",
    "mamba",
    "hybrid-mamba",
    "rwkv",
    "linear-attention",
)

_ARCH: dict[str, tuple[str, str]] = {
    "transformer": ("Transformer", "标准多头注意力"),
    "moe": ("MoE", "稀疏专家，激活远小于总量"),
    "mamba": ("Mamba", "纯状态空间，无注意力"),
    "hybrid-mamba": ("混合Mamba", "Mamba 与注意力交错"),
    "rwkv": ("RWKV", "纯 RNN，无 KV cache"),
    "linear-attention": ("线性注意力", "RetNet/xLSTM 等"),
}


def arch_label(key: str) -> str:
    hit = _ARCH.get(key)
    return hit[0] if hit else key


def arch_desc(key: str) -> str:
    hit = _ARCH.get(key)
    return hit[1] if hit else ""


def arch_sort_key(key: str) -> tuple[int, str]:
    try:
        return (ARCH_ORDER.index(key), key)
    except ValueError:
        return (len(ARCH_ORDER), key)


def arch_text(archs: tuple[str, ...] | list[str]) -> str:
    """多架构拼成一行，如 `MoE`、`Transformer+MoE`。空数组返回空串。"""
    if not archs:
        return ""
    # 单一 transformer 是默认值，不显示以免噪音
    if len(archs) == 1 and archs[0] == "transformer":
        return ""
    return "+".join(arch_label(a) for a in archs)


def arch_warning(archs: tuple[str, ...] | list[str]) -> str:
    """非 Transformer 架构给出兼容性提醒。

    llama.cpp 对 mamba/rwkv 等是逐个模型适配，不是通用能力，
    所以不能因为 arch 字段有值就暗示「一定能跑」。
    """
    risky = [a for a in archs if a not in ("transformer", "moe")]
    if not risky:
        return ""
    return "⚠ llama.cpp 需逐模型适配"


# ------------------------------------------------------------- 开源透明度
OPENNESS_ORDER: tuple[str, ...] = ("fully-open", "open-weights", "unknown")

_OPENNESS: dict[str, tuple[str, str]] = {
    "fully-open": ("完全开源", "权重+代码+数据+脚本"),
    "open-weights": ("开放权重", "仅权重，数据代码未公开"),
    "unknown": ("未核实", "不在白名单，未判定"),
}

#: 短标记，放在模型行尾
OPENNESS_MARK: dict[str, str] = {
    "fully-open": "★",
    "open-weights": "☆",
    "unknown": "",
}


def openness_label(key: str) -> str:
    hit = _OPENNESS.get(key)
    return hit[0] if hit else key


def openness_desc(key: str) -> str:
    hit = _OPENNESS.get(key)
    return hit[1] if hit else ""


def openness_mark(key: str) -> str:
    return OPENNESS_MARK.get(key, "")


def openness_sort_key(key: str) -> tuple[int, str]:
    try:
        return (OPENNESS_ORDER.index(key), key)
    except ValueError:
        return (len(OPENNESS_ORDER), key)
