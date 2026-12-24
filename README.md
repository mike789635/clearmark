# ClearMark 清印

本地图片去水印小工具：在浏览器里框出水印位置，本地用 LaMa（big-lama）把背景补上。图片不出本机，CPU 就能跑，支持单张、批量、文件夹写回原目录。

> 现在不卖了，整份源码公开，随便拿去用、改、二开。许可证：MIT。

## 它能做什么

- 浏览器里拖图、框选水印区域 → 先看预览 → 批量处理
- 输出格式跟随原图（JPG→JPG、PNG→PNG、WEBP→WEBP），JPG 沿用原图量化表/质量，不二次劣化
- 单图预览 `/api/preview`、多图批量 `/api/batch`、整个文件夹写回 `/api/process_dir`
- 附带一套授权/额度/机器码/云端核销系统（`license_manager.py` + `cloud/worker.js`）—— 不打算卖可以直接绕过，见下方「授权」

## 目录结构

```
app.py                Windows 免安装版启动器（首次联网下载 torch/模型，之后离线；起服务、开浏览器）
main.py               FastAPI 后端：健康检查、预览、批量、目录写回、授权接口、静态前端
index.html            单页前端（框选、批量、输出设置、激活/档位）
license_manager.py    授权 / 额度 / 机器码 / HMAC / 离线宽限期 / 月度计数
lama_core/            LaMa 推理适配层
  const.py            全局配置中心（档位、额度、阈值、路径、开关）
  model.py            模型懒加载 + 线程安全 + 失败重试，inpaint()
  helper.py           读图 / 造 mask / 带上下文裁剪 / 缩放 / 贴回 / 编码
  fidelity.py         读取原图 JPEG 量化表，按原质量重编码
  __init__.py
cloud/                Cloudflare Worker：激活码、机器绑定、用量；wrangler 配置、管理脚本、出码器
static/               前端静态资源（tailwind.js 需自行获取，见下）
docs/使用说明.txt     面向用户的图文说明（Windows 免安装版）
scripts/              Windows 启停辅助脚本
```

## 源码直接跑（Windows / Linux / macOS 均可）

1. Python 3.10+。安装依赖（CPU 版 torch）：

   ```bash
   pip install fastapi uvicorn pillow numpy opencv-python
   pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
   ```

2. 下载模型 `big-lama.pt`（约 205 MB）放到 `models/`：

   - https://www.modelscope.cn/models/seaair/big-lama/resolve/master/big-lama.pt
   - https://hf-mirror.com/fashn-ai/LaMa/resolve/main/big-lama.pt
   - https://github.com/Sanster/models/releases/download/add_big_lama/big-lama.pt

   也可以直接 `python app.py`，它会自动去上面三个源下载（落 `D:/WatermarkData` 或程序目录）。

3. 启动：

   ```bash
   python app.py
   # 或：uvicorn main:app --host 127.0.0.1 --port 8000
   ```

4. 打开 http://127.0.0.1:8000

## 没随仓库分发的东西

- `runtime/`：Windows 嵌入式 Python（323 MB），自己装 Python 即可，不需要它
- `models/big-lama.pt`：205 MB，见上方三个下载源
- `static/tailwind.js`：Tailwind Play CDN 的浏览器构建（451 KB）。仓库里的 `index.html` 默认改为引用 `https://cdn.tailwindcss.com`；**要离线用**，把它下载到 `static/tailwind.js`，再把 index.html 第 10 行的 CDN 地址改回 `/static/tailwind.js`
- `图片去水印.exe`：只是个 39 KB 的引导壳（执行 `runtime\pythonw.exe app.py`），源码就是 `app.py`
- 测试素材 / outputs / 录屏：都是别人的商品图，不放

## 授权怎么绕

代码里有一套三档（free / basic / premium）授权系统，默认走云端核销（`cloud/worker.js`）。**现在不卖了，最省事的两种用法**：

- 环境变量 `TEST_FORCE_VERSION=premium` 启动（`lama_core/const.py` 里留的调试开关，直接满档）
- 或者改 `lama_core/const.py` 的 `PLAN_FREE` 额度 / `check_permission`

想把它当收费产品继续用也行：`cloud/部署说明.md` 写了 Cloudflare 免费层部署 Worker + KV 的完整步骤，`cloud/出码器.html` 是不联网生成离线签名码的页面，`cloud/manage-code.sh` 管激活码。

## 第三方

- LaMa（Large Mask Inpainting）— https://github.com/advimman/lama （Apache-2.0）；本仓库不含权重，`big-lama.pt` 取自社区公开镜像
- Tailwind CSS Play CDN — https://tailwindcss.com

## 声明

只处理你有权处理的图片。工具只做本地推理、不联网上传；水印位置由用户框选，脚本不做自动识别（除代码里预留的 `auto_detect` 开关，未实现）。
