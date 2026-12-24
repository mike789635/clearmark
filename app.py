"""ClearMark 清印 · Windows 免安装版启动器（首次联网安装 + 之后永久离线）。

职责：
  1. 首次运行：联网下载「AI 运行库(torch CPU)」+「AI 模型(big-lama.pt)」，
     落 D:/WatermarkData（无 D 盘落程序目录），断点续传 + 大小区间 + ZIP 结构双重校验，
     多源兜底。装完写标记，之后永久离线、秒开。
  2. 起本地 FastAPI 服务（127.0.0.1，端口 8000 顺延），就绪后自动开浏览器。
  3. 兼容「源码/已装依赖」模式：依赖齐全则跳过下载，便于调试与验证。

交付包很小（不含 torch 与模型，二者首次运行时才下载，合计约 300MB）。
全部日志写「安装日志.txt」，进度写 runtime/.progress 供原生安装窗口读取。

== 安全说明 ==
- 大文件默认落纯 ASCII 路径 D:/WatermarkData，避免中文路径导致 torch 加载失败。
- 图片全程本机内存处理，绝不外传；联网仅发生在首次安装下载阶段。
"""
from __future__ import annotations

import os
import socket
import ssl
import sys
import threading
import time
import webbrowser
import zipfile
from pathlib import Path

BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
# 冻结后 __file__ 在临时目录，真正可写的数据目录取 exe 所在目录。
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent

LOG_FILE = BASE_DIR / "安装日志.txt"
DONE_MARK = BASE_DIR / ".install_done"
PROGRESS_MARK = BASE_DIR / ".install_progress"
ERROR_MARK = BASE_DIR / ".install_error"


def _writable_base() -> Path:
    try:
        probe = BASE_DIR / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return BASE_DIR
    except Exception:
        return Path.home() / "ClearMark"


DATA_BASE = _writable_base()


def _download_dir() -> Path:
    """大文件下载目录：程序在 C 盘且有 D 盘时改用 D:/WatermarkData，避免占满系统盘。"""
    try:
        drive = os.path.splitdrive(str(DATA_BASE))[0].upper()
    except Exception:
        drive = ""
    if drive == "C:" and Path("D:/").exists():
        ascii_dir = Path("D:/WatermarkData")
        try:
            ascii_dir.mkdir(parents=True, exist_ok=True)
            return ascii_dir
        except Exception:
            return DATA_BASE / "WatermarkData"
    d = DATA_BASE / "WatermarkData"
    d.mkdir(parents=True, exist_ok=True)
    return d


DOWNLOAD_DIR = _download_dir()
SITE_PACKAGES = DOWNLOAD_DIR / "site-packages"
MODELS_DIR = DOWNLOAD_DIR / "models"

# torch 2.10 CPU 版 Windows wheel（PyTorch 官方 CPU 源，无 NVIDIA 依赖）。
TORCH_WHEEL = "torch-2.10.0%2Bcpu-cp311-cp311-win_amd64.whl"
# 官方 SHA256：来自 PyTorch 索引页 #sha256= 与 S3 x-amz-meta-checksum-sha256，两处一致。
TORCH_SHA256 = "17a09465bab2aab8f0f273410297133d8d8fb6dd84dccbd252ca4a4f3a111847"
TORCH_URLS = [
    f"https://download.pytorch.org/whl/cpu/{TORCH_WHEEL}",
    f"https://download-r2.pytorch.org/whl/cpu/{TORCH_WHEEL}",
]
TORCH_MIN, TORCH_MAX = 100 * 1024 * 1024, 180 * 1024 * 1024

# 单源探测超时：境内直连 GitHub 等死源时，5 秒内拿不到响应就跳过，不在这里耗 4×60s。
PROBE_TIMEOUT = 5

# big-lama 模型：ModelScope(国内快) 优先，hf-mirror 次之，GitHub 兜底。
MODEL_URLS = [
    "https://www.modelscope.cn/models/seaair/big-lama/resolve/master/big-lama.pt",
    "https://hf-mirror.com/fashn-ai/LaMa/resolve/main/big-lama.pt",
    "https://github.com/Sanster/models/releases/download/add_big_lama/big-lama.pt",
]
MODEL_MIN, MODEL_MAX = 190 * 1024 * 1024, 215 * 1024 * 1024


def log(message: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    # 控制台编码可能是 cp1252/gbk 等，print 中文会抛 UnicodeEncodeError 导致闪退。
    # 用 errors='replace' 容错，日志本身始终以 utf-8 落盘。
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except Exception:
        try:
            print(line.encode("utf-8", "replace").decode("utf-8", "replace"), flush=True)
        except Exception:
            pass
    try:
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        pass


def mark_progress(stage: str) -> None:
    try:
        PROGRESS_MARK.write_text(stage, encoding="utf-8")
    except Exception:
        pass
    log(f"进度：{stage}")


def _ssl_ctx(unverified: bool):
    ctx = ssl.create_default_context()
    if unverified:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _valid_zip_or_pass(path: Path, min_entries: int = 1) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return len(zf.namelist()) >= min_entries and zf.testzip() is None
    except Exception:
        return True  # 非 ZIP（如 .pt 纯数据）跳过，仅靠大小区间校验


def _remote_size(url: str, timeout: int = PROBE_TIMEOUT) -> int:
    """取远端文件总字节数（同时充当「这个源还活着吗」的探针）。

    用 `Range: bytes=0-0` 而不是 HEAD：部分 CDN/对象存储会拒绝 HEAD，但一定支持 Range；
    响应头 `Content-Range: bytes 0-0/197000000` 的末尾就是总大小。
    服务器不支持 Range 时退回 Content-Length（此时是 200 全量，也等于总大小）。
    """
    import urllib.request

    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-0"}
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx(False)) as resp:
        content_range = resp.headers.get("Content-Range") or ""
        if "/" in content_range:
            total = content_range.rsplit("/", 1)[1].strip()
            if total.isdigit():
                return int(total)
        length = resp.headers.get("Content-Length") or ""
        return int(length) if length.isdigit() else 0


def _sha256_of(path: Path) -> str:
    """分块算 SHA256（113MB wheel 约 0.3s，不整读进内存）。"""
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def download_file(
    url: str,
    target: Path,
    min_size: int,
    max_size: int,
    label: str,
    sha256: str = "",
) -> bool:
    """断点续传下载，三种状态分开处理，避免把好文件当坏文件删掉。

    1. 本地大小 == 远端大小：文件已完整，直接校验放行，绝不再发 Range
       （旧版会对完整文件发 `bytes=<total>-`，服务器回 416，重试 4 次后删掉文件）。
    2. 服务器忽略 Range 回 200：必须从头覆写。旧版按 append 写，会把整份数据
       接在半截文件后面，大小还可能落在校验区间内，静默产出损坏文件。
    3. 416：说明本地已覆盖整个远端，校验通过就收工，不删。
    """
    import urllib.error
    import urllib.request

    target.parent.mkdir(parents=True, exist_ok=True)

    def _local_size() -> int:
        try:
            return target.stat().st_size if target.is_file() else 0
        except OSError:
            return 0

    def _accept(size: int) -> bool:
        if not (min_size <= size <= max_size):
            return False
        if not _valid_zip_or_pass(target):
            return False
        if sha256:
            actual = _sha256_of(target)
            if actual.lower() != sha256.lower():
                log(f"{label}：SHA256 不匹配（期望 {sha256[:12]}…，实际 {actual[:12]}…）")
                return False
        return True

    def _drop() -> None:
        try:
            target.unlink()
        except OSError:
            pass

    # 探针同时决定「这个源要不要继续等」：5 秒拿不到响应就换源，不在这里耗 4×60s。
    try:
        remote = _remote_size(url)
    except urllib.error.HTTPError as exc:
        remote = 0
        log(f"{label}：探针返回 HTTP {exc.code}，服务器在线，继续尝试下载")
    except Exception as exc:
        log(f"{label}：{PROBE_TIMEOUT}s 内无响应，跳过此源（{exc}）")
        return False

    # 源本身就不对（大小不在预期区间）→ 清掉本地换下一个源，避免跨源拼接。
    if remote and not (min_size <= remote <= max_size):
        log(f"{label}：远端大小 {remote/1048576:.1f}MB 不在预期区间，跳过此源")
        _drop()
        return False

    for attempt in range(1, 5):
        local = _local_size()

        # ① 已完整：直接校验，不重下。
        if local and remote and local == remote:
            if _accept(local):
                log(f"✓ {label} 本地已完整（{local/1048576:.1f}MB），跳过下载")
                return True
            log(f"{label}：大小正确但内容校验失败，删除重下")
            _drop()
            local = 0

        # ② 比远端还大：必然损坏。
        if local and remote and local > remote:
            log(f"{label}：本地 {local/1048576:.1f}MB 大于远端，删除重下")
            _drop()
            local = 0

        resumed = bool(local)
        headers = {"User-Agent": "Mozilla/5.0"}
        if resumed:
            headers["Range"] = f"bytes={local}-"
            log(f"{label}：从第 {local/1048576:.1f}MB 续传")

        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60, context=_ssl_ctx(attempt >= 3)) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                # ③ 服务器没按 Range 回 206：旧数据作废，从头覆写。
                mode = "ab" if (resumed and status == 206) else "wb"
                if resumed and status != 206:
                    log(f"{label}：服务器不支持续传（HTTP {status}），从头下载")
                with target.open(mode) as handle:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        handle.write(chunk)
            size = _local_size()
            if not _accept(size):
                # 大小区间内但哈希/结构不符：源内容不可信，删掉并放弃此源（不再对本源重试）。
                if sha256 and min_size <= size <= max_size:
                    log(f"{label}：内容与官方 SHA256 不符，放弃此源")
                    _drop()
                    return False
                raise RuntimeError(f"校验失败（{size/1048576:.1f}MB）")
            log(f"✓ {label} 校验通过（{size/1048576:.1f}MB）")
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 416:
                # 本地已覆盖整个远端：校验通过就收工（这是「完整文件」的正常结局）。
                size = _local_size()
                if _accept(size):
                    log(f"✓ {label} 已完整（HTTP 416 校验通过，{size/1048576:.1f}MB）")
                    return True
                log(f"{label}：HTTP 416 且本地校验失败，删除重下")
                _drop()
                continue
            log(f"{label} 第{attempt}次失败：HTTP {exc.code}")
            if _local_size() > max_size:
                _drop()
            time.sleep(1)
        except Exception as exc:
            log(f"{label} 第{attempt}次失败：{exc}")
            # 只有明显超限才删；网络中断保留半截文件供续传。
            if _local_size() > max_size:
                _drop()
            time.sleep(1)

    # 四次都失败：保留已下载部分，下次启动能续传，不再无脑删。
    log(f"{label}：四次尝试均失败，已保留 {_local_size()/1048576:.1f}MB 供下次续传")
    return False


def _extract_wheel(wheel: Path, target: Path) -> bool:
    try:
        target.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(wheel) as zf:
            zf.extractall(target)
        log(f"✓ 运行库解压完成 -> {target}")
        return True
    except Exception as exc:
        log(f"运行库解压失败：{exc}")
        return False


def ensure_runtime() -> bool:
    """确保 torch 运行库就位：检测能否 import，否则下载 wheel 并解压。"""
    # 已能 import 则直接跳过（源码模式 / 已安装过）。
    try:
        import torch  # noqa: F401
        log(f"运行库已就绪（torch {torch.__version__}）")
        return True
    except ImportError:
        pass

    # 先把动态 site-packages 加入搜索路径（目录必须先存在，否则被缓存为 None）。
    SITE_PACKAGES.mkdir(parents=True, exist_ok=True)
    if str(SITE_PACKAGES) not in sys.path:
        sys.path.insert(0, str(SITE_PACKAGES))
    import importlib
    importlib.invalidate_caches()
    try:
        import torch  # noqa: F401
        log(f"运行库已就绪（D 盘缓存，torch {torch.__version__}）")
        return True
    except ImportError:
        pass

    # 下载 + 解压。
    mark_progress("正在下载 AI 运行库（约 100MB，首次需要几分钟）…")
    wheel = DOWNLOAD_DIR / TORCH_WHEEL.replace("%2B", "+")
    ok = False
    for url in TORCH_URLS:
        if download_file(url, wheel, TORCH_MIN, TORCH_MAX, "AI 运行库(torch)", TORCH_SHA256):
            ok = True
            break
    if not ok:
        log("✗ AI 运行库下载失败")
        return False
    mark_progress("正在解压 AI 运行库（请耐心等待）…")
    if not _extract_wheel(wheel, SITE_PACKAGES):
        return False
    importlib.invalidate_caches()
    try:
        import torch  # noqa: F401
        log(f"✓ AI 运行库安装完成（torch {torch.__version__}）")
        try:
            wheel.unlink()  # 装完删 wheel 省空间
        except Exception:
            pass
        return True
    except Exception as exc:
        log(f"✗ 运行库解压后仍无法加载：{exc}")
        return False


def configure_model_path() -> None:
    """把模型搜索路径指向真正存放 big-lama.pt 的目录（D 盘优先，源码目录兜底）。

    只在目标目录确实存在有效模型时才设置环境变量，避免把路径指向空目录
    导致「模型已下到源码目录却报不存在」。
    """
    d盘模型 = MODELS_DIR / "big-lama.pt"
    if d盘模型.is_file() and MODEL_MIN <= d盘模型.stat().st_size <= MODEL_MAX:
        os.environ["LAMA_MODEL_DIR"] = str(MODELS_DIR)
    # 否则沿用 lama_core.const 默认路径（BASE_DIR/models）。


def ensure_model() -> bool:
    """确保 big-lama.pt 就位（多源兜底 + 断点续传）。"""
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    model = MODELS_DIR / "big-lama.pt"
    if model.is_file() and MODEL_MIN <= model.stat().st_size <= MODEL_MAX:
        log(f"✓ 模型已就位（{model.stat().st_size/1048576:.0f}MB）")
        configure_model_path()
        sys.path.insert(0, str(BASE_DIR))
        return True

    # 让 lama_core.const 能找到 D 盘模型目录（不改源码，用环境变量）。
    os.environ["LAMA_MODEL_DIR"] = str(MODELS_DIR)
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    for url in MODEL_URLS:
        mark_progress("正在下载 AI 模型（约 197MB）…")
        if download_file(url, model, MODEL_MIN, MODEL_MAX, "AI 模型"):
            log("✓ AI 模型就位")
            return True
    log("✗ AI 模型下载失败")
    return False


def find_free_port(start: int = 8000) -> int:
    for port in range(start, start + 100):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


def _port_health(port: int, timeout: float = 1.0) -> bool:
    import urllib.request
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout)
        return True
    except Exception:
        return False


def run_server(port: int) -> None:
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=port, log_level="warning")


def main() -> None:
    # Windows 控制台默认非 UTF-8（cp1252/gbk），统一重配，避免中文 print 崩溃闪退。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    log("=" * 56)
    log("ClearMark 清印 启动器启动")
    try:
        # 单实例：8000 已是本服务则直接开浏览器。
        if _port_health(8000):
            log("检测到服务已在运行，直接打开浏览器")
            webbrowser.open("http://127.0.0.1:8000")
            return

        first_install = not DONE_MARK.exists()
        if first_install:
            mark_progress("正在准备首次安装（联网下载 AI 组件）…")
            if not ensure_runtime():
                ERROR_MARK.write_text("AI 运行库下载失败，请联网后重试", encoding="utf-8")
                mark_progress("安装失败：AI 运行库下载失败，请检查网络")
                return
            if not ensure_model():
                ERROR_MARK.write_text("AI 模型下载失败，请联网后重试", encoding="utf-8")
                mark_progress("安装失败：AI 模型下载失败，请检查网络")
                return
            DONE_MARK.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
            if ERROR_MARK.exists():
                ERROR_MARK.unlink()
            log("✓ 首次安装完成，之后可永久离线使用")
        else:
            log("已安装，跳过下载，直接启动")
            # 已安装但要确保 D 盘运行库/模型路径仍在搜索路径中。
            SITE_PACKAGES.mkdir(parents=True, exist_ok=True)
            if str(SITE_PACKAGES) not in sys.path:
                sys.path.insert(0, str(SITE_PACKAGES))
            configure_model_path()

        if BASE_DIR not in sys.path:
            sys.path.insert(0, str(BASE_DIR))

        port = find_free_port(8000)
        mark_progress(f"正在启动服务 127.0.0.1:{port}…")
        log(f"启动服务 127.0.0.1:{port}")
        threading.Thread(target=run_server, args=(port,), daemon=True).start()

        deadline = time.time() + 40
        ready = False
        while time.time() < deadline:
            if _port_health(port):
                ready = True
                break
            time.sleep(0.4)
        if ready:
            url = f"http://127.0.0.1:{port}"
            log(f"✓ 服务就绪，打开浏览器 {url}")
            try:
                PROGRESS_MARK.unlink()
            except Exception:
                pass
            webbrowser.open(url)
            while True:
                time.sleep(1)
        else:
            ERROR_MARK.write_text("服务启动超时", encoding="utf-8")
            mark_progress("启动失败：服务就绪超时，请查看安装日志.txt")
            log("✗ 服务启动超时")
    except Exception as exc:
        ERROR_MARK.write_text(str(exc), encoding="utf-8")
        mark_progress(f"启动异常：{exc}")
        log(f"✗ 启动异常：{exc}")
        import traceback
        log(traceback.format_exc())


if __name__ == "__main__":
    main()
