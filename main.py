"""ClearMark FastAPI 后端：健康检查、单图/批量/目录写回、授权接口。

安全红线（提示词第二节）：
- 默认监听 127.0.0.1。
- 路径穿越防护、后缀白名单、文件名特殊字符过滤。
- process_dir 校验路径与版本权限。
- 图片只在本机内存/临时目录处理，绝不外传。
"""
from __future__ import annotations

import io
import os
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from lama_core import const, helper, model_state, reload_model, inpaint
from lama_core import fidelity
import license_manager as lic

app = FastAPI(title="ClearMark", docs_url=None, redoc_url=None)

# ---------------------------------------------------------------------------
# 安全工具
# ---------------------------------------------------------------------------
def _safe_filename(name: str) -> str:
    """文件名特殊字符过滤：只保留字母数字、点、下划线、连字符、中文。"""
    import re

    cleaned = re.sub(r"[^\w.\-\u4e00-\u9fff]", "_", os.path.basename(name or "image"))
    cleaned = cleaned.strip("._") or "image"
    return cleaned[:120]


def _validate_extension(filename: str) -> str:
    """后缀白名单校验，返回小写后缀。"""
    suffix = Path(filename).suffix.lower()
    if suffix not in const.ALLOWED_INPUT_EXT:
        raise HTTPException(status_code=400, detail=f"不支持的图片格式: {suffix or '无后缀'}")
    return suffix


def _resolve_inside(base: Path, target: str) -> Path:
    """路径穿越防护：确保 target 解析后仍在 base 目录内。"""
    base_resolved = base.resolve()
    candidate = (base_resolved / target).resolve()
    if not str(candidate).startswith(str(base_resolved) + os.sep) and candidate != base_resolved:
        raise HTTPException(status_code=400, detail="非法路径：越界访问被拒绝")
    return candidate


def _parse_regions(regions_json: str) -> List[dict]:
    """解析框选区域 JSON。"""
    import json

    try:
        data = json.loads(regions_json or "[]")
        if not isinstance(data, list):
            raise ValueError("regions 必须是数组")
        return data
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"框选区域 JSON 非法: {exc}")


def _license_error_response(exc: lic.LicenseError) -> JSONResponse:
    """把授权拒绝转成统一 JSON（明确原因 + 升级档位 + HTTP 402）。"""
    return JSONResponse(
        status_code=exc.status,
        content={"error": exc.message, "upgrade_to": exc.upgrade_to, "status": exc.status},
    )


# ---------------------------------------------------------------------------
# 系统 / 授权
# ---------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {
        "ok": True,
        "service": "ClearMark",
        "version": "1.0.0",
        "model": model_state(),
        "license": lic.current_status(),
        "usage": lic.usage_status(),
        "offline_mode": const.OFFLINE_LICENSE_MODE,
    }


@app.post("/api/reload")
def reload_endpoint():
    try:
        return {"ok": True, "model": reload_model()}
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": f"模型重载失败: {exc}"})


@app.get("/api/license/status")
def license_status():
    return {"license": lic.current_status(), "usage": lic.usage_status(), "machine_id": lic.machine_id_display()}


@app.post("/api/license/activate")
def license_activate(code: str = Form(...)):
    try:
        return {"ok": True, "license": lic.activate(code)}
    except lic.LicenseError as exc:
        return _license_error_response(exc)
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})


# ---------------------------------------------------------------------------
# 核心推理
# ---------------------------------------------------------------------------
def _process_bytes(
    image_bytes: bytes,
    filename: str,
    regions: List[dict],
    coord_mode: str,
    output_format: str,
    jpg_quality: int,
) -> tuple[bytes, str]:
    """处理单张图片字节 -> (结果字节, 实际扩展名)。全程本地内存。"""
    _validate_extension(filename)
    # 单图大小校验。
    if len(image_bytes) > const.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="单图超过 10MB 上限")

    # 全程内存读图（EXIF 校正 + RGBA 白底合成），不落盘、不外传。
    # 先探测原图格式/画质画像，AUTO 模式下输出严格跟随原图，做到「进什么出什么」。
    source = fidelity.probe_source(image_bytes)
    rgb = helper.read_image_rgb_from_bytes(image_bytes)

    mask = helper.make_mask((rgb.shape[1], rgb.shape[0]), regions, coord_mode)
    if not mask.any():
        raise HTTPException(status_code=400, detail="框选区域为空或超出图片范围")
    result_rgb = inpaint(rgb, mask)

    # 画质保真编码：AUTO=跟随原图格式与原图 JPEG/WEBP 质量；显式格式时用滑块质量。
    explicit = output_format.upper() not in ("AUTO", "")
    ovr_q = jpg_quality if explicit else None
    return fidelity.encode_with_fidelity(result_rgb, source, output_format, ovr_q)


def _check_format_permission(output_format: str) -> None:
    """格式权限校验。

    AUTO（跟随原图）属于「保持原状」的默认行为，不做主动格式选择，直接放行；
    显式指定 JPG/PNG/WEBP 时才按套餐 formats 白名单校验。
    """
    if output_format.upper() in ("AUTO", ""):
        return
    lic.check_permission("format", fmt=output_format)


@app.post("/api/preview")
async def preview(
    file: UploadFile = File(...),
    regions: str = Form("[]"),
    coordMode: str = Form("normalized"),
    outputFormat: str = Form("AUTO"),
    jpgQuality: int = Form(const.JPG_QUALITY_DEFAULT),
):
    """单图「先看这一张效果」：返回修复结果图字节。

    参数名用驼峰，与前端 FormData 字段名严格一致（避免默认值静默生效）。
    """
    try:
        _check_format_permission(outputFormat)
    except lic.LicenseError as exc:
        return _license_error_response(exc)
    content = await file.read()
    region_list = _parse_regions(regions)
    try:
        result_bytes, extension = _process_bytes(
            content, file.filename or "image.png", region_list, coordMode, outputFormat, jpgQuality
        )
    except HTTPException:
        raise
    except Exception as exc:
        return JSONResponse(status_code=422, content={"error": f"图片处理失败: {exc}"})
    return Response(
        content=result_bytes,
        media_type=f"image/{'jpeg' if extension == '.jpg' else extension.lstrip('.')}",
        headers={"X-Result-Ext": extension},
    )


@app.post("/api/batch")
async def batch(
    files: List[UploadFile] = File(...),
    regions: str = Form("[]"),
    coordMode: str = Form("normalized"),
    outputFormat: str = Form("AUTO"),
    jpgQuality: int = Form(const.JPG_QUALITY_DEFAULT),
):
    """批量处理：实时逐张处理，失败单列不中断；结果打包 ZIP 扁平化返回。"""
    try:
        _check_format_permission(outputFormat)
        lic.check_permission("batch", count=len(files))
        lic.check_permission("quota", count=len(files))
    except lic.LicenseError as exc:
        return _license_error_response(exc)

    region_list = _parse_regions(regions)
    results: list[tuple[str, bytes]] = []       # (文件名, 字节)
    failures: list[dict] = []
    used_names: dict[str, int] = {}

    for upload in files:
        original = _safe_filename(upload.filename or "image")
        try:
            content = await upload.read()
            data, extension = _process_bytes(
                content, original, region_list, coordMode, outputFormat, jpgQuality
            )
            # 保留原始主名，改输出后缀；同名追加序号。
            stem = Path(original).stem
            final_name = stem + extension
            if final_name in used_names:
                used_names[final_name] += 1
                final_name = f"{stem}_{used_names[stem + extension]}{extension}"
            else:
                used_names[final_name] = 0
            results.append((final_name, data))
        except Exception as exc:
            failures.append({"filename": original, "reason": str(exc)})

    if results:
        lic.consume_quota(len(results))
    else:
        return JSONResponse(status_code=422, content={"error": "全部图片处理失败", "failures": failures})

    # ZIP 扁平化：解压直接是图片，无目录层级。
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in results:
            archive.writestr(name, data)
    zip_buffer.seek(0)
    return Response(
        content=zip_buffer.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="ClearMark-results.zip"',
            "X-Processed": str(len(results)),
            "X-Failed": str(len(failures)),
            "X-Failures": __import__("json").dumps(failures, ensure_ascii=False),
        },
    )


@app.post("/api/process_dir")
def process_dir(
    directory: str = Form(...),
    regions: str = Form("[]"),
    coordMode: str = Form("normalized"),
    outputFormat: str = Form("AUTO"),
    jpgQuality: int = Form(const.JPG_QUALITY_DEFAULT),
    mode: str = Form("skip"),
):
    """文件夹批量写回（付费）：扫描指定目录图片，结果写回同一目录。

    安全：路径必须在 CLEARMARK_OUTPUT 允许范围内 + 版本权限校验；不递归子目录。
    文件名 = 原名 + _去水印 + 原后缀；原图不覆盖；skip/overwrite 两种模式；
    自动跳过已生成的 _去水印 文件。
    """
    try:
        lic.check_permission("folder_write")
        _check_format_permission(outputFormat)
    except lic.LicenseError as exc:
        return _license_error_response(exc)
    if mode not in ("skip", "overwrite"):
        raise HTTPException(status_code=400, detail="mode 必须是 skip 或 overwrite")

    # 路径校验：只处理沙箱临时输出目录内的路径，杜绝任意目录读取。
    allowed_root = const.OUTPUT_DIR
    target = _resolve_inside(allowed_root, directory)
    if not target.is_dir():
        raise HTTPException(status_code=400, detail="目录不存在或越界")

    region_list = _parse_regions(regions)
    processed = 0
    failures: list[dict] = []
    for image_path in sorted(target.iterdir()):
        if not image_path.is_file() or image_path.suffix.lower() not in const.ALLOWED_INPUT_EXT:
            continue
        if "_去水印" in image_path.stem:
            continue  # 跳过已生成结果，避免二次处理
        try:
            image_bytes = image_path.read_bytes()
            # 用实际编码返回的扩展名构造文件名，杜绝「文件名后缀与实际格式错配」。
            data, real_ext = _process_bytes(
                image_bytes, image_path.name, region_list, coordMode, outputFormat, jpgQuality
            )
            output_name = f"{image_path.stem}_去水印{real_ext}"
            output_path = target / output_name
            if output_path.exists() and mode == "skip":
                continue
            output_path.write_bytes(data)
            processed += 1
        except Exception as exc:
            failures.append({"filename": image_path.name, "reason": str(exc)})
    if processed:
        lic.consume_quota(processed)
    return {"processed": processed, "failures": failures, "mode": mode}


# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------
@app.post("/api/cleanup")
def cleanup():
    """清理超过 TTL 的临时文件/缓存。"""
    removed = 0
    now = time.time()
    for directory in (const.TEMP_DIR, const.OUTPUT_DIR):
        for path in directory.rglob("*"):
            if path.is_file() and (now - path.stat().st_mtime) > const.CACHE_TTL_SECONDS:
                try:
                    path.unlink()
                    removed += 1
                except Exception:
                    pass
    return {"removed": removed, "ttl_seconds": const.CACHE_TTL_SECONDS}


# ---------------------------------------------------------------------------
# 静态前端（放在最后挂载，避免覆盖 API 路由）
# ---------------------------------------------------------------------------
STATIC_DIR = const.PROJECT_DIR / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(str(const.PROJECT_DIR / "index.html"))


@app.exception_handler(lic.LicenseError)
async def license_exception_handler(request: Request, exc: lic.LicenseError):
    return _license_error_response(exc)
