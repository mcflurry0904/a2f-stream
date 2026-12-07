# a2f-stream

基于 **NVIDIA Audio2Face-3D** 的实时数字人面部驱动与音画同步推流服务。

本仓库按 [SPEC.md](SPEC.md) 的 5 个阶段推进，并严格遵守 [AGENT.md](AGENT.md) 的工程红线与分阶段评审纪律。

---

## 当前状态

| 阶段 | 内容 | 状态 |
|---|---|---|
| 阶段 1 | 架构设计、协议契约与接口定义 | ✅ 已通过评审 |
| 阶段 2 | 后端核心引擎 + Mock 闭环 + 单元测试 | ✅ 已通过评审 |
| 阶段 3 | 管线 1 闭环（`/workbench` + `/tv` + WebRTC 信令） | ✅ 已通过评审 |
| 阶段 4 | 管线 2 闭环（无头渲染 + 音画合流推流） | ✅ 已通过评审 |
| 阶段 5 | AutoDL 真实引擎封装 + 部署脚本 + Review 文档 | ✅ **已在 RTX 4090 D 实测通过** |

> 阶段 3 交付：`src/rtc/`（MediaChannel / Tracks / Relay / SignalingHub）、`/ws/rtc`、静态托管、`scripts/make_demo_glb.py` 与 `web/{workbench,tv,shared}`。
> 阶段 4 交付：`src/pipeline/`（`HeadlessBrowserRenderer` / `MockRenderer` / `HeadlessPipeline` / `WebRTCStreamPublisher`）、`web/headless/`、`/ws/audio` 的 `render_mode="headless"`、`tests/test_headless_pipeline.py`。
> 阶段 4 同时统一了两个前端的视觉风格（`web/shared/theme.css`，白底黑字极简），3D 舞台改为浅灰棚拍背景。
> 阶段 5 交付：`src/engine/real.py`（`RealA2FEngine` + `RealtimeA2FBackend` 适配器契约 + SM 架构 TensorRT 缓存命名）、`src/engine/adapters/`（TensorRT 10.16 真实后端 + ARKit-52 求解）、`scripts/build_a2f_trt.py`、`scripts/check_autodl_env.py`、`scripts/setup_autodl.sh`、`requirements-autodl.txt` 与完整的云端实测记录（[REVIEW_NOTES.md §13–§14](REVIEW_NOTES.md)）。
> NVIDIA Audio2Face-3D 的 SDK 调用按其分发方式由云端适配器提供，仓库不假设其 API（详见 §13）。

---

## 阶段 1 交付物

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — 目录树、双管线 Mermaid 时序图、`/tv` 共用机制、PTS 同步、reset 清队列方案、验收对照
- [docs/PROTOCOL.md](docs/PROTOCOL.md) — `/ws/audio`、`/ws/rtc`、HTTP 运维接口的字段级契约与错误码
- 接口定义：
  - [src/engine/base.py](src/engine/base.py) — `BaseA2FEngine`（ABC）
  - [src/pipeline/base.py](src/pipeline/base.py) — `BaseRenderer`、`BaseStreamPublisher`、`HeadlessMediaPipeline`
  - [src/core/session.py](src/core/session.py) — `SessionContext` / `SessionStats` / `SessionResetResult`
  - [src/rtc/base.py](src/rtc/base.py) — `MediaChannel` / `MediaBroadcaster` / 信令契约
  - [src/core/queues.py](src/core/queues.py) — 有界队列协议与 reset 规则
  - [src/schemas/protocol.py](src/schemas/protocol.py) — Pydantic 数据契约
- [configs/arkit.py](configs/arkit.py) — 标准 52 个 ARKit blendshape 名称（唯一事实来源）
- [configs/settings.py](configs/settings.py) + [.env.example](.env.example) — 全部配置项与默认值
- [REVIEW_NOTES.md](REVIEW_NOTES.md) — 架构权衡、自测结果、评审关注点

---

## 快速验证（本地，纯 CPU）

要求 Python 3.11+（当前在 Python 3.12.10 / Windows 验证）。

```powershell
# Windows PowerShell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt

# 1) 单元测试（阶段 2/3 验收项）
.venv\Scripts\python.exe -m pytest tests\unit\

# 2) 实时推流压测：自动拉起服务端，实测 TTFT / FPS / reset 延迟 / health / metrics
.venv\Scripts\python.exe tests\test_stream_client.py

# 3) WebRTC 闭环：真实 aiortc publisher/subscriber 验证中继与 /tv 订阅链路
.venv\Scripts\python.exe tests\test_rtc_loopback.py

# 4) 管线 2 端到端（默认使用 Playwright + Headless Chromium 真实渲染 .glb）
.venv\Scripts\python.exe -m playwright install chromium   # 首次需要下载 Chromium
.venv\Scripts\python.exe tests\test_headless_pipeline.py
#    无 Chromium 的机器可跑轻量渲染路径：
.venv\Scripts\python.exe tests\test_headless_pipeline.py --backend mock

# 5) 重新生成示例模型（52 ARKit morph targets）
.venv\Scripts\python.exe scripts\make_demo_glb.py

# 6) 架构与编码自检、严格类型检查
.venv\Scripts\python.exe scripts\check_phase1.py
.venv\Scripts\python.exe -m mypy

# 7) AutoDL 环境自检（纯 CPU 机器会打印 FAIL/WARN 但不会崩，可用于 CI 冒烟）
.venv\Scripts\python.exe scripts\check_autodl_env.py --allow-mock
```

```bash
# Linux / macOS
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest tests/unit/
python tests/test_stream_client.py
python tests/test_rtc_loopback.py
python tests/test_headless_pipeline.py
python scripts/check_phase1.py
mypy
```

手动启动服务（阶段 2/3 提供 `/health`、`/metrics`、`/ws/audio`、`/ws/rtc` 与两个前端页面）：

```powershell
.venv\Scripts\python.exe -m src.main
# 另开终端
curl.exe http://127.0.0.1:6006/health
curl.exe http://127.0.0.1:6006/metrics
```

---

## 管线 1 手动验收（阶段 3）

1. 启动服务后打开 <http://localhost:6006/workbench/>。
2. 左侧「服务器模型」默认选中 `arkit_demo.glb`，画布应立即显示头部模型，并提示 `mesh=1 · morph targets=52 · ARKit=52/52`。
   - 若换成本地 `.glb`，缺失 ARKit 权重时会显示黄色告警列表且页面不崩溃。
3. 点击「使用内置测试语音」（或上传 `.wav` / `.mp3`），状态显示 `4.00 s · 16 kHz mono s16`。
4. 填写频道号（如 `demo`，留空则自动生成），点击「开始」：
   - 状态变为「推流中」，`Blendshape` 应稳定在 ~60 fps，`帧序号` 持续递增；
   - 日志出现 `WebRTC(connected)`；
   - 页面出现「在电视机中打开 ↗」链接。
5. 新开 <http://localhost:6006/tv/?channel=demo>（或点上面的链接）：
   - 右上角角标显示 `已连接 · 640×480 · xx fps · RTT x ms`；
   - 可看到模型口型随音频开合；点击「取消静音」可听到声音。
6. 回到实验台点击「打断 reset」：日志出现 `reset 完成，epoch=1`，表情立即归位，`帧序号` 从 0 重新计数。
7. 点击「停止」，`/tv` 角标变为 `已断开`；`curl /api/sessions` 与 `/api/rtc` 应为空（无泄漏）。

> 说明：`/workbench` 以 640×480@30fps 采集，服务端中继默认再限制到 640×480@30fps（`RELAY_MAX_*`），避免纯 CPU 机器被高分辨率转码跑满。

预期输出：

```text
[PASS] imports (36 modules)
[PASS] acyclic imports (136 edges, 134 runtime)
[PASS] layering rules (134 runtime edges)
[PASS] abstract contracts (39 abstract members)
[PASS] type annotations (105 callables)
[PASS] data contracts (52 ARKit names, epoch, ws/rtc models)
[PASS] text encoding (83 files: UTF-8, no BOM, LF)
[PASS] mock engine isolation (no CUDA/TensorRT imports)
PHASE 1 CHECKS PASSED
```

> 编码校验可用 `python scripts/check_phase1.py --fix` 自动修复为 UTF-8（无 BOM）+ LF。

---

## 管线 2 手动验收（阶段 4）

> 管线 2 不需要打开 `/workbench`：上游把 PCM 推给 `/ws/audio`，服务端自己渲染并推流。

1. 准备 Chromium（首次一次即可）：

   ```powershell
   .venv\Scripts\python.exe -m playwright install chromium
   ```

2. 以浏览器渲染后端启动服务：

   ```powershell
   $env:RENDER_BACKEND="browser"     # 默认 mock；验收请用 browser
   .venv\Scripts\python.exe -m src.main
   ```

3. 另开终端跑端到端脚本（自动起一个临时服务，除非传 `--url`）：

   ```powershell
   .venv\Scripts\python.exe tests\test_headless_pipeline.py            # 真实 Chromium
   .venv\Scripts\python.exe tests\test_headless_pipeline.py --backend mock
   ```

   脚本会推入合成语音、订阅 `/ws/rtc`、量测 A/V、发一次 `reset`，最后用“强杀客户端”的方式验证无残留。

4. 也可以用浏览器手动看：脚本打印的 `channel` 就是频道号。保持服务运行时执行

   ```
   POST /ws/audio  →  {"type":"start","session_id":"demo","render_mode":"headless",
                       "model_id":"arkit_demo.glb","publish_channel":"demo"}
   ```

   然后打开 <http://localhost:6006/tv/?channel=demo>，应直接看到数字人开口说话的音画同步画面。
   右上角角标显示 `已连接 · 640×480 · xx fps · RTT x ms`。

5. 结束会话（发送 `end` 或直接断开连接）后检查：

   ```powershell
   curl.exe http://127.0.0.1:6006/metrics
   ```

   `gauges.headless_renderers_active` 与 `gauges.headless_pipelines_active` 应回到 `0`，
   `sessions` 为空；`RENDER_PROCESS_MARKER` 标记的 Chromium 进程数为 0。

`RENDER_BACKEND=mock` 是给单测/CI 用的轻量示意渲染器（画面左下角标注 `MOCK RENDERER`），
不解析 glTF 几何，**不作为验收渲染路径**。`RENDER_BACKEND=offscreen`（EGL/OSMesa）是可选的后续优化项，当前未实现。

---

## AutoDL 上云部署（阶段 5）

前提：AutoDL 镜像已带 NVIDIA 驱动（CUDA 12.8+）与 `python3`。TensorRT 由 `requirements-autodl.txt`
安装；Audio2Face-3D 权重从 Hugging Face 下载即可，**无需编译上游 C++ SDK**。

```bash
# 1) 拉代码
cd /root && git clone <repo> a2f-stream && cd a2f-stream

# 2) 一键幂等安装（pip 镜像 + requirements + Chromium + 数据盘目录 + .env + 自检）
bash scripts/setup_autodl.sh
#   可选参数：--mirror tsinghua|none  --skip-browser  --data-dir /root/autodl-tmp/a2f-stream
```

脚本做四件事，每一步都可重复执行：创建/复用 `.venv` → 配置 pip 镜像并安装
`requirements-autodl.txt`（含 TensorRT）→ `python -m playwright install chromium`
→ 建 `DATA_DIR/{models,trt_cache,logs}` 并生成 `.env`（已存在则不覆盖），最后跑
`scripts/check_autodl_env.py` 校验环境。

```bash
# 3) 环境自检（任何时候都可以单独跑）
python scripts/check_autodl_env.py            # 人读表格，FAIL 时 exit 1
python scripts/check_autodl_env.py --json     # 机器可读
```

检查项：CUDA 版本（`>= AUTODL_MIN_CUDA`，默认 12.8）、TensorRT（`>= REAL_ENGINE_MIN_TENSORRT`，
默认 10.13）、GPU 型号/SM 算力/显存、`DATA_DIR` 剩余空间（`>= AUTODL_MIN_FREE_GB`）、
Playwright Chromium、A2F 适配器模块是否可导入。**在纯 CPU 机器上它不会崩，只会打印 FAIL/WARN。**

### 接入真实引擎（已在 RTX 4090 D 实测）

上游 `NVIDIA/Audio2Face-3D-SDK` 是 **C++/CMake only**（无 Python 绑定），而 Hugging Face 权重包只带
`network.onnx`。仓库因此自带一个薄适配器，用 TensorRT 10.16 Python API 直接构建计划，并在 NumPy
中复刻 SDK 的滑窗推进与 ARKit-52 blendshape 求解（详见 [REVIEW_NOTES.md §14](REVIEW_NOTES.md)）：

```bash
# 1) 下载 v3.0 权重（含 network.onnx 与 bs_skin_*）
huggingface-cli download nvidia/Audio2Face-3D-v3.0 \
  --local-dir /root/autodl-tmp/a2f-stream/models/a2f-3d-v3.0

# 2) 预构建 SM 专属 TensorRT 计划（约 76 s / 377 MB；首次启动也会自动构建）
python scripts/build_a2f_trt.py --onnx /root/autodl-tmp/a2f-stream/models/a2f-3d-v3.0/network.onnx
```

```bash
# .env（已随仓库配置好，可作示例）
ENGINE_TYPE=real
REAL_ENGINE_MODULE=src.engine.adapters.a2f_trt
REAL_ENGINE_FACTORY=create_backend
REAL_ENGINE_MODEL_PATH=/root/autodl-tmp/a2f-stream/models/a2f-3d-v3.0/network.onnx
REAL_ENGINE_PRECISION=fp16
REAL_ENGINE_WARMUP_FRAMES=0        # 适配器自己热身，避免把静音灌进滑窗
RENDER_BACKEND=browser
DATA_DIR=/root/autodl-tmp/a2f-stream
```

`src/engine/adapters/` 由三个模块组成：`a2f_trt.py`（`RealtimeA2FBackend` 协议 + 滑窗/眨眼）、
`trt_engine.py`（TensorRT/CUDA 缓冲、自动重建）、`blendshape.py`（几何 delta → ARKit 52）。
首次启动约 1.5–2 s（反序列化 + 噪声池 + 一次静音热身），此后每次推理约 33 ms、30 帧求解约 8 ms。

自定义适配器仍可按下述契约接入（`REAL_ENGINE_MODULE` / `REAL_ENGINE_FACTORY`）：

```python
class MyA2FBackend:            # 必须实现 infer / reset / close / info
    def __init__(self, config: BackendConfig) -> None: ...
    def infer(self, samples, pts_ms):   # samples: float32 mono 16k, 每帧 ~267 样本
        return {"jawOpen": 0.42, ...}   # 名称可带 ARKit_/blendShape1. 前缀
    def reset(self) -> None: ...
    def close(self) -> None: ...
    @property
    def info(self):
        return {"compute_capability": "8.9"}   # 用于 TensorRT 缓存命名
```

TensorRT 引擎缓存文件名固定带 SM 架构：`<model>_<precision>_sm89.engine`（`sm86`/`sm89`/`sm90`…）。
**不同卡型的 `.engine` 绝不通用**；若 `nvidia-smi` 无法报告 `compute_cap`，请显式设置
`REAL_ENGINE_SM_ARCH=sm89`，否则缓存会被自动禁用（而不是写一个错误命名的文件）。

常见降级对照：

| 现象 | 原因 | 处理 |
|---|---|---|
| `engine_unavailable`：TensorRT is not available | 未装 TRT 或不在 GPU 机器 | `pip install -r requirements-autodl.txt` |
| `engine_unavailable`：cannot import adapter module | `REAL_ENGINE_MODULE` 拼写错误 | 使用 `src.engine.adapters.a2f_trt` |
| `engine_unavailable`：older than the required 10.13 | TRT 版本过低 | 升级 wheel 后重跑自检 |
| `missing ... network.onnx` | `REAL_ENGINE_MODEL_PATH` 指向了角色 `.glb` | 指向权重目录或 `network.onnx` |

---

## 双管线验收指南（本地 + 云端通用）

| # | 验收内容 | 本地（纯 CPU） | AutoDL（GPU） |
|---|---|---|---|
| 1 | 引擎/协议/队列单测 | `pytest` | `pytest` |
| 2 | 管线 1（浏览器渲染 + WebRTC） | `python tests/test_stream_client.py`（10 项）+ `python tests/test_rtc_loopback.py`（8 项）+ 浏览器 `/workbench` → `/tv` | `python tests/test_stream_client.py --engine real`（11 项）+ 同左 |
| 3 | 管线 2（服务端无头渲染） | `python tests/test_headless_pipeline.py`（16 项，需 Chromium） | 同左 |
| 4 | 环境就绪 | — | `python scripts/check_autodl_env.py` |
| 5 | 运维接口 | `curl /health`、`curl /metrics` | 同左 |

云端建议顺序：`check_autodl_env.py` → `pytest` → `test_stream_client.py --engine real`
（观察 `/metrics` 的 `avg_infer_ms` 与 `late_frames`）→ `test_headless_pipeline.py` → 浏览器双端联调。
---

## 架构速览

```mermaid
flowchart LR
    WB["/workbench<br/>浏览器渲染 + 采集"] -->|"PCM / weights"| WS["FastAPI /ws/audio"]
    UP["上游系统<br/>实时 PCM"] --> WS
    WS --> ENG["A2FEngine<br/>Mock / Real"]
    ENG --> WGT["60 FPS ARKit weights"]
    WGT --> WB
    WGT --> HEAD["HeadlessPipeline<br/>Chromium + Three.js 渲染 + 48k 音频"]
    WB -->|"WebRTC 推流"| CH["MediaChannel"]
    HEAD --> CH
    CH -->|"WebRTC 订阅"| TV["/tv 统一播放端"]
```

两条管线共用同一个 `/tv`：它们都只向 `MediaChannel` 发布统一的 `VideoPacket` / `AudioPacket`（均携带 `epoch`），订阅端只关心频道号。管线 2 的验收渲染路径是 **Playwright + Headless Chromium 复用 `web/` 的 Three.js 内核**，从而真正渲染 `.glb`；本地测试可切换到轻量 `MockRenderer`。详见 [docs/ARCHITECTURE.md §6.1](docs/ARCHITECTURE.md)。

---

## 目录

```text
configs/        # 52 ARKit 常量、pydantic-settings 配置
docs/           # 架构与协议文档
src/
  api/          # FastAPI 路由（阶段 2–4）
  core/         # 队列、媒体包、执行器/指标、SessionContext
  engine/       # MockA2FEngine + RealA2FEngine（适配器隔离、SM 缓存命名）
  pipeline/     # 无头渲染 + 音画合流 + 频道发布（阶段 4）
  rtc/          # MediaChannel / Tracks / Relay / 信令（阶段 3）
  schemas/      # 线上协议模型
scripts/        # check_phase1.py、make_demo_glb.py（AutoDL 脚本在阶段 5）
tests/          # 单元测试 + 三条验收脚本（stream / rtc / headless）
web/            # workbench / tv / shared / headless
assets/models/  # 示例 ARKit .glb
```

---

## 关键红线（摘自 AGENT.md）

- 不确定的第三方 SDK 接口一律抽象隔离并标注 `# TODO(VERIFY_ON_CLOUD)`，禁止编造。
- 协程内禁止同步 CPU/GPU 重计算，必须走线程池/子进程。
- 所有流式缓冲必须有界并实现背压（丢最旧 + 指标）。
- 每个客户端独立 `SessionContext`，禁止全局可变状态污染。
- 配置全部来自环境变量 / `.env`；`ENGINE_TYPE=mock` 时不得加载 TensorRT/CUDA。

---

## 云端验证状态（2026-12-07）

已在 AutoDL RTX 4090 D（sm89 / CUDA 13.2 / TensorRT 10.16.1.11）完成真实推理验证：

- `scripts/check_autodl_env.py`：**8/8 PASS**；
- `tests/test_stream_client.py --engine real`：**11/11 PASS**，稳态 60.00 FPS，reset 2.3 ms，
  `max jawOpen 0.139`（speech-like 激励），TTFT 1.9 s 为 TensorRT 计划加载 + 热身的一次性成本；
- 权重目录、SDK 评估、窗口/求解细节与 9 项 `TODO(VERIFY_ON_CLOUD)` 的收敛情况见
  [REVIEW_NOTES.md §14](REVIEW_NOTES.md)。

已知限制：扩散模型需要 0.267 s 未来音频且 30 帧/0.5 s 消费，输出相对输入约 **0.75 s 延迟**；
Audio2Emotion 未安装（中性情绪）；每会话一份 TensorRT 引擎。其余待核对项只剩 AutoDL 出口 NAT/TURN。
