# SPEC.md — a2f-stream 项目需求与开发规格

## 一、 项目定位
**`a2f-stream`** 是基于 **NVIDIA Audio2Face-3D** 的实时数字人面部驱动与音画同步视频推流服务，作为庞大数字人系统（LLM + TTS -> 渲染推流）的**末端渲染节点**。

本项目需在本地纯 CPU 环境下完成全链路开发与 Mock 闭环验证，经 GitHub Code Review 后，部署至 AutoDL（RTX 3090/4090D，CUDA 12.8+，TensorRT 10.13+）运行真实 GPU 推理。

---

## 二、 双管线核心架构

### 管线 1：Mock 端到端实验台管线（本地开发与交互验证）
1. **实验台 Web 端（`/workbench`）**：
   - 支持本地选择/上传绑定了标准 52 个 ARKit Morph Targets 的 `.glb` 模型并在 Three.js 画布中渲染（带基础光照、视角控制与 ARKit 权重缺失检测提示）。
   - 支持选择/上传本地音频（`.wav` / `.mp3`），前端解码为 PCM 16kHz 16-bit 单声道，按 20ms~40ms 切片通过 WebSocket 模拟实时推流。
   - 接收后端 60 FPS Blendshape 权重，实时驱动 3D 模型说话与眨眼。
   - 通过 `canvas.captureStream()` + Web Audio API（`MediaStreamAudioDestinationNode`）将画面与同步音频合流为单个 `MediaStream`，经后端信令通过 **WebRTC** 推送出去。
2. **电视机 Web 端（`/tv`）**：
   - 极简“电视机”播放交互页，通过 WebRTC 订阅指定频道/会话 ID 的音画同步视频流。
   - 提供频道切换、播放/静音、全屏切换，以及右上角悬浮监控角标（分辨率、接收 FPS、连接状态/RTT）。
   - 前端统一采用**免构建原生 HTML/JS/CSS + Three.js CDN**，由 FastAPI 直接静态托管。

### 管线 2：生产级无头服务管线（Headless Service Pipeline）
1. **输入**：上游系统通过 WebSocket 推送实时 PCM 音频流，并在 `start` 指令中指定目标 `.glb` 模型路径/ID。
2. **处理**：
   - 音频流进入 `A2FEngine`（云端为 `RealA2FEngine`，本地可切 `MockA2FEngine`）输出 60 FPS Blendshape 序列。
   - 驱动后端**无头渲染器（Headless Renderer）**输出视频帧，并基于统一 PTS 时间戳基准将原始音频与视频帧进行音画同步合流（Muxing）。
3. **输出**：通过 WebRTC 对外推流（直接兼容 `/tv` 端订阅播放），并预留 RTMP/WHIP 扩展接口。

---

## 三、 数据契约（Data Contracts）

1. **WebSocket 上行（Client -> Server）**：
   - **控制帧（JSON）**：`start`（含 `session_id`, `sample_rate`, `channels`, `model_id`, `emotion_params`）、`end`（流结束，触发尾部零填充与 Flush）、`reset`（对话打断，立即清空队列与重置状态）。
   - **音频帧（Binary）**：原始 PCM（16kHz, 16-bit signed little-endian, 单声道），后端 `AudioChunker` 需兼容任意不规则包长。
2. **WebSocket 下行（Server -> Client）**：
   - **Blendshape 帧（JSON，预留二进制扩展位）**：目标 **60 FPS**，包含 `type`, `session_id`, `seq`, `pts_ms`, `is_final`, `weights`（严格对齐标准 52 个 ARKit 名称，由独立常量文件维护）。
3. **Mock 引擎行为**：
   - `MockA2FEngine` 纯 CPU 运行，根据输入音频的短时能量（RMS）驱动 `jawOpen`，结合平滑正弦波实现周期性自然眨眼，支持通过环境变量配置模拟推理延迟（`MOCK_INFER_LATENCY_MS`）。

---

## 四、 推荐目录结构

```text
a2f-stream/
├── AGENT.md                  # 通用工程规范
├── SPEC.md                   # 本规格说明书
├── configs/                  # pydantic-settings 配置、ARKit 52 常量表
├── src/
│   ├── api/                  # FastAPI 入口、WebSocket 音频/信令路由、静态托管、/health、/metrics
│   ├── core/                 # SessionManager、AudioChunker、有界队列、PTS 时钟、指标统计
│   ├── engine/               # BaseA2FEngine, MockA2FEngine, RealA2FEngine, EngineFactory
│   ├── pipeline/             # 管线 2 无头渲染与音画同步推流 (BaseRenderer, HeadlessRenderer, StreamPublisher)
│   └── schemas/              # Pydantic 协议模型（控制指令、Blendshape帧、WebRTC信令）
├── web/
│   ├── workbench/            # 管线 1 实验台前端
│   └── tv/                   # 电视机播放端前端
├── scripts/                  # AutoDL 环境自检 (CUDA>=12.8, TRT>=10.13) 与一键安装脚本
├── tests/
│   ├── unit/                 # 单元测试 (pytest)
│   ├── test_stream_client.py # 音频推流压测脚本（统计 TTFT、FPS、打断耗时）
│   └── test_headless_pipeline.py # 管线 2 无头推流端到端测试脚本
├── .env.example
├── requirements-base.txt
├── requirements-autodl.txt
├── REVIEW_NOTES.md
└── README.md
```

---

## 五、 5 阶段开发计划与硬性验收标准

### 阶段 1：架构设计、协议契约与接口定义
- **交付物**：最终目录树、双管线 Mermaid 时序图（含 PTS 同步与 WebRTC 信令流转）、`BaseA2FEngine` / `BaseRenderer` / `SessionContext` 的完整 Python Protocol/ABC 签名、打断（`reset`）清队列方案。
- **验收标准**：
  1. 明确说明管线 1 与管线 2 如何共用 `/tv` 播放端。
  2. 所有接口具备完整 Type Hints，无循环依赖。

### 阶段 2：后端核心引擎 + Mock 闭环 + 单元测试
- **交付物**：`configs/`、`schemas/`、`core/`、`MockA2FEngine`、WebSocket 音频/Blendshape 服务端、`tests/unit/`、`tests/test_stream_client.py`。
- **验收标准**：
  1. 纯 CPU 环境执行 `pytest tests/unit/` **100% 通过**。
  2. 运行 `python tests/test_stream_client.py` 实测接收帧率在 `58~62 FPS`，打印 TTFT，`reset` 指令发出后 100ms 内清空旧帧并重置序列号。
  3. `/health` 与 `/metrics` 返回合法 JSON。

### 阶段 3：管线 1 闭环（`/workbench` + `/tv` + WebRTC 信令）
- **交付物**：后端 WebRTC 信令转发服务、`web/workbench/`、`web/tv/`。
- **验收标准**：
  1. 打开 `http://localhost:6006/workbench`，上传 ARKit `.glb` 正常渲染，缺权重时有提示不崩溃。
  2. 上传 `.wav` 点击开始，模型嘴型由后端 `MockA2FEngine` 实时驱动。
  3. 打开 `http://localhost:6006/tv` 输入同频道号，实时看到并听到音画同步视频流，角标正常显示 FPS 与状态。

### 阶段 4：管线 2 闭环（无头服务渲染 + 音画合流推流）
- **交付物**：`src/pipeline/`、`tests/test_headless_pipeline.py`。
- **验收标准**：
  1. 不打开 `/workbench`，运行 `tests/test_headless_pipeline.py` 推入音频并指定 `.glb`。
  2. 打开 `/tv` 订阅该任务频道，直接看到数字人开口说话的音画同步视频流。
  3. 客户端断开或强杀后，后台无僵尸渲染进程残留，内存恢复基准。

### 阶段 5：AutoDL 真实引擎封装 + 部署脚本 + Review 文档
- **交付物**：`RealA2FEngine`、`scripts/check_autodl_env.py`、`scripts/setup_autodl.sh`、`README.md`、`REVIEW_NOTES.md`。
- **验收标准**：
  1. `ENGINE_TYPE=mock` 时在无 GPU 环境下完全不加载 TensorRT/CUDA，无 `ImportError`。
  2. `REVIEW_NOTES.md` 完整列出所有 `# TODO(VERIFY_ON_CLOUD)` 位置及核对项。
  3. 全量运行 `pytest` 全部通过。