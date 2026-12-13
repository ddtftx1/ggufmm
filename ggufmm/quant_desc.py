"""量化标签的一句话说明。

用途：TUI 量化层和 CLI `list --repo` 里，在标签右侧附一句人话解释，
让不熟悉 GGUF 量化命名的人也能直接判断该选哪个。

设计约束：
  * **一句话，最长 16 显示宽度**（8 个汉字），40 列窄屏也能同排显示
  * 只说「体积/质量取舍」这一件事，不展开技术细节
  * 未知标签返回空串，调用方不显示描述而不是显示「未知」

命名规律（备查，不展示给用户）：
  Q  = 传统量化      IQ = 带重要性矩阵的量化（同体积质量更好，解码更慢）
  _K = K-quant 混合块，_S/_M/_L = 同档位里小/中/大
  _XXS/_XS/_S/_M = 压得越狠，质量损失越大
"""

from __future__ import annotations

#: 标签 → 一句话描述。每条 ≤ 16 显示宽度。
QUANT_DESC: dict[str, str] = {
    # ---- IQ 系列 ----
    "IQ1_S": "极小，质量很差",
    "IQ1_M": "极小，质量很差",
    "IQ2_XXS": "很小，勉强可用",
    "IQ2_XS": "很小，质量偏低",
    "IQ2_S": "很小，质量偏低",
    "IQ2_M": "小体积，尚可",
    "IQ3_XXS": "小体积，一般",
    "IQ3_XS": "小体积，一般",
    "IQ3_S": "小体积，可用",
    "IQ3_M": "中小，质量较好",
    "IQ4_XS": "中等，质量好",
    "IQ4_NL": "中等，质量好",

    # ---- Q2/Q3：手机端下限 ----
    "Q2_K": "很小，质量差",
    "Q2_K_S": "很小，质量差",
    "Q3_K_S": "小体积，偏低",
    "Q3_K_M": "小体积，可用",
    "Q3_K_L": "小，接近中等",

    # ---- Q4：主流推荐档 ----
    "Q4_0": "中等，老格式",
    "Q4_1": "中等，老格式",
    "Q4_K_S": "中等，省空间",
    "Q4_K_M": "中等，最推荐",
    "Q4_K_L": "中等偏大，好",

    # ---- Q5/Q6：质量优先 ----
    "Q5_0": "偏大，老格式",
    "Q5_1": "偏大，老格式",
    "Q5_K_S": "偏大，质量好",
    "Q5_K_M": "偏大，质量好",
    "Q6_K": "大，接近原版",

    # ---- Q8 及以上：几乎无损 ----
    "Q8_0": "很大，几乎无损",
    "F16": "半精度无损",
    "BF16": "半精度无损",
    "F32": "全精度最慢",

    # ---- 非量化 ----
    "UNKNOWN": "未标注量化",
}

#: 展示用最大宽度（显示宽度）
MAX_DESC_WIDTH = 16


def describe_quant(label: str) -> str:
    """返回一句话描述；未知标签返回空串。"""
    return QUANT_DESC.get(label.strip().upper(), "")


def short_desc(label: str, limit: int = MAX_DESC_WIDTH) -> str:
    """按显示宽度裁到 limit（兜底；正常描述本就不会超）。"""
    text = describe_quant(label)
    if not text:
        return ""
    width = 0
    out = []
    for ch in text:
        w = 2 if ord(ch) > 0x2E80 else 1
        if width + w > limit:
            break
        out.append(ch)
        width += w
    return "".join(out)


def all_lengths() -> dict[str, int]:
    """自检用：返回每条描述的显示宽度。"""
    return {
        k: sum(2 if ord(c) > 0x2E80 else 1 for c in v)
        for k, v in QUANT_DESC.items()
    }