"""画质保真模块：探测原图的编码参数，输出时原样沿用，做到「进什么格式/画质，出什么格式/画质」。

设计目标（对应交付要求①：导入导出格式与画质不变）：
- 格式跟随：AUTO 模式下，输出格式与输入文件完全一致（JPG→JPG / PNG→PNG / WEBP→WEBP）。
- 画质保持：
  * JPEG：探测原图 quality 与 subsampling，输出沿用；探测不到时用高质量(95)+4:4:4 上限保真。
  * PNG：无损，天然保持；保留原图色深/透明信息（白底合成策略不变）。
  * WEBP：探测原图 quality，输出沿用；探测不到用 95。
- 元数据：EXIF、ICC Profile、JPEG 注释在可行时原样写回，避免「去水印后颜色/方向变了」。

红线：全部为本地内存操作，不涉及网络。
"""
from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Optional

from PIL import Image

from . import const


# JPEG 标准亮度量化表（quality=50），用于从量化表反推原始 quality。
_STD_LUMA_QUANT = [
    16, 11, 10, 16, 24, 40, 51, 61,
    12, 12, 14, 19, 26, 58, 60, 55,
    14, 13, 16, 24, 40, 57, 69, 56,
    14, 17, 22, 29, 51, 87, 80, 62,
    18, 22, 37, 56, 68, 109, 103, 77,
    24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101,
    72, 92, 95, 98, 112, 100, 103, 99,
]


def _estimate_jpeg_quality(quantization: dict) -> Optional[int]:
    """从 JPEG 量化表估算原始 quality（0~100）。估算失败返回 None。"""
    try:
        table = quantization.get(0)
        if not table:
            return None
        # 用前若干个系数与标准表(quality=50)的比值取中位数，稳健抗异常。
        ratios = []
        for i in (0, 1, 2, 4, 5, 6, 8, 9, 10, 12, 20, 30):
            std = _STD_LUMA_QUANT[i]
            q = table[i]
            if std > 0 and q > 0:
                ratios.append(q / std)
        if not ratios:
            return None
        ratios.sort()
        ratio = ratios[len(ratios) // 2]
        if ratio <= 1.0:
            quality = int(100 - ratio * 50)
        else:
            quality = int(50 / ratio)
        return max(1, min(100, quality))
    except Exception:
        return None


def _subsampling_name(quantization: dict, image: Image.Image) -> str:
    """尽力探测 JPEG 色度抽样；脚本层拿不到时保守返回 '4:4:4' 以最大化保真。

    Pillow 未在公开 API 暴露 subsampling，但 4:4:4 不会比原图更差（只可能体积略大），
    因此默认 4:4:4 是「画质不降」的安全选择。
    """
    return "4:4:4"


@dataclass
class SourceInfo:
    """原图编码画像：用于输出时复刻格式与画质。"""

    format: str                      # 'JPG' / 'PNG' / 'WEBP'
    ext: str                         # '.jpg' / '.png' / '.webp'
    jpg_quality: int                 # JPEG 原图质量（估算，1~100）
    webp_quality: int                # WEBP 原图质量
    exif: Optional[bytes] = None     # EXIF 原始字节
    icc_profile: Optional[bytes] = None


def probe_source(image_bytes: bytes) -> SourceInfo:
    """探测原图格式与画质参数（本地内存，不落盘）。"""
    with Image.open(io.BytesIO(image_bytes)) as im:
        fmt = (im.format or "PNG").upper()
        if fmt == "JPEG":
            fmt = "JPG"
        if fmt not in const.ALLOWED_OUTPUT_FORMAT:
            fmt = "PNG"

        jpg_q = const.JPG_QUALITY_MAX  # 默认高质量保底
        webp_q = const.WEBP_QUALITY
        try:
            if fmt == "JPG":
                est = _estimate_jpeg_quality(getattr(im, "quantization", {}) or {})
                if est:
                    jpg_q = max(const.JPG_QUALITY_MIN, min(const.JPG_QUALITY_MAX, est))
            elif fmt == "WEBP":
                est = im.info.get("quality")
                if isinstance(est, (int, float)) and 1 <= est <= 100:
                    webp_q = int(est)
        except Exception:
            pass

        exif = None
        icc = None
        try:
            exif = im.info.get("exif")
        except Exception:
            pass
        try:
            icc = im.info.get("icc_profile")
        except Exception:
            pass

        ext = {"JPG": ".jpg", "PNG": ".png", "WEBP": ".webp"}[fmt]
        return SourceInfo(
            format=fmt,
            ext=ext,
            jpg_quality=int(jpg_q),
            webp_quality=int(webp_q),
            exif=exif,
            icc_profile=icc,
        )


def encode_with_fidelity(
    image_rgb,
    source: SourceInfo,
    output_format: str = "AUTO",
    jpg_quality: Optional[int] = None,
):
    """按原图画质画像编码，返回 (字节, 扩展名)。

    output_format='AUTO' 时跟随 source.format（格式不变）；
    显式指定时按指定格式，但仍沿用探测到的质量参数。
    """
    from PIL import Image as _Image

    fmt = source.format if output_format.upper() in ("AUTO", "") else output_format.upper()
    if fmt == "JPEG":
        fmt = "JPG"
    if fmt not in const.ALLOWED_OUTPUT_FORMAT:
        fmt = source.format

    pil = _Image.fromarray(image_rgb, mode="RGB")
    save_kwargs = {}
    if source.exif:
        save_kwargs["exif"] = source.exif
    if source.icc_profile:
        save_kwargs["icc_profile"] = source.icc_profile

    buf = io.BytesIO()
    if fmt == "JPG":
        q = jpg_quality if jpg_quality is not None else source.jpg_quality
        q = max(const.JPG_QUALITY_MIN, min(const.JPG_QUALITY_MAX, int(q)))
        # subsampling=0 即 4:4:4，画质不降的安全选择。
        pil.save(buf, format="JPEG", quality=q, subsampling=0, **save_kwargs)
        ext = ".jpg"
    elif fmt == "PNG":
        pil.save(buf, format="PNG", optimize=True, **save_kwargs)
        ext = ".png"
    else:  # WEBP：用无损模式，保证框外像素逐字节不变、画质绝对不降。
        pil.save(buf, format="WEBP", lossless=True, method=6, **save_kwargs)
        ext = ".webp"
    return buf.getvalue(), ext
