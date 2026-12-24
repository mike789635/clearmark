"""LaMa 模型加载与推理：懒加载 + 线程安全 + 失败缓存 + 多源兜底。

单图推理流程（全程本地内存）：
    RGB 图 + 掩码 -> Crop(框+上下文) -> 大图保护 -> 送模型 -> 贴回原图掩码区。
"""
from __future__ import annotations

import threading
from typing import Optional, Tuple

import numpy as np
import torch

from . import const, helper

# 模块级单例与状态
_model_instance: Optional[torch.jit.ScriptModule] = None
_load_lock = threading.Lock()
_infer_lock = threading.Lock()
_load_failed = False
_load_error_message = ""

# 模型多源兜底：ModelScope 优先、镜像次之、GitHub 直连兜底。
MODEL_SOURCES = [
    "https://www.modelscope.cn/models/seaair/big-lama/resolve/master/big-lama.pt",
    "https://hf-mirror.com/fashn-ai/LaMa/resolve/main/big-lama.pt",
    "https://github.com/Sanster/models/releases/download/add_big_lama/big-lama.pt",
]


def model_state() -> dict:
    """返回模型当前状态，供 /api/health 使用。"""
    return {
        "loaded": _model_instance is not None,
        "failed": _load_failed,
        "error": _load_error_message or None,
        "path": str(const.MODEL_PATH),
        "exists": const.MODEL_PATH.is_file(),
        "size_mb": round(const.MODEL_PATH.stat().st_size / 1048576, 1)
        if const.MODEL_PATH.is_file()
        else 0,
    }


def get_model() -> torch.jit.ScriptModule:
    """懒加载模型（线程安全）。加载失败缓存失败态，避免重复下载/重试。

    torch.jit.load 不联网 —— 模型文件缺失时抛错，由 app.py 启动器负责下载。
    这里不再尝试网络下载，红线要求推理服务本身纯本地。
    """
    global _model_instance, _load_failed, _load_error_message
    if _model_instance is not None:
        return _model_instance
    with _load_lock:
        if _model_instance is not None:
            return _model_instance
        if _load_failed:
            raise RuntimeError(f"模型加载失败（已缓存失败态，需 reload）: {_load_error_message}")
        if not const.MODEL_PATH.is_file():
            _load_failed = True
            _load_error_message = f"模型文件不存在: {const.MODEL_PATH}"
            raise FileNotFoundError(_load_error_message)
        try:
            threads = helper.detect_cpu_threads()
            torch.set_num_threads(threads)
            device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
            model = torch.jit.load(str(const.MODEL_PATH), map_location=device)
            model.eval()
            _model_instance = model
            return _model_instance
        except Exception as exc:  # 加载失败缓存，避免每张图都重试
            _load_failed = True
            _load_error_message = str(exc)
            raise


def reload_model() -> dict:
    """手动重载模型（/api/reload）：清除失败态与旧实例后重新加载。"""
    global _model_instance, _load_failed, _load_error_message
    with _load_lock:
        _model_instance = None
        _load_failed = False
        _load_error_message = ""
    return get_model_state_safely()


def get_model_state_safely() -> dict:
    try:
        return model_state()
    except Exception:
        return {"loaded": False}


def inpaint(image_rgb: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """对单张 RGB 图执行去水印推理（本地）。

    参数:
        image_rgb: HxWx3 uint8 RGB 图。
        mask: HxW uint8，255=修复区，0=保留。
    返回:
        HxWx3 uint8 RGB 结果图（只替换掩码区，其余像素保持原样）。

    注意: big-lama 的 forward 签名为 (image, mask)，输入 0~1 浮点；
    实测输出同样为 0~1，通道顺序 RGB 与输入一致。
    """
    model = get_model()
    # 1) Crop：只取框 + 外侧上下文，框内保持原分辨率。
    crop_rgb, crop_mask, box = helper.crop_with_context(image_rgb, mask)
    # 2) 大图保护：仅当裁剪区最长边超阈值才缩小。
    work_rgb, work_mask, scale = helper.downscale_if_needed(crop_rgb, crop_mask)
    work_height, work_width = work_rgb.shape[:2]

    # 3) 转 tensor：RGB -> CHW，归一化 0~1；mask 二值化 0/1。
    image_tensor = torch.from_numpy(work_rgb.transpose(2, 0, 1).astype(np.float32) / 255.0)
    mask_tensor = torch.from_numpy((work_mask > 127).astype(np.float32)[None, :, :])
    image_tensor = image_tensor.unsqueeze(0).contiguous()
    mask_tensor = mask_tensor.unsqueeze(0).contiguous()
    device = next(model.parameters()).device
    image_tensor = image_tensor.to(device)
    mask_tensor = mask_tensor.to(device)

    # 4) 推理（加锁避免并发抢占 CPU 线程）。
    with _infer_lock, torch.no_grad():
        output = model(image_tensor, mask_tensor)
        if isinstance(output, (list, tuple)):
            output = output[0]

    # 5) 结果 -> uint8 RGB。模型输出 0~1。
    result = output.clamp(0.0, 1.0)[0].cpu().numpy().transpose(1, 2, 0)
    result_rgb = np.clip(result * 255.0, 0, 255).astype(np.uint8)

    # 6) 贴回原图，只覆盖掩码区。
    #    用原始未缩放的 crop_mask 做替换判定，保证框外像素逐字节不变
    #    （若用缩放后又 resize 回来的掩码，边界会扩张 1px 污染框外）。
    return helper.paste_back(image_rgb, result_rgb, crop_mask, box, scale)
