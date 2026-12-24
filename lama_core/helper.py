"""图像处理工具：读图校正、掩码生成、Crop 裁剪、大图保护、输出编码。

红线：全部为本地内存操作，不涉及任何网络。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import List, Tuple

import cv2
import numpy as np
from PIL import Image, ImageOps

from . import const


def read_image_rgb(file_path: str | Path) -> np.ndarray:
    """按 EXIF 方向读图；RGBA 先白底合成再转 RGB；返回 HxWx3 uint8。

    参数:
        file_path: 本地图片路径（已通过后缀白名单与文件名过滤）。
    返回:
        RGB 顺序的 numpy 数组，dtype=uint8。
    """
    with Image.open(file_path) as pil_image:
        # 按 EXIF 方向信息旋转，避免手机拍摄图方向错乱。
        oriented = ImageOps.exif_transpose(pil_image)
        if oriented.mode in ("RGBA", "LA") or (
            oriented.mode == "P" and "transparency" in oriented.info
        ):
            # 透明通道先与纯白底合成，再转 RGB（JPG 模式要求无 alpha）。
            rgba = oriented.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb_image = Image.alpha_composite(background, rgba).convert("RGB")
        else:
            rgb_image = oriented.convert("RGB")
        return np.asarray(rgb_image, dtype=np.uint8)


def read_image_rgb_from_bytes(image_bytes: bytes) -> np.ndarray:
    """从内存字节读图（供上传接口用，不落盘）：EXIF 校正 + RGBA 白底合成。

    与 read_image_rgb 逻辑一致，区别仅在于输入是 bytes 而非路径，全程内存操作。
    """
    import io

    with Image.open(io.BytesIO(image_bytes)) as pil_image:
        oriented = ImageOps.exif_transpose(pil_image)
        if oriented.mode in ("RGBA", "LA") or (
            oriented.mode == "P" and "transparency" in oriented.info
        ):
            rgba = oriented.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb_image = Image.alpha_composite(background, rgba).convert("RGB")
        else:
            rgb_image = oriented.convert("RGB")
        return np.asarray(rgb_image, dtype=np.uint8)


def make_mask(
    image_size: Tuple[int, int],
    regions: List[dict],
    coord_mode: str,
) -> np.ndarray:
    """按框选区域生成修复掩码（255=修复区，0=保留）。

    参数:
        image_size: (width, height) 图片尺寸。
        regions: 框列表，每项 {"x","y","w","h"}。
        coord_mode: "normalized"（0~1，适合不同尺寸批量）或 "absolute"（绝对像素）。
    返回:
        HxW uint8 掩码。
    """
    width, height = image_size
    mask = np.zeros((height, width), dtype=np.uint8)
    for region in regions:
        x = float(region.get("x", 0))
        y = float(region.get("y", 0))
        w = float(region.get("w", 0))
        h = float(region.get("h", 0))
        if coord_mode == "normalized":
            x, w = x * width, w * width
            y, h = y * height, h * height
        # 越界裁剪到图像范围内。
        left = max(0, min(width, int(round(x))))
        top = max(0, min(height, int(round(y))))
        right = max(0, min(width, int(round(x + w))))
        bottom = max(0, min(height, int(round(y + h))))
        if right > left and bottom > top:
            mask[top:bottom, left:right] = 255
    return mask


def crop_with_context(
    image_rgb: np.ndarray,
    mask: np.ndarray,
    padding: int = const.CONTEXT_PADDING,
) -> Tuple[np.ndarray, np.ndarray, Tuple[int, int, int, int]]:
    """Crop 策略：取「所有掩码框并集 + 外侧 padding 上下文」的矩形。

    框内保持原分辨率，不送整图，避免大图被无谓降质。
    返回:
        (裁剪图, 裁剪掩码, (left, top, right, bottom))，坐标为原图绝对像素。
    """
    image_height, image_width = image_rgb.shape[:2]
    active_rows, active_cols = np.where(mask > 0)
    if active_rows.size == 0:
        # 无有效水印区：返回整图（罕见，前端不应出现）。
        return image_rgb, mask, (0, 0, image_width, image_height)
    left = max(0, int(active_cols.min()) - padding)
    top = max(0, int(active_rows.min()) - padding)
    right = min(image_width, int(active_cols.max()) + 1 + padding)
    bottom = min(image_height, int(active_rows.max()) + 1 + padding)
    return (
        image_rgb[top:bottom, left:right].copy(),
        mask[top:bottom, left:right].copy(),
        (left, top, right, bottom),
    )


def downscale_if_needed(
    crop_rgb: np.ndarray,
    crop_mask: np.ndarray,
    resize_limit: int = const.RESIZE_LIMIT,
) -> Tuple[np.ndarray, np.ndarray, float]:
    """大图保护 + LaMa 尺寸对齐。

    LaMa 内部做 8 倍下采样，输入宽高必须能被 8 整除，否则报
    "size of tensor a must match tensor b" 崩溃。因此无论是否触发大图缩小，
    都把裁剪区宽高向上对齐到最近的 8 的倍数；若超过 resize_limit 才先缩小。
    返回实际缩放比例（对齐后宽度 / 原宽度），由 paste_back 放大回原尺寸。
    """
    import math

    crop_height, crop_width = crop_rgb.shape[:2]
    longest = max(crop_height, crop_width)
    # 超过阈值才缩小；否则 scale=1。
    base_scale = resize_limit / float(longest) if longest > resize_limit else 1.0
    new_width = max(8, int(round(crop_width * base_scale)))
    new_height = max(8, int(round(crop_height * base_scale)))
    # 向上对齐到 8 的倍数（LaMa 硬约束）。
    new_width = int(math.ceil(new_width / 8.0) * 8)
    new_height = int(math.ceil(new_height / 8.0) * 8)
    if new_width == crop_width and new_height == crop_height:
        return crop_rgb, crop_mask, 1.0
    # 图用面积插值（缩小时抗锯齿），掩码用最近邻（避免 0/1 被插值成中间值）。
    interpolation = cv2.INTER_AREA if new_width < crop_width else cv2.INTER_LINEAR
    resized_rgb = cv2.resize(crop_rgb, (new_width, new_height), interpolation=interpolation)
    resized_mask = cv2.resize(crop_mask, (new_width, new_height), interpolation=cv2.INTER_NEAREST)
    real_scale = new_width / float(crop_width)
    return resized_rgb, resized_mask, real_scale


def paste_back(
    full_rgb: np.ndarray,
    result_crop: np.ndarray,
    crop_mask: np.ndarray,
    box: Tuple[int, int, int, int],
    scale: float,
) -> np.ndarray:
    """把修复结果贴回原图，且只覆盖掩码区。

    参数:
        full_rgb: 原图 HxWx3。
        result_crop: 模型输出的裁剪区（可能是缩小后的尺寸）。
        crop_mask: 缩小后的掩码（与 result_crop 同尺寸）。
        box: (left, top, right, bottom) 裁剪区在原图的绝对坐标。
        scale: downscale_if_needed 返回的缩放比例；<1 时结果需放大回裁剪区原尺寸。
    """
    left, top, right, bottom = box
    crop_height, crop_width = bottom - top, right - left
    result_rgb = full_rgb.copy()
    region = result_rgb[top:bottom, left:right]
    # crop_mask 是原始裁剪区尺寸，直接用作替换判定，框外像素逐字节不变。
    # 只有模型输出图因对齐/缩放尺寸不同，需 resize 回裁剪区原尺寸。
    if result_crop.shape[:2] != (crop_height, crop_width):
        result_crop = cv2.resize(result_crop, (crop_width, crop_height), interpolation=cv2.INTER_LINEAR)
    replace = crop_mask > 127
    region[replace] = result_crop[replace]
    result_rgb[top:bottom, left:right] = region
    return result_rgb


def encode_image(
    image_rgb: np.ndarray,
    output_format: str,
    jpg_quality: int = const.JPG_QUALITY_DEFAULT,
) -> Tuple[bytes, str]:
    """把 RGB 数组编码为图片字节。

    JPG/JPEG：RGB 输入（透明已在读图阶段白底合成）；质量可配 70~95。
    PNG：无损。WEBP：quality 95。
    返回:
        (编码字节, 实际扩展名)。
    """
    fmt = output_format.upper()
    if fmt == "JPEG":
        fmt = "JPG"
    if fmt not in const.ALLOWED_OUTPUT_FORMAT:
        raise ValueError(f"不支持的输出格式: {output_format}")
    pil_image = Image.fromarray(image_rgb, mode="RGB")
    import io

    buffer = io.BytesIO()
    if fmt == "JPG":
        quality = max(const.JPG_QUALITY_MIN, min(const.JPG_QUALITY_MAX, int(jpg_quality)))
        pil_image.save(buffer, format="JPEG", quality=quality, subsampling=0)
        extension = ".jpg"
    elif fmt == "PNG":
        pil_image.save(buffer, format="PNG", optimize=True)
        extension = ".png"
    else:  # WEBP
        pil_image.save(buffer, format="WEBP", quality=const.WEBP_QUALITY)
        extension = ".webp"
    return buffer.getvalue(), extension


def detect_cpu_threads() -> int:
    """探测真实 CPU 配额（兼容 cgroup v1/v2），线程数封顶 8。

    可用环境变量 LAMA_THREADS 强制指定。探测不到配额时用 os.cpu_count()。
    """
    forced = os.environ.get("LAMA_THREADS", "").strip()
    if forced:
        try:
            value = int(forced)
            if value > 0:
                return min(value, const.MAX_THREADS)
        except ValueError:
            pass

    quota_cores = None
    # cgroup v2：/sys/fs/cgroup/cpu.max 形如 "200000 100000"。
    try:
        cpu_max_path = Path("/sys/fs/cgroup/cpu.max")
        if cpu_max_path.is_file():
            parts = cpu_max_path.read_text(encoding="utf-8").strip().split()
            if len(parts) == 2 and parts[0] != "max":
                quota, period = int(parts[0]), int(parts[1])
                if quota > 0 and period > 0:
                    quota_cores = quota / float(period)
    except (OSError, ValueError):
        pass
    # cgroup v1：cpu.cfs_quota_us / cpu.cfs_period_us。
    if quota_cores is None:
        try:
            quota_path = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
            period_path = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
            if quota_path.is_file() and period_path.is_file():
                quota = int(quota_path.read_text(encoding="utf-8").strip())
                period = int(period_path.read_text(encoding="utf-8").strip())
                if quota > 0 and period > 0:
                    quota_cores = quota / float(period)
        except (OSError, ValueError):
            pass
    if quota_cores is None:
        quota_cores = float(os.cpu_count() or 4)
    return max(1, min(int(round(quota_cores)), const.MAX_THREADS))
