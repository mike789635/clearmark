"""ClearMark 全局配置中心。

所有精确数值（版本档位、额度、推理阈值、路径、开关）集中于此，
便于审计，避免散落在业务代码里。密钥相关见 license_manager.py（仅后端）。
"""
from __future__ import annotations

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent          # lama_core/ 目录
PROJECT_DIR = BASE_DIR.parent                        # 工程根目录 ClearMark/
MODEL_DIR = Path(os.environ.get("LAMA_MODEL_DIR", str(PROJECT_DIR / "models")))
MODEL_FILENAME = "big-lama.pt"
MODEL_PATH = Path(os.environ.get("LAMA_MODEL_PATH", str(MODEL_DIR / MODEL_FILENAME)))
TEMP_DIR = Path(os.environ.get("CLEARMARK_TEMP", str(PROJECT_DIR / "tmp")))
OUTPUT_DIR = Path(os.environ.get("CLEARMARK_OUTPUT", str(PROJECT_DIR / "outputs")))

for _directory in (MODEL_DIR, TEMP_DIR, OUTPUT_DIR):
    _directory.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# 推理内核阈值
# ---------------------------------------------------------------------------
# Crop 策略：水印框外侧上下文像素。只把「框 + 该上下文」送进模型。
CONTEXT_PADDING = 96
# 待修复区域（框 + 上下文）长边超过此值才先缩小，处理完放大回原尺寸、只替换掩码区。
RESIZE_LIMIT = int(os.environ.get("LAMA_RESIZE_LIMIT", "2000"))
# CPU 线程数封顶；可用 LAMA_THREADS 强制指定。
MAX_THREADS = 8
# 模型输出为 0~1 浮点图，写回时还原到 0~255。
MODEL_OUT_MIN = 0.0
MODEL_OUT_MAX = 1.0

# ---------------------------------------------------------------------------
# 图片 I/O
# ---------------------------------------------------------------------------
ALLOWED_INPUT_EXT = {".jpg", ".jpeg", ".png", ".webp"}
# AUTO：导出格式跟随原图（格式不变）。放在白名单内以便接口层统一放行。
ALLOWED_OUTPUT_FORMAT = {"JPG", "JPEG", "PNG", "WEBP", "AUTO"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 单图上限 10MB
JPG_QUALITY_DEFAULT = 85
JPG_QUALITY_MIN = 70
JPG_QUALITY_MAX = 95
WEBP_QUALITY = 95
# 缓存 / 临时文件保留时长（秒），默认 2 小时。
CACHE_TTL_SECONDS = int(os.environ.get("CLEARMARK_CACHE_TTL", str(2 * 3600)))

# ---------------------------------------------------------------------------
# 服务监听（安全红线：默认 127.0.0.1，不裸奔 0.0.0.0）
# ---------------------------------------------------------------------------
LISTEN_HOST = os.environ.get("CLEARMARK_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("CLEARMARK_PORT", "8000"))

# ---------------------------------------------------------------------------
# 版本档位配置中心（提示词第五节，精确数值）
# ---------------------------------------------------------------------------
PLAN_FREE = "free"
PLAN_BASIC = "basic"
PLAN_PREMIUM = "premium"
VALID_PLANS = (PLAN_FREE, PLAN_BASIC, PLAN_PREMIUM)

PLAN_LIMITS = {
    PLAN_FREE: {
        "batch_max": 10,
        "monthly_quota": 30,          # 自然月，跨月清零；None 表示无限
        "formats": {"JPG", "JPEG"},
        "folder_writeback": False,
        "advanced_model": False,
        "auto_detect": False,
        "multi_region": False,
        "multi_thread": False,
        "price": "¥0",
    },
    PLAN_BASIC: {
        "batch_max": 50,
        "monthly_quota": None,
        "formats": {"JPG", "JPEG", "PNG", "WEBP"},
        "folder_writeback": True,
        "advanced_model": False,
        "auto_detect": False,
        "multi_region": False,
        "multi_thread": False,
        "price": "¥159 买断 / ¥39 年",
    },
    PLAN_PREMIUM: {
        "batch_max": 100,
        "monthly_quota": None,
        "formats": {"JPG", "JPEG", "PNG", "WEBP"},
        "folder_writeback": True,
        "advanced_model": True,
        "auto_detect": True,
        "multi_region": True,
        "multi_thread": True,
        "price": "¥299 买断 / ¥99 年",
    },
}

# ---------------------------------------------------------------------------
# 授权模式开关（二选一，交付前确认）
# ---------------------------------------------------------------------------
# True = 纯离线签名码验签；False = 云端 Worker 核销。
OFFLINE_LICENSE_MODE = os.environ.get("OFFLINE_LICENSE_MODE", "0") == "1"
# 云端授权服务地址（正式发布时用环境变量覆盖，不留占位值）。
LICENSE_CLOUD_URL = os.environ.get("LICENSE_CLOUD_URL", "").rstrip("/")
# 离线宽限期（天）：断网期间付费功能正常使用，超过则回退免费版。
OFFLINE_GRACE_DAYS = 14
# 时钟回拨容差（秒）：当前时间早于 last_seen 且超出该值，以 last_seen 为基准推进。
CLOCK_ROLLBACK_TOLERANCE = 2 * 3600
# 解绑冷却（天）。
UNBIND_COOLDOWN_DAYS = 30

# ---------------------------------------------------------------------------
# 调试开关 —— 正式分发包前必须全部关闭！
# 【正式包务必确认：TEST_LOCAL_ONLY=False 且 TEST_FORCE_VERSION=None】
# ---------------------------------------------------------------------------
TEST_LOCAL_ONLY = os.environ.get("TEST_LOCAL_ONLY", "0") == "1"
TEST_FORCE_VERSION = os.environ.get("TEST_FORCE_VERSION", "") or None  # free/basic/premium
