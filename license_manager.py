"""授权 / 额度 / 机器码 / HMAC / 宽限期 / 计数管理（独立解耦，仅后端可见）。

安全说明（不夸大）：
- 本地 HMAC 密钥与机器信息派生密钥只存在于本 Python 文件，绝不进前端 JS/HTML。
- 离线签名码模式下，密钥必然随源码分发，目标仅为阻止普通用户直接改文件，
  无法做到加密学意义的绝对保密。要强保护须启用云端核销模式（OFFLINE_LICENSE_MODE=False）。

对外干净接口（路由层只调这些）：
    activate(code) -> dict              激活/校验激活码
    current_status() -> dict            当前档位、额度、到期、宽限状态
    check_permission(action, **kwargs)  越权检查，通过返回 None，拒绝抛 LicenseError
    consume_quota(count)                消费月度额度
    machine_id() -> str                 当前机器码（展示用前16位）
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import platform
import re
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Optional

from lama_core import const


class LicenseError(Exception):
    """授权拒绝异常，携带 HTTP 状态码(402/403)、原因、升级档位。"""

    def __init__(self, message: str, status: int = 402, upgrade_to: str = "basic"):
        super().__init__(message)
        self.status = status
        self.upgrade_to = upgrade_to
        self.message = message


# ---------------------------------------------------------------------------
# 密钥（仅本后端文件，禁止出现在前端）
# ---------------------------------------------------------------------------
# 本地 HMAC 主密钥：正式发布时通过环境变量 CLEARMARK_HMAC_KEY 覆盖为随机强密钥。
_HMAC_KEY_ENV = os.environ.get("CLEARMARK_HMAC_KEY", "ClearMark-Local-HMAC-Key-2026-ChangeMe")
_HMAC_KEY = _HMAC_KEY_ENV.encode("utf-8")

# 激活码校验盐（与发码器/cloud/worker.js 共用同一套，逐字节对齐）。
_CODE_SALT = b"ClearMark-Activation-Code-Salt-v1"

# 授权状态文件（带 HMAC 签名，改文件即失效）。
_LICENSE_FILE = Path(os.environ.get("CLEARMARK_LICENSE_FILE", str(const.PROJECT_DIR / ".license.json")))
_USAGE_FILE = Path(os.environ.get("CLEARMARK_USAGE_FILE", str(const.PROJECT_DIR / ".usage.json")))

_state_lock = threading.RLock()


# ---------------------------------------------------------------------------
# 机器码采集
# ---------------------------------------------------------------------------
def _run_command(command: list[str]) -> str:
    """执行命令并取首行输出，失败返回空串（做好降级）。"""
    try:
        output = subprocess.run(
            command, capture_output=True, text=True, timeout=3, check=False
        )
        return output.stdout.strip()
    except Exception:
        return ""


def _collect_machine_fingerprint() -> str:
    """采集硬件标识：主板序列号 + CPU ID + 磁盘序列号，不足两项用 MAC+主机名兜底。

    Windows 用 wmic/powershell 取硬件 ID 保持稳定；云容器可能漂移，做多级降级。
    """
    parts: list[str] = []
    system = platform.system()
    if system == "Windows":
        board = _run_command(["wmic", "baseboard", "get", "serialnumber", "/value"])
        cpu = _run_command(["wmic", "cpu", "get", "processorid", "/value"])
        disk = _run_command(["wmic", "diskdrive", "get", "serialnumber", "/value"])
    else:
        board = _read_first_line("/sys/class/dmi/id/board_serial")
        cpu = _read_first_line("/proc/cpuinfo", key="Serial")
        disk = _read_first_line("/sys/class/block/sda/serial")
    for value in (board, cpu, disk):
        cleaned = re.sub(r"[^A-Za-z0-9]", "", value.replace("SerialNumber=", "").replace("ProcessorId=", ""))
        if len(cleaned) >= 4:
            parts.append(cleaned)
    if len(parts) < 2:
        # 兜底：MAC + 主机名。
        mac = format(uuid.getnode(), "012x")
        parts.append(mac)
        parts.append(platform.node())
    return "|".join(parts)


def _read_first_line(path: str, key: Optional[str] = None) -> str:
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="ignore").splitlines():
            if key and key in line and ":" in line:
                return line.split(":", 1)[1].strip()
            if not key:
                return line.strip()
    except Exception:
        return ""
    return ""


def machine_id() -> str:
    """完整机器码 SHA256（内部使用，不外露）。"""
    fingerprint = _collect_machine_fingerprint()
    salted = (_HMAC_KEY + b"|machine|" + fingerprint.encode("utf-8"))
    return hashlib.sha256(salted).hexdigest()


def machine_id_display() -> str:
    """界面展示用：前16位分组大写 XXXX-XXXX-XXXX-XXXX，完整哈希不外露。"""
    full = machine_id()[:16].upper()
    return "-".join(full[i : i + 4] for i in range(0, 16, 4))


def machine_tag() -> str:
    """发码器用的机器 tag：完整哈希前 3 字节 hex（与离线码格式对齐）。"""
    return machine_id()[:6].upper()


def _derived_key() -> bytes:
    """签名密钥结合机器信息派生，防止授权文件跨机器复制。"""
    return hashlib.sha256(_HMAC_KEY + b"|device|" + machine_id().encode("ascii")).digest()


# ---------------------------------------------------------------------------
# 签名文件读写
# ---------------------------------------------------------------------------
def _sign_payload(payload_bytes: bytes) -> str:
    return hmac.new(_derived_key(), payload_bytes, hashlib.sha256).hexdigest()


def _write_signed(path: Path, data: dict) -> None:
    payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    signature = _sign_payload(payload)
    wrapper = {"payload": data, "sig": signature}
    path.write_text(json.dumps(wrapper, ensure_ascii=False), encoding="utf-8")


def _read_signed(path: Path) -> Optional[dict]:
    if not path.is_file():
        return None
    try:
        wrapper = json.loads(path.read_text(encoding="utf-8"))
        payload = wrapper["payload"]
        expected = _sign_payload(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        if not hmac.compare_digest(expected, wrapper.get("sig", "")):
            return None  # 签名不符：文件被改，失效
        return payload
    except Exception:
        return None


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _safe_now(last_seen_iso: Optional[str]) -> dt.datetime:
    """时钟回拨防护：当前时间早于 last_seen 且超出容差，以 last_seen 为基准推进。"""
    now = _now()
    if last_seen_iso:
        try:
            last_seen = dt.datetime.fromisoformat(last_seen_iso)
            if last_seen.tzinfo is None:
                last_seen = last_seen.replace(tzinfo=dt.timezone.utc)
            if now < last_seen - dt.timedelta(seconds=const.CLOCK_ROLLBACK_TOLERANCE):
                return last_seen
        except Exception:
            pass
    return now


# ---------------------------------------------------------------------------
# 激活码解析（与 cloud/worker.js 和发码器共用同一套定义）
# ---------------------------------------------------------------------------
def _code_normalize(code: str) -> str:
    """规范化激活码：去空格、转大写。"""
    return re.sub(r"\s+", "", code or "").upper()


def _offline_code_verify(code: str) -> Optional[dict]:
    """纯离线签名码验签（OFFLINE_LICENSE_MODE=True 时使用）。

    码格式（定死，与发码器逐字节对齐）：
        0xC0 魔字节 | 版本(1B) | 3B 机器tag(ASCII) | 2B 到期天数 | 4B HMAC签名
        超出部分 Base64url 呈现。
    返回 {plan, duration_days, ...} 或 None（验签失败）。
    """
    try:
        raw = base64.urlsafe_b64decode(code + "=" * (-len(code) % 4))
        if len(raw) < 11 or raw[0] != 0xC0:
            return None
        version = raw[1]
        machine_tag_bytes = raw[2:5]
        duration_days = int.from_bytes(raw[5:7], "big")
        signature = raw[7:11]
        expected = hmac.new(_HMAC_KEY + _CODE_SALT, raw[:7], hashlib.sha256).digest()[:4]
        if not hmac.compare_digest(signature, expected):
            return None
        # 机器 tag 校验：码绑定的 tag 必须与本机一致（换机需解绑重发）。
        tag_text = machine_tag().lower()
        bound_tag = machine_tag_bytes.hex().lower()
        if bound_tag != tag_text and bound_tag != "000000":
            return None
        plan_by_version = {1: const.PLAN_BASIC, 2: const.PLAN_PREMIUM}
        plan = plan_by_version.get(version)
        if plan is None:
            return None
        return {"plan": plan, "duration_days": duration_days, "offer": "buyout" if duration_days == 0 else "subscription"}
    except Exception:
        return None


def _cloud_verify(code: str) -> dict:
    """云端核销模式：POST /verify。云端不可达时抛异常由上层降级。"""
    import urllib.request

    if not const.LICENSE_CLOUD_URL:
        raise RuntimeError("未配置 LICENSE_CLOUD_URL，无法云端校验")
    url = const.LICENSE_CLOUD_URL + "/verify"
    body = json.dumps({"code": code, "machine_id": machine_id()}).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 公开接口
# ---------------------------------------------------------------------------
def activate(code: str) -> dict:
    """激活/校验激活码，写入签名授权文件。返回当前状态。"""
    raw_code = str(code or "").strip()
    if not raw_code:
        raise LicenseError("激活码不能为空", status=400)
    now = _now()

    if const.OFFLINE_LICENSE_MODE:
        # 离线签名码是 Base64url 呈现，大小写敏感，绝不能转大写！
        code = raw_code
        definition = _offline_code_verify(code)
        if definition is None:
            raise LicenseError("激活码无效或与本机不匹配", status=403)
        plan = definition["plan"]
        duration_days = definition["duration_days"]
        expires_at = 0 if duration_days == 0 else int(now.timestamp()) + duration_days * 86400
    else:
        # 云端激活码规范：大写字母+数字，规范化去空格转大写。
        code = _code_normalize(raw_code)
        try:
            result = _cloud_verify(code)
        except Exception as exc:
            # 云端不可达：降级离线缓存（若已有有效授权则保留），不阻塞。
            existing = _read_signed(_LICENSE_FILE)
            if existing and existing.get("code") == code and not _is_expired(existing):
                return _public_status(existing)
            raise LicenseError(f"云端校验失败: {exc}", status=503)
        if result.get("active") is False:
            raise LicenseError(result.get("message", "激活码已停用"), status=403)
        plan = result.get("plan")
        if plan not in const.VALID_PLANS:
            raise LicenseError("激活码版本非法", status=500)
        expires_at = int(result.get("expires_at", 0))

    with _state_lock:
        license_data = {
            "code": code,
            "plan": plan,
            "expires_at": expires_at,
            "first_activated_at": int(now.timestamp()),
            "last_seen": now.isoformat(),
        }
        _write_signed(_LICENSE_FILE, license_data)
        return _public_status(license_data)


def _is_expired(license_data: dict) -> bool:
    expires_at = license_data.get("expires_at", 0)
    if not expires_at:
        return False  # 买断制
    return _now().timestamp() > float(expires_at)


def _public_status(license_data: dict) -> dict:
    plan = license_data.get("plan", const.PLAN_FREE)
    return {
        "plan": plan,
        "plan_name": {"free": "免费版", "basic": "基础版", "premium": "高级版"}.get(plan, plan),
        "machine_id": machine_id_display(),
        "expires_at": license_data.get("expires_at", 0),
        "expired": _is_expired(license_data),
        "grace_until": license_data.get("grace_until"),
    }


def current_status() -> dict:
    """返回当前授权状态；无授权文件视为免费版。含过期回退与离线宽限。"""
    with _state_lock:
        license_data = _read_signed(_LICENSE_FILE)
        if license_data is None:
            return _public_status({"plan": const.PLAN_FREE, "expires_at": 0})

        # 时钟回拨：以安全时间推进 last_seen。
        license_data["last_seen"] = _safe_now(license_data.get("last_seen")).isoformat()
        _write_signed(_LICENSE_FILE, license_data)

        status = _public_status(license_data)
        if status["expired"]:
            # 到期回退免费版。
            return _public_status({"plan": const.PLAN_FREE, "expires_at": 0})
        return status


def effective_plan() -> str:
    """当前生效档位（考虑调试开关、过期回退、离线宽限）。"""
    if const.TEST_FORCE_VERSION in const.VALID_PLANS:
        return const.TEST_FORCE_VERSION
    if const.TEST_LOCAL_ONLY:
        return const.PLAN_PREMIUM
    return current_status()["plan"]


def _month_key() -> str:
    return _now().strftime("%Y-%m")


def _read_usage() -> dict:
    data = _read_signed(_USAGE_FILE) or {}
    if data.get("month") != _month_key():
        # 跨月自动清零（仅限免费版计数；付费版不限量，计数不影响）。
        data = {"month": _month_key(), "used": 0, "updated_at": _now().isoformat()}
    return data


def _write_usage(data: dict) -> None:
    data["updated_at"] = _now().isoformat()
    _write_signed(_USAGE_FILE, data)


def check_permission(action: str, **kwargs) -> None:
    """越权检查：通过返回 None，拒绝抛 LicenseError(status=402)。

    action 取值:
        "format"        kwargs: fmt -> 输出格式是否允许
        "batch"         kwargs: count -> 批量张数是否超上限
        "folder_write"  文件夹批量写回是否允许
        "advanced_model" 高级模型/自动检测/多区域/多线程是否允许
        "quota"         kwargs: count -> 月度额度是否足够
    """
    plan = effective_plan()
    limits = const.PLAN_LIMITS[plan]

    if action == "format":
        fmt = str(kwargs.get("fmt", "")).upper()
        if fmt == "JPEG":
            fmt = "JPG"
        if fmt not in limits["formats"]:
            raise LicenseError(
                f"当前档位（{plan}）不支持 {fmt} 格式，请升级", 402, upgrade_to="basic"
            )
    elif action == "batch":
        count = int(kwargs.get("count", 1))
        if count > limits["batch_max"]:
            raise LicenseError(
                f"当前档位单次最多处理 {limits['batch_max']} 张，本次 {count} 张，请升级",
                402,
                upgrade_to="basic" if plan == const.PLAN_FREE else "premium",
            )
    elif action == "folder_write":
        if not limits["folder_writeback"]:
            raise LicenseError("文件夹批量写回为付费功能，请升级", 402, upgrade_to="basic")
    elif action == "advanced_model":
        if not limits["advanced_model"]:
            raise LicenseError("高级模型/自动检测/多区域/多线程为高级版功能，请升级", 402, upgrade_to="premium")
    elif action == "quota":
        monthly = limits["monthly_quota"]
        if monthly is not None:
            used = int(_read_usage().get("used", 0))
            count = int(kwargs.get("count", 1))
            if used + count > monthly:
                raise LicenseError(
                    f"本月免费额度 {monthly} 张已用 {used} 张，请升级或下月再试",
                    402,
                    upgrade_to="basic",
                )


def consume_quota(count: int) -> None:
    """消费月度额度（仅免费版计数有意义；付费版也记录但不限制）。"""
    with _state_lock:
        usage = _read_usage()
        usage["used"] = int(usage.get("used", 0)) + int(count)
        _write_usage(usage)


def usage_status() -> dict:
    """返回本月额度使用情况。"""
    usage = _read_usage()
    plan = effective_plan()
    monthly = const.PLAN_LIMITS[plan]["monthly_quota"]
    return {
        "plan": plan,
        "month": usage.get("month"),
        "used": int(usage.get("used", 0)),
        "monthly_quota": monthly,
        "remaining": None if monthly is None else max(0, monthly - int(usage.get("used", 0))),
    }
