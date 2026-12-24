"""LaMa 推理适配层：常量、图像处理、模型加载与推理。

设计原则：
- 所有图片数据只在本机内存 / 本地临时目录处理，绝不联网。
- 模型懒加载 + 线程安全 + 失败缓存，避免重复下载。
- Crop 策略：只把「水印框 + 外侧上下文」送进模型，不送整图。
"""
from .const import (
    MODEL_PATH,
    MODEL_DIR,
    RESIZE_LIMIT,
    CONTEXT_PADDING,
    MAX_THREADS,
)
from .model import get_model, inpaint, reload_model, model_state

__all__ = [
    "MODEL_PATH",
    "MODEL_DIR",
    "RESIZE_LIMIT",
    "CONTEXT_PADDING",
    "MAX_THREADS",
    "get_model",
    "inpaint",
    "reload_model",
    "model_state",
]
