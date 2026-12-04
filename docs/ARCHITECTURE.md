# a2f-stream 架构设计（阶段 1）

> 状态：**阶段 1 交付物，等待评审**。本文只描述架构、契约与接口；阶段 2 起的业务实现尚未进入仓库。
>
> 关联文档：[SPEC.md](../SPEC.md)、[AGENT.md](../AGENT.md)、[PROTOCOL.md](./PROTOCOL.md)、[REVIEW_NOTES.md](../REVIEW_NOTES.md)

---

## 1. 阶段目标与交付范围

阶段 1 的交付物：

1. 最终目录树（本文 §2）
2. 双管线 Mermaid 时序图，含 PTS 同步与 WebRTC 信令流转（本文 §4–§7）
3. `BaseA2FEngine` / `BaseRenderer` / `SessionContext` 的完整 Python ABC/Protocol 签名
   - [src/engine/base.py](../src/engine/base.py)
   - [src/pipeline/base.py](../src/pipeline/base.py)
   - [src/core/session.py](../src/core/session.py)
   - 媒体总线与信令契约：[src/rtc/base.py](../src/rtc/base.py)
   - 有界队列与 reset 规则：[src/core/queues.py](../src/core/queues.py)
   - 数据契约（Pydantic）：[src/schemas/protocol.py](../src/schemas/protocol.py)
4. 打断（`reset`）清队列方案（本文 §11）

验收标准对照见 §14。所有接口均带完整类型注解，静态检查与自检脚本结果见 §14 与 [REVIEW_NOTES.md](../REVIEW_NOTES.md)。

---

## 2. 目录树

### 2.1 阶段 1 契约结构（阶段 2 未改动这些文件）

```text
a2f-stream/
├── AGENT.md
├── SPEC.md
├── README.md
├── REVIEW_NOTES.md
├── pyproject.toml                 # pytest / mypy 配置
├── .env.example                   # 配置契约（与 configs.settings.Settings 一一对应）
├── .gitignore
├── requirements-base.txt
├── requirements-dev.txt
├── requirements-autodl.txt
├── configs/
│   ├── __init__.py
│   ├── arkit.py                   # 标准 52 ARKit 名称（唯一事实来源）
│   └── settings.py                # pydantic-settings 配置契约
├── docs/
│   ├── ARCHITECTURE.md            # 本文
│   └── PROTOCOL.md                # 数据/信令协议
├── src/
│   ├── __init__.py
│   ├── api/
│   │   └── __init__.py            # 阶段 3+ 路由清单（契约）
│   ├── core/
│   │   ├── __init__.py
│   │   ├── execution.py           # TaskExecutor（线程池）协议
│   │   ├── media.py               # VideoPacket / AudioPacket
│   │   ├── metrics.py             # MetricsSink 协议
│   │   ├── queues.py              # BoundedQueue 协议 + DropPolicy + reset 规则
│   │   └── session.py             # SessionContext / SessionStats / SessionResetResult
│   ├── engine/
│   │   ├── __init__.py
│   │   └── base.py                # BaseA2FEngine
│   ├── pipeline/
│   │   ├── __init__.py
│   │   └── base.py                # BaseRenderer / BaseStreamPublisher / HeadlessMediaPipeline
│   ├── rtc/
│   │   ├── __init__.py
│   │   └── base.py                # MediaChannel / MediaBroadcaster / SignalingHub
│   └── schemas/
│       ├── __init__.py
│       └── protocol.py            # /ws/audio、/ws/rtc 的 Pydantic 契约
├── scripts/
│   └── check_phase1.py            # 阶段 1 自检：导入、分层、循环依赖、注解、契约
├── tests/
│   └── unit/
│       └── test_phase1_contracts.py
├── web/
│   ├── workbench/                 # 阶段 3：实验台
│   ├── tv/                        # 阶段 3：电视机
│   └── shared/                    # 阶段 3：共享信令客户端
└── assets/
    └── models/                    # 阶段 3：示例 ARKit .glb
```

### 2.2 实现文件（✅ = 已交付，其余为后续阶段计划）

> 当前仓库结构 = §2.1 的契约文件 + 本节所有标记 ✅ 的实现文件。
> 阶段 4 已交付 `src/pipeline/*`（无头渲染 + 音画合流 + 频道发布）、`web/headless/` 与
> `tests/test_headless_pipeline.py`；阶段 5（真实引擎 + AutoDL 脚本）仍未开始。

```text
src/
├── main.py                        # uvicorn 入口 ✅ 阶段 2
├── api/
│   ├── app.py                     # create_app / lifespan / 静态托管 ✅ 阶段 2–4
│   ├── audio_ws.py                # /ws/audio ✅ 阶段 2–4（render_mode=headless）
│   ├── rtc_ws.py                  # /ws/rtc ✅ 阶段 3
│   └── ops.py                     # /health /metrics /api/* ✅ 阶段 2–4
├── core/
│   ├── audio.py                   # AudioChunker / AudioRingBuffer / 重采样 ✅ 阶段 2
│   ├── clock.py                   # MediaClock / PTS ✅ 阶段 2
│   ├── executor.py                # ThreadPoolExecutor 实现 ✅ 阶段 2
│   ├── metrics.py                 # MetricsRegistry 实现 ✅ 阶段 2（保留协议）
│   ├── models.py                  # .glb 沙箱解析与 ARKit 权重检测 ✅ 阶段 2
│   └── session_manager.py         # 会话注册 / 上限 / 空闲回收 ✅ 阶段 2
├── engine/
│   ├── streaming.py               # 有界缓冲 + 60 FPS 调度 + 尾帧 ✅ 阶段 2
│   ├── mock.py                    # MockA2FEngine ✅ 阶段 2
│   ├── real.py                    # RealA2FEngine + 适配器契约 + SM 缓存命名 ✅ 阶段 5
│   └── factory.py                 # ENGINE_TYPE 选择（real 分支内延迟导入）✅ 阶段 2/5
├── pipeline/                      # ✅ 阶段 4
│   ├── headless.py                # HeadlessPipeline：视频/音频双环，共享 t0
│   ├── renderer.py                # HeadlessBrowserRenderer（主方案）+ MockRenderer（CI）+ 工厂
│   ├── publisher.py               # WebRTCStreamPublisher（发布进 MediaChannel）
│   └── base.py                    # 阶段 1 契约（RenderFrame / BaseRenderer / ...）
├── rtc/                           # ✅ 阶段 3
│   ├── channel.py                 # BoundedBroadcaster / InMemoryMediaChannel / Registry
│   ├── tracks.py                  # ChannelVideoTrack / ChannelAudioTrack
│   ├── relay.py                   # 浏览器推流 -> 频道（限帧 + 降分辨率）
│   └── hub.py                     # aiortc PeerConnection / 信令
web/
├── shared/                        # ✅ 阶段 3：可复用内核（阶段 4 HeadlessBrowserRenderer 复用）
│   ├── arkit.js                   # 52 名称 + 容错匹配
│   ├── avatar.js                  # Three.js 场景 / glTF 加载 / 权重驱动
│   └── signaling.js               # /ws/rtc 客户端（publisher / subscriber）
├── theme.css                      # ✅ 阶段 3 视觉统一（白底黑字 / 共享 token）
├── workbench/index.html|app.js|styles.css      # ✅ 阶段 3
├── tv/index.html|app.js|styles.css             # ✅ 阶段 3
└── headless/index.html|render.js               # ✅ 阶段 4 无头渲染页（复用 avatar.js）
scripts/
├── check_phase1.py                # 架构/编码/契约自检 ✅
├── make_demo_glb.py               # ✅ 阶段 3（生成 52 morph target 的示例模型）
├── check_autodl_env.py            # ✅ 阶段 5（CUDA/TRT/GPU/数据盘/Chromium/适配器）
└── setup_autodl.sh                # ✅ 阶段 5（幂等安装 + .env + 自检）
tests/
├── unit/                          # 契约 + 阶段 2–5 单元测试 ✅
├── test_stream_client.py          # 阶段 2 压测脚本（TTFT / FPS / reset 延迟）✅
├── test_rtc_loopback.py           # 阶段 3 WebRTC 闭环脚本 ✅
└── test_headless_pipeline.py      # ✅ 阶段 4 端到端脚本（含僵尸进程检查）
assets/models/arkit_demo.glb       # ✅ 阶段 3 示例资产（52 ARKit targets）
```

---

## 3. 分层与依赖规则（验收项：无循环依赖）

| 层 | 允许在**运行时**依赖 | 说明 |
|---|---|---|
| `configs` | 仅标准库 + pydantic | 配置与 ARKit 常量，最底层 |
| `src.schemas` | `configs` | 线上协议模型（Pydantic） |
| `src.core` | `configs`、`src.schemas` | 会话、队列、媒体包、执行器/指标协议 |
| `src.engine` | `configs`、`src.schemas`、`src.core` | 引擎实现 |
| `src.rtc` | `configs`、`src.schemas`、`src.core` | 媒体总线 / WebRTC |
| `src.pipeline` | `configs`、`src.schemas`、`src.core`、`src.rtc` | 渲染与推流编排 |
| `src.api` | 以上全部 | FastAPI 入口 |

关键约束：

- `src.core` **不允许运行时导入** `src.engine` / `src.pipeline` / `src.rtc`。
  `SessionContext` 对引擎与无头管线的引用放在 `if TYPE_CHECKING:` 中，既获得完整类型检查，又不产生运行时依赖。
- `src.rtc` 不允许导入 `src.engine` / `src.pipeline`；媒体总线只认识 `VideoPacket` / `AudioPacket`。
- `src.schemas` / `configs` 不导入任何 `src.*` 实现。

自检结果（`python scripts/check_phase1.py`）：19 个模块全部可导入；20 条导入边（其中 18 条运行时边）无环；分层规则 0 违规。

---

## 4. 双管线总体架构

```mermaid
flowchart LR
    subgraph P1["管线 1：Mock 端到端实验台（本地）"]
        AUDIO1["本地音频文件<br/>wav/mp3"] --> DEC["浏览器解码<br/>16k s16 mono"]
        DEC -->|"WebSocket PCM"| WS1["/ws/audio"]
        WS1 --> ENG1["A2FEngine"]
        ENG1 -->|"60 FPS weights JSON"| MODEL["Three.js 模型<br/>52 ARKit morph targets"]
        MODEL --> CANVAS["canvas.captureStream()"]
        DEC --> WAD["MediaStreamAudioDestinationNode"]
        CANVAS --> PUB["浏览器 Publisher<br/>canvas video + audio"]
        WAD --> PUB
    end

    subgraph P2["管线 2：生产级无头服务（AutoDL）"]
        UP["上游系统<br/>实时 PCM"] -->|"WebSocket"| WS2["/ws/audio"]
        WS2 --> ENG2["A2FEngine<br/>Mock / Real"]
        ENG2 -->|"60 FPS weights"| HEAD["HeadlessPipeline"]
        HEAD --> REN["HeadlessRenderer<br/>Chromium + Three.js"]
        HEAD --> MUX["音频重采样 48k + PTS"]
        REN --> MEDIA2["VideoPacket"]
        MUX --> MEDIA3["AudioPacket"]
    end

    PUB -->|"WebRTC offer/answer"| SIG["/ws/rtc<br/>SignalingHub"]
    MEDIA2 --> CH["MediaChannel<br/>channel_id"]
    MEDIA3 --> CH
    SIG --> CH
    CH -->|"WebRTC tracks"| TV["/tv<br/>统一播放端"]
```

两条管线只在 **`MediaChannel`** 汇合：管线 1 是“浏览器采集后回传”，管线 2 是“服务端渲染后直接发布”。`/tv` 对二者完全无感知。

---

## 5. 管线 1 时序图（`/workbench` + `/tv`）

```mermaid
sequenceDiagram
    autonumber
    participant WB as /workbench 浏览器
    participant WS as FastAPI /ws/audio
    participant ENG as A2FEngine
    participant SIG as FastAPI /ws/rtc
    participant CH as MediaChannel
    participant TV as /tv 浏览器

    WB->>WS: start {session_id, sample_rate:16000, channels:1, render_mode:"none"}
    WS->>ENG: start(EngineStartRequest)
    WS-->>WB: started {channel, fps:60, arkit_count:52}
    loop 每 20~40ms（允许不规则包长）
        WB->>WS: 二进制 PCM（16k / s16le / mono）
        WS->>ENG: feed_audio(chunk)
        ENG-->>WS: EngineFrame(seq, pts_ms, epoch, weights[52])
        WS-->>WB: BlendshapeFrame(JSON, 60 FPS)
        WB->>WB: morphTargetInfluences 插值 + 眨眼
    end

    Note over WB,SIG: 浏览器作为 WebRTC 推流端
    WB->>SIG: offer (role=publisher, channel)
    SIG->>CH: set_publisher + 接收 video/audio track
    SIG-->>WB: answer + ICE（trickle）
    WB-->>CH: 浏览器编码后的 canvas 视频 + 混音音频

    Note over TV,SIG: 任意时刻可订阅同一 channel
    TV->>SIG: offer (role=subscriber, channel, recvonly video+audio)
    SIG->>CH: subscribe(video, audio)
    SIG-->>TV: answer + ICE
    CH-->>TV: RTP 视频/音频（订阅端按 PTS 节奏发送）

    WB->>WS: {"type":"end"}
    WS->>ENG: end_stream()
    ENG-->>WS: 尾帧 is_final=true
    WS-->>WB: {"type":"end"}，随后 close(1000)
```

要点：

- 浏览器只把 PCM 推给后端换取 weights；画面由浏览器自身的 Three.js 渲染，后端不做无头渲染。
- 推流（canvas + 音频）与 weights 流是两条独立通道，但都由同一个 `start` 建立；阶段 3 会在同一时刻启动音频播放与 WebRTC 采集以控制 A/V 偏差。
- `/tv` 订阅与管线 2 完全一致（§7）。

---

## 6. 管线 2 时序图（无头渲染 + 音画合流 + WebRTC 推流）

```mermaid
sequenceDiagram
    autonumber
    participant UP as 上游 WS 客户端
    participant WS as FastAPI /ws/audio
    participant ENG as A2FEngine
    participant PIPE as HeadlessPipeline
    participant REN as HeadlessRenderer
    participant CH as MediaChannel
    participant TV as /tv 浏览器

    UP->>WS: start {session_id, model_id, render_mode:"headless", publish_channel?}
    WS->>ENG: start(EngineStartRequest{model_path})
    WS->>CH: get_or_create(channel, kind="headless")
    WS->>PIPE: start() → renderer.warmup()（Playwright 启动 + 绑定 .glb）+ publisher.start() + 双环
    WS-->>UP: started {channel, model_path, morph_targets_found/missing}
    loop 实时音频（20~40ms 包）
        UP->>WS: PCM（16k / s16le / mono）
        WS->>ENG: feed_audio(chunk)
        WS->>PIPE: push_audio(chunk) → 重采样 48k → 有界环形缓冲
        ENG-->>WS: EngineFrame(60 FPS, weights[52])
        WS->>PIPE: update_weights(latest, epoch)
    end
    loop 视频环（RENDER_FPS，默认 30）
        PIPE->>REN: render(latest_weights, pts=index*1000/fps)
        REN-->>PIPE: RenderFrame(RGB24)
        PIPE->>CH: VideoPacket(pts_ms)
    end
    loop 音频环（20ms）
        PIPE->>CH: AudioPacket(48k mono s16, pts=sample_cursor)
    end
    TV->>CH: subscribe(video+audio) → WebRTC tracks
    CH-->>TV: 音画同步 RTP
    UP->>WS: {"type":"reset"}
    WS->>ENG: reset(epoch)（清队列、seq/pts 归零）
    WS->>PIPE: reset(epoch)（清音频环、权重归 rest）
    WS->>CH: reset_media(epoch)（清空订阅队列）
```

要点：

- 引擎固定 60 FPS 产出 weights；渲染器默认 30 FPS（`RENDER_FPS` 可配），渲染时读取“最新权重”（latest-wins，不排队）：`/ws/audio` 的发送任务每帧调用 `pipeline.update_weights(weights, pts_ms, epoch)`，渲染环只取最近一份。
- 音频环固定 20 ms（`HEADLESS_AUDIO_FRAME_MS`）从 48 kHz 有界环形缓冲（`HEADLESS_AUDIO_BUFFER_S`，丢最旧）取帧发布，与视频共用同一 `_t0`。
- 没有订阅者时默认跳过渲染以节省 CPU（`RENDER_WHEN_IDLE=false`），音频时间轴仍按实时推进，保证新订阅者接入后 A/V 不漂移。
- 非 `reset` 的常规停止通过 `end` 触发引擎尾帧（`MOCK_TAIL_PADDING_MS`，默认 300ms）。
- 每次 `reset` 由 `SessionContext` 生成唯一的 `epoch`，并依次传给 `MediaChannel.reset_media(epoch)`、`HeadlessPipeline.reset(epoch)`、`A2FEngine.reset(epoch)`；三者不各自维护计数器（§11.3 I1）。

### 6.1 管线 2 的 3D 渲染方案（阶段 4）

管线 2 必须真正渲染**任意带 52 个 ARKit morph target 的 `.glb` 模型**，因此不能用 2D 绘图库冒充 3D 渲染。阶段 4 的选型如下：

| 角色 | 实现 | 说明 |
|---|---|---|
| **主方案（验收路径）** | `HeadlessBrowserRenderer`：**Playwright + Headless Chromium** 加载 `web/headless/`，该页直接 `import` 与 `/workbench` 共用的 `/shared/avatar.js` | 复用同一套 glTF 加载、ARKit morph target 映射、光照/相机/材质逻辑，保证工作台预览与推流画面**像素级一致**。Chromium 只负责渲染：每帧一次 `page.evaluate` → `applyWeights()` + `renderOnce()` + `canvas.toDataURL("image/png")`，Python 侧用 Pillow 解码成 RGB24。实测 `evaluate` 往返 4~7 ms、PNG 解码 1.9 ms，30 FPS 有余量（`page.screenshot()` 走 CDP 约 50 ms/帧，已弃用） |
| **云端加速方案（可选）** | `OffscreenGLRenderer`：EGL/OSMesa + moderngl（或 PyRender/Trimesh）离屏渲染 | AutoDL 上可用 EGL 直接占用 GPU 离屏绘制；帧率更高、无浏览器开销；与主方案共用 `BaseRenderer`，按配置切换 |
| **本地轻量方案（仅测试）** | `MockRenderer`：Pillow 风格化 2D 人脸 | 只用于无 Chromium/无 GPU 的单元测试与 CI 冒烟；**不作为验收渲染路径**，也不解析 glTF 几何，仅按 weights（`jawOpen` / `eyeBlink*` / `mouthSmile*`）画示意画面。画面左下角标注 `MOCK RENDERER`，避免与真实渲染混淆 |

三者都实现 [BaseRenderer](../src/pipeline/base.py)，`HeadlessPipeline` 只依赖该抽象，因此：

- 本地开发默认 `RENDER_BACKEND=mock`（无需 Chromium）保证 `pytest` 可跑；
- 验收/演示使用 `RENDER_BACKEND=browser`，真正渲染上传的 `.glb`；
- AutoDL 上可选 `RENDER_BACKEND=offscreen` 提升吞吐。

约束与实现要点：

- **线程模型**：Chromium/Playwright 运行在专用守护线程里的私有事件循环（`asyncio.run_coroutine_threadsafe` 投递任务），主事件循环从不执行页面 I/O 或 PNG 解码；`aclose()` 在 `_shutdown()` 中依次关闭 page → context → browser → playwright，再停止该线程，因此**客户端断开后不会残留 Chromium 进程**（`tests/test_headless_pipeline.py` 用 `--a2f-renderer=<marker>` 命令行标记做进程级验证）。
- **启动时机**：`HeadlessPipeline.start()` 会先 `await renderer.warmup()`（启动浏览器 + 绑定 `.glb`）再发 `started`，首包音频即可出帧；实测预热 ≈ 1.2 s，模型绑定 ≈ 15 ms。
- **帧预算**：每帧必须携带 `update_weights(..., epoch)` 传入的 `epoch`；渲染完成后若 `frame.epoch != self._epoch`（说明期间发生了 `reset`），该帧直接丢弃。
- **分辨率/帧率**：`RENDER_WIDTH/HEIGHT/FPS` 全部外置；`device_scale_factor=1` 保证 1:1 像素。
- **无头浏览器 GPU**：`RENDER_BROWSER_CHANNEL=chromium` 用完整 Chromium（本机走 ANGLE/D3D，无 GPU 时回退 SwiftShader）；置空则退回 Playwright 自带 headless shell。
- `RENDER_BACKEND=offscreen` 仍为阶段 5 预留（AutoDL EGL/OSMesa），当前会返回 `not_implemented` 而不是静默降级。
- **离线部署**：无头页与 `/workbench` 一样通过 importmap 从 CDN 取 Three.js（SPEC 要求“免构建 + CDN”）。若目标机器无外网，把 `three.module.js` / `examples/jsm/**` 放到 `web/vendor/` 并改写两处 `importmap` 即可，Python 侧无需改动。

---

## 7. `/tv` 如何同时服务两条管线（验收项 1）

**结论：两条管线共用同一个 `/tv` 页面、同一个 `/ws/rtc` 信令端点和同一个频道命名空间。** 具体机制：

1. **统一媒体总线**：`src/rtc/base.py::MediaChannel` 只承载两种标准包：
   - `VideoPacket`：RGB24 字节，`width/height/pts_ms`
   - `AudioPacket`：s16le PCM 字节（无头管线统一为单声道 48 kHz），`sample_rate/channels/pts_ms`
   管线 1 的浏览器媒体由服务端中继（解码 → 标准化 → 发布），管线 2 的无头渲染直接发布同样的包，`/tv` 无法也无需区分来源。
2. **统一发布抽象**：管线 2 通过 `BaseStreamPublisher`（WebRTC 实现）发布；管线 1 通过 RTC relay 把浏览器 track 发布到同一个 `MediaChannel`。两者都只调用 `channel.video.publish()` / `channel.audio.publish()`。
3. **统一订阅路径**：`/tv` 发起 `offer(role=subscriber, channel)`，服务端为每个订阅者创建 `ChannelVideoTrack` + `ChannelAudioTrack`，两条管线共用同一套 track 实现与 PTS 节奏算法。
4. **统一频道标识**：
   - 管线 1：`start.publish_channel`（workbench 自动生成，如 `wb-xxxx`），缺省时回退到 `session_id`。
   - 管线 2：`publish_channel`，缺省等于 `session_id`。
   - `ChannelState.kind` 仅作 UI 展示（`workbench`/`headless`），不参与播放逻辑。
5. **同一份前端**：`web/tv` 只依赖 `channel` 和 WebRTC；阶段 3/4 都复用该页面，验收无需两套播放端。

---

## 8. PTS 同步设计

### 8.1 单一时间原点

每个会话创建时记录 `t0 = time.monotonic()`（`MediaClock`）。音频与视频共享 `t0`，因此两者的 `pts_ms` 可直接比较、直接用于 RTP 时间戳。

```mermaid
flowchart LR
    T0["session.t0 = monotonic()"] --> A["音频<br/>累计样本 n"]
    T0 --> V["视频<br/>帧序号 i"]
    A --> AP["audio.pts_ms = n / 48000 × 1000"]
    V --> VP["video.pts_ms = i × 1000 / RENDER_FPS"]
    AP --> MIX["MediaChannel<br/>统一媒体时间轴"]
    VP --> MIX
    MIX --> PACE["订阅端 Track 节奏<br/>target = start + (pts - first_pts)/1000"]
    PACE --> RTP["RTP 时间戳<br/>视频 90kHz / 音频 48kHz"]
```

### 8.2 音频时间轴

- 引擎输入：任意包长 → `AudioChunker` 重组为 `AUDIO_CHUNK_MS`（默认 20ms）的定长块。
- 分析：`A2FEngine` 内部统一为 16 kHz mono float32（`ANALYSIS_RATE`），按 `fps` 精确取整消费样本：第 `i` 帧消费到 `round((i+1) * 16000 / 60)` 个样本，避免累计误差。
- 无头音频输出：重采样到 48 kHz，按 20ms 分块，`pts_ms = 已输出样本数 / 48000 × 1000`，由音频环按墙钟节奏推进；欠载时补零而不是缩短时间轴。

### 8.3 视频时间轴

- 引擎：`pts_ms = seq × 1000 / 60`，`reset` 后 `seq` 与 `pts_ms` 从 0 重新开始。
- 无头渲染：`pts_ms = frame_index × 1000 / RENDER_FPS`。若渲染落后超过 250ms，直接跳过帧序号追赶墙钟，保证 `pts_ms` 始终与实时轴对齐；订阅端会按新 PTS 发送，不会“越播越慢”。
- 订阅端节奏：`target_send_time = t_first + (pts_ms - pts_first)/1000`；落后超过 200ms 时丢弃队列中的旧帧追到最新一帧（`ChannelVideoTrack`）。

### 8.4 订阅端时间戳映射

- 视频：`time_base = 1/90000`，RTP 时间戳由 `ChannelVideoTrack` 内部的单调游标推进（首帧 0，之后 `cursor + step`；`step` 由同 epoch 内相邻 `pts_ms` 差值测得，缺省 90000/30）。**跨 `reset`/epoch 切换只增不减**：新 epoch 的 `pts_ms=0` 包只会重新锚定墙钟 pacing，不会把 RTP 时间戳打回 0，否则浏览器解码器会判为时间回退而卡死或疯狂丢帧。
- 音频：`AudioFrame.pts` 按 48 kHz 样本计数递增，`time_base = 1/48000`，同样只增不减；epoch 前进时先丢弃解码缓冲里的旧尾巴再写入新包。
- 音画对齐由同一 `pts_ms` 轴保证；端到端偏差 = 采集/渲染延迟差 + 编码器延迟，阶段 4 会在 `/tv` 角标与端到端测试中量化（目标 < 120ms）。

### 8.5 为什么不用“收到包就打时间戳”

浏览器推流（管线 1）的音频与视频 RTP 时间戳来自不同随机基线，不能直接比较。服务端在中继时按**同一频道时钟**（`channel.elapsed_ms()`）为两条流打点，从源头上消除基线差异，代价是引入毫秒级中继抖动（由订阅端 PTS 节奏平滑）。

---

## 9. 有界队列与背压（防 OOM）

| 缓冲 | 归属 | 容量（默认） | 策略 | 观测指标 |
|---|---|---|---|---|
| 引擎输入环形缓冲 | `A2FEngine` | `ENGINE_MAX_QUEUE_SECONDS=2.0s` @16k | 丢最旧 | `audio.dropped` / `underrun` |
| 无头音频环形缓冲 | `HeadlessPipeline` | 3s @48k | 丢最旧 | `audio.dropped` |
| 视频广播（每订阅者） | `MediaChannel` | `RTC_VIDEO_QUEUE_SIZE=8`（约 133ms@60） | 丢最旧 | `video.dropped` |
| 音频广播（每订阅者） | `MediaChannel` | `RTC_AUDIO_QUEUE_SIZE=32`（640ms） | 丢最旧 | `audio.dropped` |
| 下行 blendshape | `/ws/audio` 发送任务 | 不排队（最多 1 帧在途） | epoch 丢弃 | `frames_dropped` |
| 渲染任务 | `HeadlessPipeline` | latest-wins（每帧仅 1 个「weights + epoch」快照） | 覆盖 | `render_skipped` |
| WebSocket 单条消息 | `/ws/audio` | `WS_MAX_MESSAGE_BYTES=1MiB` | 拒绝并关闭 | `ws_errors_total` |
| 会话 / 订阅者 | 服务端 | `MAX_SESSIONS=32` / `MAX_SUBSCRIBERS_PER_CHANNEL=16` | 拒绝新建 | `session_rejected` |

所有 FIFO 都实现 [BoundedQueue](../src/core/queues.py) 协议；`put_nowait` 永不抛 `QueueFull`，而是按 `DROP_OLDEST` 驱逐并返回丢弃数量。

---

## 10. 并发与资源模型

```mermaid
flowchart TB
    subgraph LOOP["asyncio 事件循环（每进程一个）"]
        WSIN["WebSocket 收包 / 控制指令"]
        SEND["60 FPS 发送任务（每会话一个）"]
        SIG["WebRTC 信令 / ICE"]
        FAN["MediaChannel 广播"]
        PACE["Track PTS 节奏"]
    end
    subgraph POOL["ThreadPoolExecutor（有界，默认 2~8 线程）"]
        INFER["引擎推理"]
        RESAMPLE["大包重采样"]
        RELAY["中继降采样/像素格式转换"]
        RENDER["无头浏览器渲染<br/>Playwright + Chromium"]
    end
    WSIN -->|"feed_audio"| INFER
    INFER -->|"EngineFrame"| SEND
    SEND --> FAN
    RENDER --> FAN
    RELAY --> FAN
    FAN --> PACE
```

- 协程中**禁止**同步 CPU 密集计算；推理、重采样、渲染、中继降采样/像素格式转换统一通过 `TaskExecutor`（`src/core/execution.py`）提交。`IncomingMediaRelay._pump_video` 的 `fit + to_ndarray("rgb24")` 已通过 `MediaExecutor` 下沉到线程池。
- 媒体总线并发契约：`BoundedBroadcaster` 的队列变更全部在 `threading.Lock` 内完成，发布可来自任意线程；订阅者等待的事件对象绑定到消费侧事件循环，跨线程唤醒走 `loop.call_soon_threadsafe(event.set)`。
- 每会话独立 `SessionContext`，不存在共享的可变全局状态；应用级注册表（SessionManager / ChannelRegistry / Metrics）由 app 实例持有，便于测试隔离。
- 客户端断开/超时：`/ws/audio` 在 `finally` 中取消发送任务、注销会话、关闭无头管线与引擎；`/ws/rtc` 在 `finally` 中关闭 `RTCPeerConnection`、退订频道、停止中继任务。
- 后台清扫任务（阶段 3）定期回收无发布者且无订阅者的频道与空闲会话。

---

## 11. 打断（`reset`）清队列方案

### 11.1 时序

```mermaid
sequenceDiagram
    autonumber
    participant C as 客户端
    participant RX as /ws/audio 接收任务
    participant S as SessionContext
    participant E as A2FEngine
    participant P as HeadlessPipeline
    participant CH as MediaChannel

    C->>RX: {"type":"reset"}
    RX->>S: reset()：epoch += 1（会话是 epoch 唯一事实来源）
    RX->>CH: reset_media(epoch)：清空所有订阅者队列（两条管线都走这里）
    RX->>P: reset(epoch)：清 48k 音频环、权重归 rest（仅管线 2）
    RX->>E: reset(epoch)：清输入环形缓冲、seq/pts/t0 归零、后端状态重置
    Note over RX,E: 不等待正在执行的推理；旧 epoch 帧由发送任务直接丢弃
    RX-->>C: reset_ack {epoch}
    Note over RX: 后续帧 seq 从 0 开始、pts_ms 从 0 开始
```

### 11.2 各组件行为

| 组件 | 需要清理的内容 | 方式 | 复杂度 |
|---|---|---|---|
| `SessionContext` | epoch 计数器 | `epoch += 1`，并把同一个值推给所有协作者 | O(1) |
| `A2FEngine` | 输入环形缓冲、平滑状态、`seq`/`pts`/`t0` | `reset(epoch)`：`ring.clear()` + 状态归位 + 采用传入 epoch | O(缓冲块数)，缓冲有上限 |
| `/ws/audio` 发送任务 | 无独立队列，仅在途 1 帧 | 比较 `frame.epoch != session.epoch` → 丢弃 | O(1) |
| `HeadlessPipeline` | 48k 音频环、最新「weights + epoch」快照 | `reset(epoch)`：`ring.clear()` + `weights = rest` | O(1) |
| `MediaChannel` | 每个订阅者的视频/音频队列 | `reset_media(epoch)` → `Broadcaster.clear()` 遍历订阅者 | O(订阅者数)，队列有上限 |
| 订阅端 Track | 旧 PTS 节奏、旧 epoch 解码尾巴 | 检测到 `packet.epoch` 前进：视频重锚墙钟 pacing 但保持 RTP 游标单调；音频先清空 `_buffer` 再收新包 | O(1) |
| 客户端 | 插值状态/序列号 | 收到 `reset_ack` 后重置；丢弃 epoch 更小的帧 | O(1) |

### 11.3 不变量（实现阶段必须遵守）

- **I1**：所有帧/包（`EngineFrame`、`RenderFrame`、`VideoPacket`、`AudioPacket`、`BlendshapeFrame`）都携带 `epoch`；epoch 小于当前值的产物一律丢弃。
- **I1a**：`epoch` 由 `SessionContext` 独占维护；`BaseA2FEngine.reset(epoch)`、`HeadlessMediaPipeline.reset(epoch)`、`MediaChannel.reset_media(epoch)` 都接收显式参数，任何组件不得自增计数器。
- **I2**：`reset()` 不等待在途推理；引擎只能在短暂的状态锁内完成清理（推理在锁外执行），因此 reset 延迟与 `MOCK_INFER_LATENCY_MS` 无关。
- **I3**：reset 后 `seq`、`pts_ms` 从 0 重新开始；`reset_ack` 是客户端重置本地状态的唯一信号。
- **I4**：清空动作全部是“丢引用”，不允许逐帧排空；所有队列都有硬上限，因此最坏耗时可控。
- **I5**：`reset_ack` 在所有清空动作之后发送；SPEC 阶段 2 要求 `reset → 新序列首帧` ≤ 100ms。

### 11.4 验收测量方案（阶段 2/4）

1. `tests/test_stream_client.py` 在稳定推流时发送 `reset`，记录：
   - `reset → reset_ack` 延迟（服务端处理 + 网络）；
   - ack 之后的首帧 `seq` 必须为 `0`，`epoch` 必须等于 ack 中的值；
   - ack 之后不得再出现旧 epoch 的任何帧；
   - p95 延迟 ≤ 100ms。
2. 单元测试使用“慢推理”假引擎（如 200ms）验证：`reset()` 仍在 100ms 内返回，且在途结果被 epoch 检查丢弃。
3. 阶段 4 端到端测试额外校验：reset 后 `/tv` 收到的音视频 PTS 不回退、旧音频被清空。
   - 阶段 3 已用单测覆盖该契约：`tests/unit/test_rtc_tracks.py` 的 `test_video_track_keeps_rtp_pts_monotonic_across_reset`、`test_video_track_reanchors_pacing_after_reset`、`test_audio_track_drops_stale_buffer_on_epoch_change`、`test_audio_track_rtp_pts_never_rewinds_across_reset`。

---

## 12. 引擎与渲染器契约（摘要）

完整签名见源码；此处仅列出语义要点。

### 12.1 `BaseA2FEngine`（[src/engine/base.py](../src/engine/base.py)）

| 成员 | 语义 |
|---|---|
| `fps` | 输出帧率，目标 60 |
| `analysis_sample_rate` | 引擎内部采样率，A2F-3D 为 16 kHz |
| `start(request)` | 加载模型 / GPU 后端；失败抛 `EngineUnavailableError` |
| `feed_audio(pcm) -> int` | 任意包长；返回接受的单声道样本数；有界缓冲 |
| `end_stream()` | 触发尾部零填充（默认 300ms）与 `is_final` |
| `read_frame() -> EngineFrame \| None` | 拉取下一帧；结束后返回 `None` |
| `reset(epoch)` | 采用会话传入的 epoch；清缓冲、`seq/pts` 归零；不等待推理、不自增计数 |
| `aclose()` | 幂等释放线程 / CUDA / TRT 引擎 |
| `stats()` | 队列、丢弃、推理耗时等指标 |

`MockA2FEngine`（阶段 2）与 `RealA2FEngine`（阶段 5）都实现该接口，上层无感知。`EngineFrame.epoch` 必须等于最近一次 `reset(epoch)` 收到的值。

### 12.2 `BaseRenderer`（[src/pipeline/base.py](../src/pipeline/base.py)）

`width` / `height` / `fps` / `render(weights, pts_ms, epoch) -> RenderFrame` / `aclose()` / `stats()`。

阶段 4 提供三个实现，均遵循该抽象（详见 §6.1）：

| 实现 | 用途 | 3D 能力 |
|---|---|---|
| `HeadlessBrowserRenderer` ✅ 已交付 | **验收/演示主方案**：Playwright + Headless Chromium 复用 `web/headless/` + `/shared/avatar.js` | ✅ 真正渲染 `.glb` + 52 morph target，与 `/workbench` 画面一致 |
| `OffscreenGLRenderer` | AutoDL GPU 加速（EGL/OSMesa 离屏）——阶段 5 | ✅ 真实 3D，无浏览器开销 |
| `MockRenderer` ✅ 已交付 | 本地单元测试 / CI 冒烟（无 Chromium、无 GPU） | ⚠️ 仅示意画面，不解析 glTF 几何，不参与验收 |

所有实现都把渲染工作放在独立线程/子进程；`RenderFrame` 为紧凑 RGB24 + `pts_ms` + `epoch`。
需要浏览器的实现额外提供可选 `async warmup()`；`src.pipeline.renderer.warmup_renderer()` 以鸭子类型调用它，因此 `BaseRenderer` 契约本身不变。

### 12.3 `SessionContext`（[src/core/session.py](../src/core/session.py)）

字段：`session_id`、`channel`、`sample_rate`、`channels`、`render_mode`、`engine`、`model_id`、`model_path`、`emotion_params`、`stats`、`headless`、`media_channel`、`epoch`、`released`。

- `epoch` 是**唯一事实来源**：`reset()` 自增一次，然后依次以该值调用 `media_channel.reset_media(epoch)`（两条管线共用，管线 1 注入 RTC 频道、管线 2 注入无头发布频道）、`headless.reset(epoch)`（仅管线 2）、`engine.reset(epoch)`。
- `media_channel` 的类型是 `src.core.session.MediaResetter` 轻量协议（`reset_media(epoch) -> MediaResetReport`），`MediaChannel` 结构性满足它，因此 `src.core` 运行时**不导入** `src.rtc`。
- 方法：`reset() -> SessionResetResult`（含 `channel_reset`、`cleared_video_packets`、`cleared_audio_packets`、`subscribers_cleared`）、`aclose()`（幂等）、`snapshot()`、`touch()`、`last_activity/created_at` 属性。
- `SessionStats.touch()` 每次调用都无条件刷新 `last_activity_at`，空闲回收依据它而不是首帧时间。
- `reset()` 的调用顺序与 100ms 预算是契约的一部分（§11）。

### 12.4 媒体总线（[src/rtc/base.py](../src/rtc/base.py)）

`MediaChannel` 暴露 `video/audio` 两个 `MediaBroadcaster`、`subscribe()/unsubscribe()`、`set_publisher()/clear_publisher()`、`reset_media(epoch)`、`elapsed_ms()`、`stats()`。
`reset_media(epoch)` 清空所有订阅者队列并返回 `MediaResetReport`（类型定义在 `src/core/media.py`，避免循环依赖）。
`SignalingHub`/`SignalingPeer` 只依赖 `MediaChannel`，不依赖任何引擎或渲染实现。

---

## 13. 部署与环境契约

| 项目 | 约定 |
|---|---|
| 监听 | `0.0.0.0:6006`（`PORT` 可覆盖） |
| 运维接口 | `/health`、`/metrics`（JSON）、`/metrics/prometheus`（可选） |
| 数据盘 | AutoDL：`/root/autodl-tmp/a2f-stream`（存在时自动使用）；本地回退 `./.local_data` |
| 引擎切换 | `ENGINE_TYPE=mock` 时不得导入 TensorRT/CUDA/torch；`real` 时延迟导入 |
| TRT 引擎缓存 | 文件名必须包含 SM 架构（如 `sm86`、`sm89`），防止跨卡型加载崩溃（阶段 5） |
| 环境自检 | `scripts/check_autodl_env.py` 校验驱动/CUDA/TRT/GPU/磁盘（阶段 5） |
| 公网部署 | 本地/局域网使用 host candidate 即可；跨 NAT 必须配置 `ICE_SERVERS`（STUN/TURN） |

配置项与 `.env.example` 一一对应；代码中不得硬编码端口、路径、超时。

---

## 14. 阶段 1 验收清单对照

| # | SPEC 验收标准 | 交付位置 | 结果 |
|---|---|---|---|
| 1 | 明确说明管线 1 与管线 2 如何共用 `/tv` 播放端 | 本文 §4、§5、§6、§7；`src/rtc/base.py` 的 `MediaChannel`/`ChannelRegistry` | ✅ |
| 2 | 所有接口具备完整 Type Hints，无循环依赖 | `src/**`、`configs/**`；`scripts/check_phase1.py`；`mypy --strict` | ✅ 19 模块、86 个可调用对象全注解；20 条导入边无环；mypy strict 0 错误 |
| 3 | 最终目录树 | 本文 §2 | ✅ |
| 4 | 双管线 Mermaid 时序图（含 PTS 同步与信令） | 本文 §5、§6、§8、§11 | ✅ |
| 5 | `BaseA2FEngine` / `BaseRenderer` / `SessionContext` 完整签名 | [engine/base.py](../src/engine/base.py)、[pipeline/base.py](../src/pipeline/base.py)、[core/session.py](../src/core/session.py) | ✅ |
| 6 | 打断（reset）清队列方案 | 本文 §11、[core/queues.py](../src/core/queues.py) 的 reset 规则 | ✅ |

自测命令与结果：

```text
python scripts/check_phase1.py   -> PHASE 1 CHECKS PASSED
pytest                            -> 22 passed
mypy                              -> Success: no issues found in 19 source files
```

---

## 15. 阶段演进（已完成）

- 阶段 2 ✅：`MockA2FEngine`、音频分块/环形缓冲、`/ws/audio`、`/health` `/metrics`、单测与压测脚本。
- 阶段 3 ✅：`/workbench`、`/tv`、Three.js 前端、aiortc 信令与浏览器中继。
- 阶段 4 ✅：无头渲染器（Playwright + Headless Chromium 复用 Three.js 内核，本地测试用 MockRenderer）、音画合流、端到端推流脚本与资源泄漏验证。
- 阶段 5 ✅：`RealA2FEngine`（适配器隔离 + SM 架构缓存命名）、AutoDL 环境自检与安装脚本、README/REVIEW 文档完善。

所有 `TODO(VERIFY_ON_CLOUD)` 的“文件:行号 + 核对项”索引见 [REVIEW_NOTES.md §13](../REVIEW_NOTES.md)。

---

## 16. 阶段 5：真实引擎封装与 AutoDL 部署

### 16.1 为什么用「适配器」而不是直接调 SDK

NVIDIA Audio2Face-3D 的运行时通过 NGC 分发，模块名、张量布局与流式调用序列都无法在本地核对。按 AGENT.md 的防幻觉红线，仓库**不假设**这些 API：`RealA2FEngine` 只依赖我们自有的窄接口 `RealtimeA2FBackend`（`infer / reset / close / info`），由运营方在云端提供一个薄适配器，用 `REAL_ENGINE_MODULE` / `REAL_ENGINE_FACTORY` 注入。凡是未知之处都以 `# TODO(VERIFY_ON_CLOUD)` 标注（见 REVIEW_NOTES §13），但上下游的数据转换、异常处理与队列流转**都已完整实现并有单测**。

```mermaid
flowchart LR
    WS["/ws/audio PCM"] --> RING["StreamingA2FEngine<br/>16k 有界环 + 60FPS 调度 + 尾帧 + epoch"]
    RING --> REAL["RealA2FEngine<br/>_prepare_input / normalize_backend_weights"]
    REAL --> ADP["RealtimeA2FBackend 适配器<br/>(REAL_ENGINE_MODULE)"]
    ADP --> SDK["NVIDIA Audio2Face-3D + TensorRT"]
    REAL -->|"52 ARKit weights"| OUT["/ws/audio 下行 + HeadlessPipeline"]
```

### 16.2 关键实现点

| 关注点 | 实现 |
|---|---|
| 复用流式骨架 | `RealA2FEngine(StreamingA2FEngine)`：16 kHz 环形缓冲、60 FPS 墙钟调度、零填充尾帧、`reset(epoch)` 全部继承，只实现 `_infer()` |
| 延迟导入 | `tensorrt` 只在 `_import_tensorrt()` 里用 `importlib` 动态导入；`src.engine.factory` 在 `real` 分支内部才 import `src.engine.real`。`check_phase1.py` 的 *mock engine isolation* 在纯 CPU 下持续 PASS |
| 失败降级 | 缺 TensorRT / 版本过低 / 适配器模块缺失 / 适配器未实现接口 → 一律 `EngineUnavailableError`（`/ws/audio` 转成 `engine_unavailable` 错误帧），消息里带可执行的修复指引 |
| 输入转换 | `_prepare_input()`：`float32`、C 连续、裁剪到 `[-1, 1]`；`REAL_ENGINE_CONTEXT_MS` 可加窗口，窗口长度**有界**（只保留最近 N 个样本） |
| 输出归一化 | `normalize_backend_weights()`：容忍 `ARKit_` / `blendShape1.` 前缀，忽略未知目标，丢弃 NaN/inf，钳到 `[0, 1]`，最终仍是标准 52 键 |
| **SM 架构缓存** | `engine_cache_path()` 生成 `<model>_<precision>_sm<major><minor>.engine`（如 `a2f_v3_fp16_sm89.engine`）；架构未知（`nvidia-smi` 无 `compute_cap` 且未设 `REAL_ENGINE_SM_ARCH`）时**禁用缓存**而不是写一个错误命名的文件 |
| 架构探测 | `query_gpu_info()` 解析 `nvidia-smi --query-gpu=compute_cap,name,memory.total`，不引入任何 Python GPU 依赖 |
| 自检 | `scripts/check_autodl_env.py`：CUDA 版本（解析 `CUDA[ UMD] Version`，跨 Windows/Linux）、TensorRT 版本、GPU 型号/SM/显存、`DATA_DIR` 剩余空间、Playwright Chromium、适配器模块 |
| 幂等安装 | `scripts/setup_autodl.sh`：pip 镜像、`requirements-autodl.txt`、Playwright Chromium、数据盘目录、`.env` 生成（不覆盖已有），最后调用自检脚本 |

### 16.3 部署拓扑

| 项目 | AutoDL 约定 |
|---|---|
| 代码 | `/root/a2f-stream`（git clone） |
| venv | `/root/a2f-stream/.venv`（脚本幂等创建） |
| 数据盘 | `/root/autodl-tmp/a2f-stream`：`models/`（A2F 权重 + `.glb`）、`trt_cache/`（SM 专属 `.engine`）、`logs/` |
| TensorRT 缓存 | `DATA_DIR/trt_cache/<model>_<precision>_sm<major><minor>.engine`，**禁止跨卡型复制** |
| 渲染 | `RENDER_BACKEND=browser` + `python -m playwright install chromium`（`setup_autodl.sh` 已包含） |
| 端口 | 6006；跨 NAT 需配置 `ICE_SERVERS`（见 `src/rtc/hub.py` 的 TODO） |
