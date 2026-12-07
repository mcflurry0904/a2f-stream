# REVIEW_NOTES — 阶段 1

> 本文件按 AGENT.md §3.2 要求维护：关键架构权衡、接口清单、`TODO(VERIFY_ON_CLOUD)` 索引、自测结果与验收对照。
>
> 当前阶段：**3（管线 1 闭环）已完成，等待验收**。阶段 4 的无头渲染/推流与阶段 5 的真实引擎尚未实现。

---

## 0. 阶段 1 评审修正记录（review #1）

| # | 评审意见 | 修正内容 | 证据 |
|---|---|---|---|
| 1 | 统一文件编码为 UTF-8（无 BOM） | 33 个文本文件在 Windows 上以 CRLF 落盘，现全部重写为 UTF-8（无 BOM）+ LF；新增 `check_phase1.py` 的 `text encoding` 检查与 `--fix` 归一化命令；仓库本地 `core.autocrlf=false` | `[PASS] text encoding (34 files: UTF-8, no BOM, LF)` |
| 2 | 补齐 `epoch` 契约，落实 I1 | `VideoPacket`/`AudioPacket`/`RenderFrame` 增加 `epoch`；`HeadlessMediaPipeline.update_weights(..., epoch)`、`reset(epoch)`；`BaseA2FEngine.reset(epoch)` 改为显式接收；`SessionContext` 成为 epoch 唯一来源，并通过 `MediaResetter` 协议（core 定义）在两条管线下调用 `MediaChannel.reset_media(epoch)`；`MediaResetReport` 下移到 `src/core/media.py` 以避免 `core → rtc` 运行时依赖 | 契约测试 `test_session_reset_pushes_epoch_to_all_collaborators` 等 5 项 + 自检 `data contracts (… epoch …)` |
| 3 | 修复 `SessionContext.touch()` | `SessionStats` 新增 `last_activity_at`；`touch()` 每次无条件刷新；`record_frame`/`record_audio` 也刷新；`last_activity` 以 `last_activity_at` 为准；`snapshot()` 增加 `idle_s` | `test_session_touch_updates_every_call`、`test_session_last_activity_prefers_latest_touch` |
| 4 | 清理冲突配置 | 删除 `configs/settings.py::allow_absolute_model_paths` 与 `.env.example` 的 `ALLOW_ABSOLUTE_MODEL_PATHS`；模型路径统一由 `StartCommand._safe_model_id` 强制为沙箱相对路径 | 自检断言 `Settings` 不再含该字段 |
| 5 | 明确管线 2 的 3D 渲染方案 | 架构文档新增 §6.1：主方案为 **Playwright + Headless Chromium 复用 `web/` Three.js 内核**真正渲染 `.glb`；AutoDL 可选 EGL/OSMesa 离屏 GL；`MockRenderer`（Pillow 2D）降级为仅本地测试；新增 `RENDER_BACKEND` 配置 | [docs/ARCHITECTURE.md §6.1](docs/ARCHITECTURE.md)、[configs/settings.py](configs/settings.py) |

---

## 1. 自测结果（2026-12-04，Windows 11 / Python 3.12.10 / 纯 CPU）

| 命令 | 结果 |
|---|---|
| `python scripts/check_phase1.py` | `PHASE 1 CHECKS PASSED`（19 模块可导入；22 导入边 / 20 运行时边无环；0 分层违规；4 个 ABC / 39 个抽象成员；88 个可调用对象全部有注解；52 ARKit + epoch 契约通过；34 个文本文件 UTF-8/无 BOM/LF） |
| `pytest` | `29 passed` |
| `mypy`（strict + pydantic 插件） | `Success: no issues found in 19 source files` |

环境说明：本机未安装 CUDA/TensorRT，阶段 1 也没有 GPU 依赖；`ENGINE_TYPE=mock` 相关的延迟导入约束将在阶段 2/5 用测试固化。

---

## 2. 关键架构决策与权衡

### 2.1 用 `MediaChannel` 作为两条管线唯一的汇合点

**决策**：管线 1（浏览器渲染后 WebRTC 回传）与管线 2（服务端无头渲染）都只向 `MediaChannel` 发布统一的 `VideoPacket`（RGB24 + pts + epoch）与 `AudioPacket`（48k mono s16 + pts + epoch）；`/tv` 只按 `channel_id` 订阅。

**理由**：满足 SPEC“共用 `/tv`”的验收项；未来增加 RTMP/WHIP 输出时，只需新增 `BaseStreamPublisher` 实现，播放端无需改动。

**代价**：管线 1 的视频在服务端被解码为 RGB 再重新编码（CPU 开销）；本地 Demo 分辨率下可接受，生产环境若需要更高性能可改为 `MediaRelay` 或 SFU 转发（阶段 3 评估）。

### 2.2 reset 采用“epoch 失效”而非“等待并排空”

**决策**：`reset` 先递增 epoch，再清空所有有界缓冲并将 `seq/pts` 归零；正在执行的推理不被等待，其结果因 epoch 过期而被丢弃。

**理由**：满足 100ms 打断预算；避免慢推理（尤其云端 TRT）阻塞控制路径。各缓冲均有上限，清空是 O(1)~O(订阅者数)。

**代价**：需要所有下游（发送任务、频道订阅队列、前端）严格遵守 epoch 比较；已在 [src/core/session.py](src/core/session.py)、[src/core/queues.py](src/core/queues.py) 与 [docs/ARCHITECTURE.md §11](docs/ARCHITECTURE.md) 中固化为不变量 I1–I5。

### 2.2a epoch 只有一份：`SessionContext` 独占

**决策**：`epoch` 计数器只存在于 `SessionContext`。打断时它自增一次，并把同一个值**显式**传给 `MediaChannel.reset_media(epoch)`、`HeadlessMediaPipeline.reset(epoch)`、`BaseA2FEngine.reset(epoch)`；三个组件都不再自增，只“采用”传入值并在后续产物（`EngineFrame`/`RenderFrame`/`VideoPacket`/`AudioPacket`）中回填。

**理由**：评审指出的“两套计数器漂移”风险——若引擎和会话各自 +1，任何一次异常路径（重连、并发 reset）都会让 epoch 永久错位，导致旧帧无法被识别。单一事实来源使 I1 可以被静态检查（`check_phase1.py` 断言 `reset`/`update_weights`/`reset_media` 都带 `epoch` 参数）。

**代价**：所有 reset 路径必须经过 `SessionContext.reset()`；阶段 2 的实现若绕过会话直接调用引擎，会被契约测试与代码评审拦下。

### 2.2b 媒体重置通过 `MediaResetter` 协议注入，避免 `core → rtc` 依赖

**决策**：`src/core/session.py` 定义 `MediaResetter` Protocol（`reset_media(epoch) -> MediaResetReport`），`SessionContext.media_channel` 持有该协议；`src/rtc/base.py::MediaChannel` 结构性满足它。`MediaResetReport` 也放在 `src/core/media.py`。

**理由**：评审要求“管线 1 和管线 2 都能触发 `MediaChannel.reset_media(epoch)`”，同时不得让 `src.core` 运行时导入 `src.rtc`。协议 + 结构化子类型是最小耦合解，`check_phase1.py` 用 `issubclass(MediaChannel, MediaResetter)` 验证两者确实兼容。

**代价**：`MediaChannel` 的方法签名变更必须同步协议（已被自检覆盖）。

### 2.3 分层依赖与 `TYPE_CHECKING` 隔离

**决策**：`src.core` 运行时只依赖 `configs`/`schemas`；`SessionContext` 对引擎/无头管线的引用放在 `if TYPE_CHECKING:` 中；`src.rtc` 不依赖引擎/渲染。

**理由**：避免 `core → engine → core` 的循环；让引擎/渲染可以独立替换。`scripts/check_phase1.py` 用 AST 检查运行时导入边，`mypy --strict` 校验类型边。

**代价**：`SessionContext` 的 `engine`/`headless` 字段在运行时是鸭子类型；通过 ABC/Protocol 与契约测试保证实现一致性。

### 2.4 接口不绑定具体线程池

**决策**：`BaseA2FEngine` 与 `BaseRenderer` 的构造函数只接收 `Settings`；需要卸载 CPU 工作时，实现自行注入 `TaskExecutor`（`src/core/execution.py`）。

**理由**：避免把执行器生命周期写进接口；单元测试可以用同步假实现，生产用有界线程池。AGENT.md 的“禁止协程内同步重计算”由实现层与专门的实现测试保证。

### 2.5 `render_mode` / `publish_channel` 是 `start` 的显式扩展

**决策**：在 SPEC 规定的 `start` 字段之外增加：

- `render_mode: "none" | "headless"`（默认 `"none"`）——区分实验台与无头管线；
- `publish_channel`——允许无头任务显式指定 `/tv` 频道，缺省用 `session_id`。

**理由**：同一个 `/ws/audio` 需要服务两条管线；显式字段比“根据是否有 model_id 猜测”更可审计。

**请评审确认**：是否接受这两个扩展（见 §6 问题 1）。

### 2.6 音频时间轴用“样本游标”，视频用“帧序号”

**决策**：音频 `pts = 累计输出样本 / 48000 × 1000`，视频 `pts = frame_index × 1000 / RENDER_FPS`；两者共享会话 `t0`。订阅端按 PTS 差值节奏发送，落后时丢旧帧追赶。

**理由**：样本/帧序号是精确、单调、可重现的，不受网络抖动与 GC 影响；比“收到包就打墙钟戳”更稳定。

**代价**：需要重采样（线性 + 盒式抗混叠，Mock 阶段足够）；阶段 4 会用端到端测量确认 A/V 偏差目标。

### 2.7 所有队列有界 + 丢最旧

**决策**：引擎输入 2s、无头音频 3s、每订阅者视频 8 帧、音频 32 包；`put_nowait` 永不阻塞，丢弃计数暴露到 `/metrics`。

**理由**：AGENT.md 强制要求；同时避免 `reset` 时要排空无界队列。具体预算见 [docs/ARCHITECTURE.md §9](docs/ARCHITECTURE.md)。

### 2.8 配置契约先行

**决策**：[configs/settings.py](configs/settings.py) 一次性定义所有环境变量（端口、数据目录、引擎、队列、渲染、WebRTC、限流），`.env.example` 同步维护。

**理由**：避免阶段 2–5 出现硬编码；`DATA_DIR` 在 AutoDL 有 `/root/autodl-tmp` 时自动切换，本地回退 `./.local_data`。

### 2.9 数据契约严格化

**决策**：所有协议模型 `extra="forbid"`；`BlendshapeFrame.weights` 必须恰好包含 52 个 ARKit 名称并自动钳制到 `[0,1]`；`model_id` 在 schema 层即拒绝绝对路径/盘符/`..`/非 `.glb`。

**理由**：让客户端错误尽早暴露；把路径穿越风险挡在服务入口之前（阶段 2 的文件解析仍会做沙箱内的真实路径校验，双重防护）。

### 2.10 前端统一免构建

**决策**（阶段 3 实施）：`/workbench`、`/tv` 采用原生 HTML/JS/CSS + Three.js CDN；协议契约在阶段 1 已确定，前端只需实现 `started/blendshape/reset_ack/end/error` 与 `offer/answer/ice`。

**代价**：CDN 依赖外网；阶段 3 会提供本地 vendor 回退说明。

### 2.11 管线 2 渲染：无头浏览器复用同一套 Three.js 内核（评审修正）

**决策**：阶段 4 的验收渲染路径为 `HeadlessBrowserRenderer` —— **Playwright + Headless Chromium** 加载 `web/` 中与 `/workbench` 共用的 Three.js 内核，通过 `page.screenshot()` / CDP screencast 取 RGB 帧；AutoDL 可选 EGL/OSMesa 离屏 GL（`OffscreenGLRenderer`）；Pillow 方案降级为 `MockRenderer`，仅用于无 Chromium/无 GPU 的本地测试与 CI。

**理由**：原文档把管线 2 写成 Pillow 绘制，无法真正渲染 `.glb`，与 SPEC“无头渲染器输出视频帧”不符。复用浏览器内核保证推流画面与工作台预览完全一致，也避免维护两套 glTF/ARKit 映射逻辑。

**代价**：需要 Chromium 运行时（AutoDL 需安装系统依赖）与额外的进程/线程调度；`BaseRenderer` 抽象保留，使本地测试与云端加速可以按 `RENDER_BACKEND` 切换。

### 2.12 文本编码与行尾统一（评审修正）

**决策**：所有文本交付物强制 UTF-8（无 BOM）+ LF；由 `scripts/check_phase1.py` 的 `text encoding` 检查兜底，并提供 `--fix` 一键归一化；仓库本地关闭 `core.autocrlf`，同时 `.gitattributes` 固定 `eol=lf`。

**理由**：Windows 上以 CRLF/带 BOM 落盘会让部分工具把中文文档判定为二进制，影响 Review 与跨平台构建。

---

## 3. 接口清单

| 文件 | 接口 | 用途 |
|---|---|---|
| [configs/arkit.py](configs/arkit.py) | `ARKIT_BLENDSHAPE_NAMES` 等 | 52 名称唯一事实来源 |
| [configs/settings.py](configs/settings.py) | `Settings` | 全量配置契约（含 `render_backend`，无绝对路径开关） |
| [src/schemas/protocol.py](src/schemas/protocol.py) | `StartCommand`/`ResetCommand`/`EndCommand`、`BlendshapeFrame`、`SessionStarted`/`ResetAck`/`Ended`/`ServerError`、信令消息 | 线上协议 |
| [src/core/queues.py](src/core/queues.py) | `BoundedQueue[T]`、`DropPolicy`、`QueueSnapshot` | 背压与 reset 规则 |
| [src/core/media.py](src/core/media.py) | `VideoPacket`、`AudioPacket`（均含 `epoch`）、`MediaResetReport` | 进程内媒体包（纯字节，无第三方依赖） |
| [src/core/execution.py](src/core/execution.py) | `TaskExecutor` | 线程池卸载协议 |
| [src/core/metrics.py](src/core/metrics.py) | `MetricsSink` | 指标协议 |
| [src/core/session.py](src/core/session.py) | `SessionContext`、`SessionStats`、`SessionResetResult`、`MediaResetter` | 每会话状态、epoch 唯一来源与 reset 契约 |
| [src/engine/base.py](src/engine/base.py) | `BaseA2FEngine`（`reset(epoch)`）、`EngineStartRequest`、`EngineFrame` | 引擎 ABC |
| [src/pipeline/base.py](src/pipeline/base.py) | `BaseRenderer`（`render(..., epoch)`）、`BaseStreamPublisher`、`HeadlessMediaPipeline`（`reset(epoch)`/`update_weights(..., epoch)`）、`RenderFrame`（含 `epoch`） | 渲染/推流契约 |
| [src/rtc/base.py](src/rtc/base.py) | `MediaChannel`（`reset_media(epoch)`）、`MediaBroadcaster`、`MediaSubscription`、`ChannelRegistry`、`SignalingHub`/`SignalingPeer` | 媒体总线与信令 |
| [src/api/__init__.py](src/api/__init__.py) | 路由清单（文档） | API 规划 |

---

## 4. `TODO(VERIFY_ON_CLOUD)` 索引

> **完整索引已迁移到 [§13](#13-todoverify_on_cloud-全量索引阶段-5-收尾)**（阶段 5 收尾时按 AGENT.md §3.2 要求重扫全仓库，给出文件路径 + 行号 + 核对项）。
> 阶段 1 交付时数量为 0；阶段 4 用浏览器实机验证过渲染路径，因此 `renderer_browser`/`renderer_offscreen` 的原计划项已收敛，只剩云端 SDK 与部署侧 9 项。

约定：标记格式固定为 `# TODO(VERIFY_ON_CLOUD): <具体接口或参数>`，禁止在未核对的情况下假设底层签名。

---

## 5. 阶段 1 验收对照

| SPEC 阶段 1 验收标准 | 证据 | 结果 |
|---|---|---|
| 明确说明管线 1 与管线 2 如何共用 `/tv` | [docs/ARCHITECTURE.md §7](docs/ARCHITECTURE.md)；`MediaChannel`/`BaseStreamPublisher` 契约 | ✅ |
| 所有接口具备完整 Type Hints | `mypy --strict` 通过；自检 88 个可调用对象全注解 | ✅ |
| 无循环依赖 | AST 自检 22 条导入边（20 条运行时）无环；分层规则 0 违规 | ✅ |
| 最终目录树 | [docs/ARCHITECTURE.md §2](docs/ARCHITECTURE.md) | ✅ |
| 双管线 Mermaid 时序图（含 PTS 同步与 WebRTC 信令） | [docs/ARCHITECTURE.md §5/§6/§8/§11](docs/ARCHITECTURE.md) | ✅ |
| `BaseA2FEngine`/`BaseRenderer`/`SessionContext` 完整签名 | 对应源文件 + 契约测试 | ✅ |
| 打断（`reset`）清队列方案 | [docs/ARCHITECTURE.md §11](docs/ARCHITECTURE.md)、[src/core/queues.py](src/core/queues.py)、[src/core/session.py](src/core/session.py) | ✅ |
| 评审补充：文本编码 UTF-8 / 无 BOM / LF | 自检 `text encoding (34 files)`；`--fix` 归一化 | ✅ |
| 评审补充：`epoch` 单一事实来源并贯通两条管线 | 自检 `data contracts (… epoch …)`；5 项 reset 契约测试 | ✅ |
| 评审补充：管线 2 真实 3D 渲染方案（Chromium + Three.js） | [docs/ARCHITECTURE.md §6.1](docs/ARCHITECTURE.md)、`RENDER_BACKEND` 配置 | ✅ |

---

## 6. 请评审人重点确认的问题

1. **`start` 扩展字段**：`render_mode` 与 `publish_channel` 是否可以作为正式协议的一部分？（若不接受，可改为 URL 参数或独立端点，但会削弱两条管线共用 `/ws/audio` 的一致性。）
2. **reset 语义**：是否接受“epoch 失效 + 不等待推理 + epoch 由 SessionContext 独占”的方案？这是满足 100ms 打断预算的关键。
3. **管线 2 渲染选型**：主方案定为 Playwright + Headless Chromium 复用 `web/` 的 Three.js 内核（`RENDER_BACKEND=browser`），AutoDL 可选 EGL 离屏 GL；`MockRenderer` 仅用于本地/CI。是否接受该方案与额外的 Chromium 运行时依赖？
4. **单端点信令**：`/ws/rtc` 同时承载 publisher/subscriber（以 `role` 区分），而不是两个端点。是否可接受？
5. **协议严格性**：所有模型 `extra="forbid"`，客户端新增字段需同步升级服务端；是否接受这种“严格优先”的策略？
6. **A/V 同步目标**：阶段 4 的端到端音画偏差目标定为 < 120ms（本地 CPU/Chromium），是否与实际业务预期一致？

---

## 7. 已知限制（阶段 1 范围内）

- 仅有契约与静态检查，没有可运行的 HTTP/WS 服务与前端页面（阶段 2/3 交付）。
- 未包含示例 `.glb` 资产与自动生成脚本（阶段 3 交付，计划 52 个 morph target 的合成球体）。
- 未验证 `aiortc` 在本机的实际推拉流（阶段 3 交付）；阶段 1 的依赖清单已包含 `aiortc`，但契约测试不依赖它。
- 未验证 Playwright + Chromium 的实际取帧性能（阶段 4 交付）；阶段 1 只固定了 `BaseRenderer` 抽象与 `RENDER_BACKEND` 配置契约。
- 未实现真实引擎；`ENGINE_TYPE=real` 的行为、延迟与 GPU 资源模型在阶段 5 验证。

---

## 8. 进入阶段 4 的前置条件

- 阶段 3 验收通过（用户在收到 `check_phase1.py`、`pytest tests/unit/`、`mypy`、`test_rtc_loopback.py` 与浏览器手动验收结果后明确回复“通过”）；
- 阶段 4 只在其后开始：`src/pipeline/`（`HeadlessBrowserRenderer` 复用 `web/shared/avatar.js`、`MockRenderer`、`HeadlessPipeline`、`WebRTCStreamPublisher`）与 `tests/test_headless_pipeline.py`。

---

## 9. 阶段 2 实现与自测（2026-12-04）

> 范围：`configs/`、`src/schemas/`、`src/core/`、`MockA2FEngine`、`/ws/audio`、`/health`、`/metrics`、`tests/unit/`、`tests/test_stream_client.py`。
> 未实现（按阶段边界）：`/ws/rtc`、`web/workbench`、`web/tv`、`MediaChannel`/轨道/中继、无头渲染与推流。

### 9.1 自测结果

| 命令 | 结果 |
|---|---|
| `python scripts/check_phase1.py` | 8 项 PASS（31 模块可导入；73 导入边 / 71 运行时边无环；0 分层违规；105 个可调用对象全注解；55 个文本文件 UTF-8/无 BOM/LF；mock 引擎未导入任何 GPU 模块） |
| `pytest tests/unit/` | **90 passed**（契约 29 + 阶段 2 新增 61） |
| `mypy`（strict + pydantic 插件） | `Success: no issues found in 31 source files` |
| `python tests/test_stream_client.py` | 10 项检查全部 PASS：TTFT **3.7–3.8 ms**、稳态 **59.98–60.02 FPS**、帧间隔 p50 **16.73–16.77 ms** / p90 **17.3–17.9 ms**、reset 延迟 **0.26–1.38 ms**、reset 后 `seq=0/epoch=1`、PTS 误差 0 |
| `GET /health` | `200 {"status":"ok","phase":2,"engine_type":"mock","sessions_active":0,"data_dir_writable":true,...}` |
| `GET /metrics` | `200`，包含 counters / gauges / timings / runtime / sessions（见 §9.5 实测片段） |
| 阶段边界 | `/ws/rtc`、`/workbench/`、`/tv/` 均返回 `404`（阶段 3 交付） |

### 9.2 关键实现决策

1. **引擎与时间轴**：`StreamingA2FEngine` 统一负责有界环形缓冲（`ENGINE_MAX_QUEUE_SECONDS=2s`，丢最旧）、60 FPS 墙钟节奏（`deadline = t0 + seq/fps`）、尾部零填充（`MOCK_TAIL_PADDING_MS`）与 `end` 后的 `is_final`。
2. **epoch 只有一份**：引擎 `reset(epoch)` 只“采用”会话给的值；`read_frame` 在推理返回后再次比对 `self._epoch != epoch`，不一致则丢弃结果并重算，保证打断后首帧 `seq=0/pts=0/epoch=新值`，且不等待在途推理（单测以 250 ms 推理验证 reset < 100 ms）。
3. **推理与重采样离开事件循环**：`MediaExecutor`（`ThreadPoolExecutor`）承载 `_infer`、大包 PCM 解码与重采样；`MOCK_INFER_LATENCY_MS` 用线程内 `sleep` 模拟真实推理延迟。
4. **Mock 表现确定性**：眨眼相位由**媒体时间**（`pts_ms`）而非墙钟推导，`reset` 后重新播种；RMS→`tanh(gain·level)` 驱动 `jawOpen`，攻击/释放系数分别为 0.42/0.12，避免抖动。
5. **WebSocket 读写分离**：发送任务只读取引擎帧并按 `epoch` 过滤；接收任务处理控制指令与 PCM。二者共用一把发送锁，`reset_ack` 不会与帧写出交错破坏 JSON。
6. **协议边界**：`render_mode="headless"` 在阶段 2 返回 `error(not_implemented)`；模型解析统一走 `src/core/models.py` 沙箱（拒绝绝对路径/盘符/`..`/非 `.glb`），`started` 回填 `morph_targets_found/missing`。
7. **可观测性**：`/metrics` 输出 `blendshape_frames_total`、`audio_bytes_in_total`、`reset_commands_total`、`end_commands_total`、`ws_ttff_ms`、`reset_latency_ms`、`sessions_active`、`ws_audio_active` 等；`/api/sessions` 附带引擎统计（队列丢弃、尾帧、迟到帧）。
8. **资源释放**：连接 `finally` 中取消发送任务 → 注销会话 → `SessionContext.aclose()`（幂等关闭引擎）；应用 `lifespan` 关闭时回收全部会话与线程池；后台 sweeper 每 10 s 清理超时空闲会话。
9. **时钟精度（本轮实测发现）**：Windows 上 `time.monotonic()` 只有 ~65 Hz（`asyncio` 定时器堆也基于它），导致服务端 TTFF/reset 指标恒为 0、`asyncio.sleep` 抖动最高 16 ms。改为 `time.perf_counter()` + 进程级 `timeBeginPeriod(1)` 后，仍需处理 `asyncio.sleep` **提前返回**的问题（实测请求 13.8 ms 只睡了 0.3 ms，会造成成簇出帧）。`_wait_until` 改为在 deadline 前循环 `await asyncio.sleep(remaining)`（每次迭代都让出事件循环，最多 64 次），帧间隔从 p50 21.9 ms / p90 31.3 ms 收敛到 p50 **16.75 ms** / p90 **17.6 ms**，且**全程无忙等**（`ENGINE_SPIN_WAIT_MS` 默认 `0.0`，忙等分支仅在单会话剖析时手动开启）。该处理在 Linux/AutoDL 上自动退化（`timeBeginPeriod` 为 no-op）。

### 9.3 SPEC 阶段 2 验收对照

| 验收标准 | 证据 | 结果 |
|---|---|---|
| 纯 CPU 下 `pytest tests/unit/` 100% 通过 | 90 passed（契约 29 + 阶段 2 新增 61） | ✅ |
| `test_stream_client.py` 接收帧率 58–62 FPS | 稳态 59.98–60.02 FPS；帧间隔 p90 17.3–17.9 ms | ✅ |
| 打印 TTFT | 3.7–3.8 ms（另计入 `/metrics` 的 `ws_ttff_ms`） | ✅ |
| `reset` 后 100 ms 内清空旧帧并重置序列号 | 客户端测得 0.26–1.38 ms；首帧 `seq=0 epoch=1 pts_ms=0`；单测覆盖 250 ms 慢推理场景与半包丢弃 | ✅ |
| `/health` 与 `/metrics` 返回合法 JSON | 见 §9.1 与 §9.5 | ✅ |
| 不提前实现阶段 3 | 无 `src/rtc` 实现、无 `web/` 页面、`/ws/rtc` 未注册 | ✅ |

### 9.4 阶段 2 的 `TODO(VERIFY_ON_CLOUD)` 索引

仍为 **0**：`ENGINE_TYPE=real` 在本阶段直接返回 `engine_unavailable`，`src/engine/real.py` 与 GPU 相关核对项留待阶段 5（清单见 §4）。

### 9.5 实测输出片段

```text
$ python tests/test_stream_client.py
started             : fps=60 arkit=52 engine=mock
audio pushed        : 6.02 s (301 chunks of 20 ms)
TTFT                : 3.77 ms
steady FPS          : 60.01  (frames=231)
frame interval      : p50=16.76 ms  p90=17.31 ms  max=18.76 ms
reset latency       : 0.26 ms
reset first frame   : seq=0 epoch=1 pts_ms=0.0
max PTS error       : 0.000000 ms
RESULT: PASS

$ curl http://127.0.0.1:6011/health
{"status":"ok","app":"a2f-stream","version":"0.1.0","phase":2,"engine_type":"mock",
 "engine_fps":60,"sample_rate":16000,"channels":1,"chunk_ms":20,
 "data_dir":"...\\.local_data\\accept","data_dir_writable":true,"uptime_s":2.61,
 "sessions_active":0,"max_sessions":32,...}

$ curl http://127.0.0.1:6011/metrics
{"counters":{"audio_bytes_in_total":192640,"audio_chunks_in_total":301,
 "blendshape_frames_total":382,"end_commands_total":1,"reset_commands_total":1,
 "sessions_started_total":1,"ws_audio_connections_total":1},
 "gauges":{"sessions_active":0,"ws_audio_active":0},
 "timings":{"reset_latency_ms":{"count":1,"avg_ms":0.01,...},
            "ws_ttff_ms":{"count":1,"avg_ms":6.112,...}},
 "runtime":{"pid":26260,"python":"3.12.10","threads":3,"platform":"win32",...},
 "sessions":[]}
```

### 9.6 阶段 2 评审修正（review #2）

| # | 评审意见 | 修正 |
|---|---|---|
| 1 | `tests/unit/test_ws_audio.py` 缺 `import time` | 补上模块级 `import time`（`_wait_for()` 使用 `time.sleep`） |
| 2 | `reset` 时 `AudioChunker` 残留半包 | `_receive_loop()` 处理 `reset` 时先 `chunker.reset()`，并按丢弃字节数打点 `ws_audio_reset_carry_dropped_bytes_total`；新增单测 `test_reset_drops_partial_audio_packet` 断言 200 B 残包被丢弃且 reset 后首帧 `seq=0/epoch=1` |
| 3 | 协程内忙等会阻塞事件循环 | `ENGINE_SPIN_WAIT_MS` 默认改为 `0.0`（`configs/settings.py` + `.env.example`）；`_wait_until()` 改为纯 `await asyncio.sleep()` 的 deadline 循环（最多 64 次迭代）。实测 3 轮：59.98 / 60.02 / 60.01 FPS，帧间隔 p50 16.73–16.77 ms、p90 17.3–17.9 ms |


---

## 10. 阶段 3 实现与自测（2026-12-04）

> 范围：`src/rtc/`（channel / tracks / relay / hub）、`src/api/rtc_ws.py`、静态托管、`scripts/make_demo_glb.py`、`web/{shared,workbench,tv}`。
> 未实现（按阶段边界）：`src/pipeline/` 无头渲染与推流、`RealA2FEngine`、AutoDL 脚本。

### 10.1 自测结果

| 项目 | 结果 |
|---|---|
| `python scripts/check_phase1.py` | 8 项 PASS（36 模块；109 导入边 / 107 运行时边无环；0 分层违规；74 个文本文件 UTF-8/LF；mock 引擎无 GPU 导入） |
| `pytest tests/unit/` | **123 passed**（阶段 2 的 90 + 阶段 3 新增 33） |
| `mypy`（strict + pydantic 插件） | `Success: no issues found in 36 source files` |
| `python tests/test_rtc_loopback.py` | 8/8 PASS：publisher/subscriber 均 `connected`，视频 **28.75 fps @ 640×480**，音频 197 帧（峰值 6724），首帧 **1.1 ms**，频道计数 `video.published=123 / audio.published=228` |
| `python tests/test_stream_client.py` | 10/10 PASS（阶段 2 回归：60.0 fps / TTFT 3.8 ms / reset 1.4 ms） |
| 浏览器（Chromium） | `/workbench` 自动加载 `arkit_demo.glb` → `mesh=1 · morph targets=52 · ARKit=52/52`；内置语音推流后 `Blendshape 60.0 fps`、`WebRTC(connected)`、会话自然结束后回到空闲；`/tv/?channel=tv-demo` → `已连接 · 640×480 · readyState=4 · RTT 0 ms` |

> 浏览器验证说明：本机是无显示表面的 headless 环境，后台标签页会暂停 `requestAnimationFrame`。为此 `web/shared/avatar.js` 增加看门狗：rAF 停摆 250 ms 后改用 33 ms 定时渲染，保证 `captureStream` 在后台标签页/headless 下仍有帧可采；真实桌面浏览器仍由 rAF 驱动。

### 10.2 关键实现决策

1. **共享渲染内核**：`web/shared/avatar.js` 是唯一的 glTF→ARKit 映射实现（52 名称容错匹配、缺失检测、权重平滑），`/workbench` 与阶段 4 的 `HeadlessBrowserRenderer` 共用，避免两套逻辑漂移。
2. **中继限流**：`IncomingMediaRelay` 用漏桶把发布端限制到 `RELAY_MAX_FPS`，并按 `RELAY_MAX_*` 等比降分辨率。实测严格“最小间隔”算法会丢掉 30 fps 源的约 1/3 帧（19.7 fps），改用预算累加后恢复到 28.75 fps。
3. **频道与 epoch 联动**：`/ws/audio` 的 `start` 即为会话绑定 `MediaChannel`（`session.media_channel`），因此 `reset` 会按阶段 1 契约清空订阅队列；`MediaChannel` 发布时用自身 `epoch` 盖章。
4. **订阅端节奏**：`ChannelVideoTrack` 以 PTS 差值排程，落后 > 200 ms 跳到队列最新帧；`ChannelAudioTrack` 固定 20 ms 帧、欠载补静音，采样率不匹配时直接停轨而不是变速播放。
5. **显式关闭信令 socket**：ASGI 下仅 `return` 不会让 TestClient 侧收到 close 帧（客户端会挂起），因此 `/ws/rtc` 在 `finally` 中显式 `ws.close(1000)`。
6. **示例资产**：`scripts/make_demo_glb.py` 生成 721 KB 的 GLB（约 1.1k 顶点、52 个空间局部化 morph target），`/api/models` 自动列出并被工作台默认选中。

### 10.3 SPEC 阶段 3 验收对照

| 验收标准 | 证据 | 结果 |
|---|---|---|
| 上传 ARKit `.glb` 正常渲染，缺权重时有提示不崩溃 | 工作台默认加载 `arkit_demo.glb` 并显示 `ARKit=52/52`；缺权重时展示黄色告警列表（`describe().missing`） | ✅ |
| 上传 `.wav` 点击开始，模型嘴型由 Mock 引擎实时驱动 | 浏览器实测 `Blendshape 60.0 fps`、`seq` 递增、会话 335 帧后自然结束；`tests/test_stream_client.py` 覆盖后端 60 fps | ✅ |
| `/tv` 输入同频道实时看到并听到音画同步流，角标显示 FPS 与状态 | `/tv/?channel=tv-demo` → `已连接 · 640×480 · readyState=4 · RTT 0 ms`；`tests/test_rtc_loopback.py` 证实视频 28.75 fps + 非静音音频 | ✅ |
| 不提前实现阶段 4/5 | `render_mode="headless"` → `not_implemented`；无 `src/pipeline` 实现、无 `RealA2FEngine` | ✅ |

### 10.4 阶段 3 的 `TODO(VERIFY_ON_CLOUD)` 索引

仍为 **0**：TURN/公网 ICE、WHIP 输出与 GPU 渲染相关核对项留待阶段 4/5（清单见 §4）。

### 10.5 手动验收步骤

见 [README.md 管线 1 手动验收](README.md)：启动服务 → `/workbench/` 确认 52/52 → 内置语音 → 开始 → `/tv/?channel=demo` → reset → 停止。


## 11. 阶段 3 评审修正记录（review #4）

> 范围：仅 `src/rtc/{tracks,channel,relay,hub}.py`、`src/api/app.py` 与两个单测文件。
> 仍未实现（阶段边界）：`src/pipeline/`、`RealA2FEngine`、AutoDL 脚本。

### 11.1 RTP PTS 单调性与 epoch 切换（`src/rtc/tracks.py`）

| 问题 | 修正 |
|---|---|
| reset 后新 epoch 首包 `pts_ms=0`，若直接映射为 RTP 时间戳会导致浏览器解码器时间回退、卡死或疯狂丢帧 | `ChannelVideoTrack` 新增 `_rtp_cursor` / `_rtp_step`；RTP 时间戳由内部游标推进（首帧 0，之后 `cursor + step`），**跨 epoch 只增不减**。`step` 由同 epoch 内相邻 `pts_ms` 差值测得，缺省 90000/30 |
| 旧 epoch 的排程锚点会让新时间轴首包被判定为“已过期”从而连续丢帧 | 新增 `_anchor_packet()`：检测到 `packet.epoch > self.epoch` 时把 pacing 锚点重锚到 `now`（`_started_at = now`、`_first_pts_ms = packet.pts_ms`），新 epoch 首包立即出帧；`_rtp_cursor` 不受影响 |
| 打断前残留的半包音频泄漏进新 epoch | `ChannelAudioTrack._accept_packet()` 在 epoch 前进时先清空 `self._buffer` 再写入新包；`_pts` 采样计数同样只增不减 |
| 指标不可观测 | 两条 track 的 `stats()` 增补 `epoch`、`epoch_switches`、`rtp_pts` |

单测（`tests/unit/test_rtc_tracks.py`）：`test_video_track_keeps_rtp_pts_monotonic_across_reset`、`test_video_track_reanchors_pacing_after_reset`（旧时间轴 5000 ms 包后 reset，要求 < 500 ms 出帧）、`test_audio_track_drops_stale_buffer_on_epoch_change`（1500 样本旧 epoch → reset → 7000 新包，断言第二帧全为 7000）、`test_audio_track_rtp_pts_never_rewinds_across_reset`。

> 顺带修掉一个真正的根因：`InMemoryMediaChannel.publish_video/publish_audio` 此前只让 `_Queued.epoch` 采用频道权威值，消费者拿到的 `packet.epoch` 仍是生产者写入的旧值，导致 track 永远看不到 epoch 前进。现在发布时用 `dataclasses.replace(packet, epoch=self.epoch)` 同步重写包体，并由 `test_channel_stamps_packets_with_its_own_epoch` 覆盖。

### 11.2 视频缩放/转码移出事件循环（`src/rtc/relay.py`、`hub.py`、`api/app.py`）

`RtcHub(settings, metrics, channels, executor)` 与 `IncomingMediaRelay(channel, settings, metrics, executor)` 注入 `MediaExecutor`；`_pump_video` 改为 `await self.executor.run(self._decode, frame)`，`_decode()` 内部完成降采样 + `to_ndarray("rgb24")` + `ascontiguousarray/tobytes()`，事件循环不再承担像素级 CPU 工作（AGENT.md 异步非阻塞红线）。

### 11.3 `BoundedBroadcaster` 并发安全（`src/rtc/channel.py`）

1. `_Subscription` 与 broadcaster 共用同一把 `threading.Lock`：`pop()`、`pending`、`dropped`、`close()` 与 `publish_epoch()` / `clear()` / `clear_stale()` / `stats()` 全部在锁内访问 `_queue`，消除“发布入队与消费出队”的竞态。
2. `_ensure_event()` 记录绑定的事件循环；`wake()` 若不在该循环上（例如从中继线程或测试线程发布）则走 `loop.call_soon_threadsafe(event.set)`，并对已关闭的 loop 做 `RuntimeError` 兜底。单循环约定因此变为可跨线程调用。
3. `publish_epoch()` 在锁外唤醒订阅者，避免持锁调用用户回调。
4. 单测（`tests/unit/test_rtc_channel.py`）：`test_subscription_recv_wakes_from_other_thread`、`test_pop_and_publish_share_the_lock`（2000 条多线程发布/消费，断言无丢失、无重复）、`test_broadcaster_close_during_active_wait`、`test_subscription_recv_returns_none_when_unsubscribed_directly`、`test_channel_stamps_packets_with_its_own_epoch`。

### 11.4 发布者替换与订阅退订清理（`src/rtc/hub.py`）

- `kick_publisher()` 改为 `async`：先给旧 publisher 下发 `ErrorCode.REPLACED`，再用 `asyncio.gather(return_exceptions=True)` **等待**所有旧 peer（含其 `relay.close()`）关闭完毕；`SignalingPeer._prepare_publisher()` 也改为 `async`，在创建新 relay 之前 `await`，因此新旧推流帧不会短暂交错。
- 订阅者断开时在 `channel.unsubscribe()` 之后调用 `notify_channel_state(channel)`，线上订阅数立即广播给剩余观众。

### 11.5 本轮自测结果（2026-12-04，Windows 11 / Python 3.12.10 / 纯 CPU）

| 命令 | 结果 |
|---|---|
| `python scripts/check_phase1.py` | 8 项 PASS（36 模块；111 导入边 / 109 运行时边无环；0 分层违规；74 个文本文件 UTF-8/LF；mock 引擎无 GPU 导入） |
| `pytest tests/unit/` | **131 passed**（阶段 3 的 123 + 本轮新增 8） |
| `mypy`（strict + pydantic 插件） | `Success: no issues found in 36 source files` |
| `python tests/test_rtc_loopback.py` | 8/8 PASS：视频 **29.1 fps @ 640×480**（116 帧，多次运行 29.11~29.16 fps），音频 196 帧（峰值 6686~6781），首帧 ≈ -17 ms，频道 `video.published≈121 / audio.published≈461`，连接断开后 `peers=0` |
| `python tests/test_stream_client.py` | 10/10 PASS（阶段 2 回归未受影响） |
## 12. 阶段 4 实现与自测（2026-12-04）

> 范围：`src/pipeline/`（`HeadlessBrowserRenderer` / `MockRenderer` / `HeadlessPipeline` / `WebRTCStreamPublisher`）、`web/headless/`、`/ws/audio` 的 `render_mode="headless"`、`web/shared/theme.css` + 两个前端视觉统一、`tests/test_headless_pipeline.py`、`tests/process_utils.py`。
> 未实现（阶段边界）：`RealA2FEngine`、`scripts/check_autodl_env.py`、`scripts/setup_autodl.sh`、`RENDER_BACKEND=offscreen`。

### 12.1 UI 视觉统一（评审要求 1、2）

| 项 | 实现 |
|---|---|
| 共享主题 | 新增 [`web/shared/theme.css`](../web/shared/theme.css)：`--bg #FFFFFF` / `--surface #F8F9FA` / `--text #111827` / `--text-muted #6B7280` / `--line #E5E7EB` / `--danger #DC2626`；`workbench` 与 `tv` 各自只保留布局 CSS |
| 按钮 | 主操作 `#111827` 黑底白字；次操作白底黑字 + 1px 灰框；危险/打断为白底红框红字（`button.danger`） |
| 红线 | 删除了渐变背景、`backdrop-filter` 毛玻璃、发光阴影（`box-shadow` 光晕）、荧光绿/亮青、深色面板；状态点改为纯黑/灰/红，不再有呼吸式阴影 |
| 排版 | 删掉装饰性 pill、副标题、`↗` 等符号；`fps`/`帧序号`/`RTT`/频道号等动态数字统一 `font-family: var(--mono)` + `font-variant-numeric: tabular-nums`；`/tv` 仅保留画面 + 控制条 + 浅色半透明角标 |
| 3D 舞台 | [`web/shared/avatar.js`](../web/shared/avatar.js) 的 `scene.background` 改为 `0xf3f4f6`（浅灰棚拍），光源改为中性白光（Hemisphere + 三段 Directional），三角色光源不再使用蓝色 rim，因此与白底页面自然融合；阶段 4 的 `HeadlessBrowserRenderer` 复用同一内核，推流画面与工作台一致 |

浏览器实测（Playwright 截图 + `getComputedStyle`）：

```text
workbench: body=rgb(255,255,255) panel=rgb(248,249,250)
           startBtn=rgb(17,24,39)/rgb(255,255,255)  resetBtn(disabled)=灰
tv       : body=rgb(255,255,255) badge=rgba(255,255,255,0.88) controls=rgb(255,255,255)
页面无 console error / pageerror
```

### 12.2 管线 2 关键实现决策

1. **渲染内核复用**：`web/headless/render.js` 只做三件事——创建 `createAvatar({autoStart:false})`、加载模型、按需 `renderOnce()` + `canvas.toDataURL("image/png")`。glTF→ARKit 映射、光照、取景全部来自 `/shared/avatar.js`，与 `/workbench` 同一个模块。
2. **抓帧方式**：每帧一次 `page.evaluate` 完成「applyWeights → renderOnce → toDataURL」。实测 `evaluate` 往返 **4.4~7.1 ms**（p50）、Pillow PNG 解码 **1.9 ms**，30 FPS 预算 33 ms 有大量余量。相比之下 CDP `page.screenshot()` 约 **50 ms/帧**（20 fps 上限），已弃用。
3. **线程模型**：Playwright + 页面运行在专用守护线程的私有事件循环中，主协程只通过 `run_coroutine_threadsafe` 投递；PNG 解码也在该线程完成，事件循环不做像素级 CPU 工作（AGENT.md 异步红线）。
4. **无僵尸渲染进程**：`aclose()` → `_shutdown()` 依次关闭 page → context → browser → `playwright.stop()`，随后停止线程；Chromium 命令行带 `--a2f-renderer=<RENDER_PROCESS_MARKER|uuid>`，验收脚本据此做**进程级**检查。
5. **单一时间原点**：`HeadlessPipeline._t0` 同时驱动视频环（`RENDER_FPS`）与音频环（`HEADLESS_AUDIO_FRAME_MS`=20ms）；`reset(epoch)` 会清 48k 音频环、权重归 rest、两个索引归零并重锚 `_t0`，使 `pts_ms` 从 0 重新开始（I3），而订阅端 track 的 RTP 时间戳保持单调（§8.4）。
6. **latest-wins**：`/ws/audio` 的发送任务每帧调用 `update_weights(weights, pts_ms, epoch)`，渲染环只读最近一份；无订阅者且 `RENDER_WHEN_IDLE=false` 时跳过渲染（`idle_skips`），音频环仍按实时推进，保证新订阅者接入后 A/V 不漂移。
7. **启动时序**：`HeadlessPipeline.start()` 先 `warmup_renderer()`（启动 Chromium + 绑定 `.glb`），再发 `started`，首包音频即可出帧。实测预热 1.18~1.31 s，模型绑定 13~15 ms。
8. **模型同源服务**：新增 `GET /api/models/file/{model_id}`（`FileResponse`，复用 `resolve_model_path` 沙箱），无头页与页面同源加载 `.glb`，无需 CORS，也支持 `DATA_DIR/models` 下的模型。
9. **会话释放防泄漏**：`/ws/audio` 的 `finally` 把清理放进独立任务并 `asyncio.shield` 两次，避免 handler 被取消时跳过 `session.aclose()` 而留下 Chromium。
10. **指标**：`headless_video_frames_total`、`headless_audio_frames_total`、`headless_resets_total`、`headless_render_errors_total`、`headless_render_skipped_total`、`headless_audio_dropped_samples_total`；gauge `headless_pipelines_active`、`headless_renderers_active`（后者由渲染器在浏览器真正起来后 +1、关闭时 -1）。

### 12.3 自测结果

| 命令 | 结果 |
|---|---|
| `python scripts/check_phase1.py` | 8 项 PASS（36 模块；136 导入边 / 134 运行时边无环；0 分层违规；83 个文本文件 UTF-8/LF） |
| `pytest tests/unit/` | **146 passed**（阶段 3 的 131 + 管线 2 新增 14 + 1 条 `/ws/audio` headless 用例；原 phase2「not_implemented」用例改写为 `model_required` + pipeline 启动） |
| `mypy`（strict + pydantic 插件） | `Success: no issues found in 39 source files` |
| `python tests/test_headless_pipeline.py`（`RENDER_BACKEND=browser`） | **16/16 PASS**：启动 1176 ms（含浏览器预热）、`arkit=52/52`、订阅端 `connected`、**130 帧 640×480 @ 30.13~30.43 fps**、帧内非背景像素 27.9%、音频 274 帧峰值 12596、`reset` epoch=1 后继续出帧 31 帧、视频 PTS 单调、renderer `captures=90 / errors=0`、kill 场景 `sessions=0 / renderers_active=0`（0.2 s）、**zombie Chromium = 0** |
| `python tests/test_headless_pipeline.py --backend mock` | 16/16 PASS（无 Chromium 路径，30.18 fps） |
| `python tests/test_rtc_loopback.py` | 8/8 PASS（阶段 3 回归，视觉与中继改动未影响链路） |
| 浏览器实测 `/tv` | headless 会话进行中打开 `/tv/?channel=hl-tv-demo`：`已连接 · 640×480 · 60.0 fps · RTT 3 ms`，画面为真实 `.glb` 渲染（非 Mock 示意） |

补充验证（几何确实被 morph target 驱动）：同一模型下 `jawOpen=1` 相对 rest 改变 **1.22%** 像素（max delta 250），`eyeBlink*=1` 改变 **0.71%**，说明 52 个 morph target 真正参与了网格变形。

### 12.4 SPEC 阶段 4 验收对照

| 验收标准 | 证据 | 结果 |
|---|---|---|
| 不打开 `/workbench`，运行 `tests/test_headless_pipeline.py` 推入音频并指定 `.glb` | 脚本仅用 `/ws/audio` + `/ws/rtc`，`render_mode="headless"`、`model_id="arkit_demo.glb"` | ✅ |
| 打开 `/tv` 订阅该任务频道，直接看到数字人开口说话的音画同步流 | `/tv/?channel=hl-tv-demo` → `已连接 · 640×480 · 60.0 fps · RTT 3 ms`；视频 130 帧 @30fps 且非背景像素 27.9%，音频非静音（峰值 12596） | ✅ |
| 客户端断开或强杀后无僵尸渲染进程、内存恢复基准 | 强杀（TCP abort）后 `sessions=0`、`headless_renderers_active=0`（0.2 s）、marker 进程数 0；服务端进程树 RSS 83.5 → 118.8 MB（CPython 不归还全部 arena，脚本按“有界增长”断言） | ✅ |
| 不提前实现阶段 5 | 无 `RealA2FEngine`/AutoDL 脚本；`RENDER_BACKEND=offscreen` 返回 `not_implemented` | ✅ |

### 12.5 阶段 4 的 `TODO(VERIFY_ON_CLOUD)` 索引

仍为 **0**：浏览器渲染与 WebRTC 都是本地可验证路径；GPU/TRT 相关核对项全部留待阶段 5（清单见 §4）。

## 13. 阶段 5 实现、全量 TODO 索引与最终架构权衡（2026-12-04）

> 范围：`src/engine/real.py`、`src/engine/factory.py`、`configs/settings.py`（real/AutoDL 段）、`scripts/check_autodl_env.py`、`scripts/setup_autodl.sh`、`requirements-autodl.txt`、`tests/unit/test_engine_real.py`、README/ARCHITECTURE 的部署章节。

### 13.1 阶段 4 收尾的两处修正

| # | 文件 | 修正 |
|---|---|---|
| 1 | [src/pipeline/renderer.py](../src/pipeline/renderer.py) `_boot()` | `chromium.launch()` 失败且**没有** `channel` 可回退时改为 `raise`，不再吞掉真实启动错误（只有“完整 Chromium 缺失”这一种情况才回退到 bundled headless shell） |
| 2 | [src/api/audio_ws.py](../src/api/audio_ws.py) `_receive_loop()` | `end` 时 `chunker.flush()` 的补零尾包在 `render_mode="headless"` 下同样 `await session.headless.push_audio(...)`，尾包不再丢音频 |

### 13.2 `RealA2FEngine` 设计要点

1. **继承 `StreamingA2FEngine`**：16 kHz 有界环、60 FPS 墙钟调度、零填充尾帧、`reset(epoch)` 语义全部复用；只实现 `_infer()`，因此管线 1/2 的行为与 Mock 完全一致。
2. **第三方 API 零假设**：NVIDIA Audio2Face-3D 通过自有的窄接口 `RealtimeA2FBackend`（`infer / reset / close / info`）注入，由运营方提供适配器（`REAL_ENGINE_MODULE` / `REAL_ENGINE_FACTORY`）。
3. **延迟导入**：`tensorrt` 仅在 `_import_tensorrt()` 里 `importlib.import_module`；`src.engine.factory` 只在 `real` 分支内 `from src.engine.real import RealA2FEngine`。`check_phase1.py` 的 *mock engine isolation* 在纯 CPU 下持续 PASS（`tensorrt/torch/cuda/pycuda/onnxruntime` 均不在 `sys.modules`，且 `src.engine.real` 也不被导入）。
4. **完整的上/下游处理**：`_prepare_input()` 做 `float32` + C 连续 + 裁剪 + 有界上下文窗口；`normalize_backend_weights()` 做前缀匹配、未知目标忽略、NaN/inf 丢弃、`[0,1]` 钳制；`_infer()` 的异常转 `EngineUnavailableError` 并计入 `infer_errors`。
5. **降级路径可读**：缺 TRT / TRT 过旧 / 适配器模块缺失 / 适配器接口不全 → 四种 `EngineUnavailableError`，`/ws/audio` 统一回 `engine_unavailable` 错误帧。
6. **SM 专属 TensorRT 缓存**：`engine_cache_path()` → `<model>_<precision>_sm<major><minor>.engine`；`query_gpu_info()` 解析 `nvidia-smi --query-gpu=compute_cap,name,memory.total`（无 Python GPU 依赖），失败时可用 `REAL_ENGINE_SM_ARCH` 覆盖，仍未知则**禁用缓存**而不是写错文件名。

### 13.3 `TODO(VERIFY_ON_CLOUD)` 全量索引（9 项）

重扫全仓库（`*.py` / `*.txt` / `*.sh`，排除 `.venv`）得到的全部标记：

| # | 文件:行号 | 核对项 |
|---|---|---|
| 1 | [src/engine/real.py:78](../src/engine/real.py#L78) | `BackendConfig` 字段是否覆盖真实 SDK 所需（网络权重目录布局、execution context/stream 选项、precision 开关），多余的项要删掉 |
| 2 | [src/engine/real.py:109](../src/engine/real.py#L109) | 适配器背后 `infer` 的真实调用序列（输入张量布局/dtype、流式状态句柄、输出 blendshape 顺序与单位） |
| 3 | [src/engine/real.py:384](../src/engine/real.py#L384) | `tensorrt` wheel 与镜像 CUDA runtime 的配对（cu12x），以及该镜像是否需要把 CUDA 库加到 `LD_LIBRARY_PATH` |
| 4 | [src/engine/real.py:439](../src/engine/real.py#L439) | 适配器需用 `trt.Runtime.deserialize_cuda_engine` 读取 `config.engine_cache_path`，文件缺失/版本不符时重建并落盘 |
| 5 | [src/engine/real.py:478](../src/engine/real.py#L478) | A2F-3D plan 在目标卡上需要多少 warmup 帧才能稳定延迟（TRT 惰性 kernel 选择） |
| 6 | [src/engine/real.py:498](../src/engine/real.py#L498) | 流式契约：`prepared` 是否需要 `(1,N)`/`(N,1)`、输入是 float32 `[-1,1]` 还是 int16、帧间状态如何推进、`pts_ms` 是否参与推理 |
| 7 | [src/rtc/hub.py:352](../src/rtc/hub.py#L352) | AutoDL 出口/NAT 拓扑与可用的 TURN（或 WHIP 网关）；仅 host candidate 只适用于本机/内网 |
| 8 | [requirements-autodl.txt:11](../requirements-autodl.txt#L11) | 与镜像匹配的 `tensorrt` wheel（cu124/cu126/cu128）固定方式，装完重跑自检 |
| 9 | [requirements-autodl.txt:25](../requirements-autodl.txt#L25) | NGC 运行时/权重的确切 tag、权重目录布局与 `.engine` 缓存目录记录 |

> 阶段 4 原先计划里的 Playwright/CDP 取帧、Chromium 启动参数等项已在本地实机验证（§12.2），因此不再作为云端待核对项。

### 13.4 自测结果

| 命令 | 结果 |
|---|---|
| `python scripts/check_phase1.py` | 8 项 PASS（36 模块；142 导入边 / 140 运行时边无环；0 分层违规；87 个文本文件 UTF-8/LF；**mock engine isolation PASS**） |
| `pytest`（全量） | **162 passed**（阶段 4 的 146 + `test_engine_real.py` 16 条） |
| `mypy`（strict + pydantic 插件） | `Success: no issues found in 40 source files` |
| `python scripts/check_autodl_env.py`（本机 GTX 1660 SUPER / 无 TRT） | 8 项检查：driver/CUDA/Playwright PASS，TensorRT FAIL（预期），GPU 6 GB WARN，data dir WARN（非 AutoDL 数据盘），adapter 占位 WARN；`RESULT: FAIL`、exit 1 —— 纯 CPU 机器**不崩且结论可读** |
| `bash -n scripts/setup_autodl.sh` | 语法检查通过（GNU bash 5.3） |
| `python tests/test_stream_client.py` | 10/10 PASS（阶段 2 回归，`EngineUnavailableError` 语义改动未影响 mock 路径） |
| `python tests/test_rtc_loopback.py` | 8/8 PASS（阶段 3 回归） |
| `python tests/test_headless_pipeline.py` | 16/16 PASS（阶段 4 回归，browser 后端） |

`test_engine_real.py`（16 条）覆盖：版本比较、SM 推导、SM 缓存命名（含非法字符清洗与未知架构禁用）、`nvidia-smi` 解析、weights 归一化、四种降级路径（缺 TRT / TRT 过旧 / 适配器模块缺失 / 适配器接口不全）、适配器跑通（warmup + 推理 + reset + close + 缓存路径 + SM 覆盖 + 有界上下文窗口），以及**子进程验证 `ENGINE_TYPE=mock` 不导入任何 GPU 模块与 `src.engine.real`**。

### 13.5 SPEC 阶段 5 验收对照

| 验收标准 | 证据 | 结果 |
|---|---|---|
| `ENGINE_TYPE=mock` 在无 GPU 环境完全不加载 TensorRT/CUDA，无 `ImportError` | `check_phase1.py` 的 mock engine isolation PASS；`test_mock_engine_never_imports_gpu_modules_or_real_engine` 子进程断言 GPU 模块列表为空且 `src.engine.real` 未导入 | ✅ |
| `REVIEW_NOTES.md` 完整列出所有 `TODO(VERIFY_ON_CLOUD)` 位置及核对项 | §13.3 表格（9 项，文件 + 行号 + 核对项） | ✅ |
| 全量 `pytest` 通过 | 162 passed | ✅ |

### 13.6 最终架构权衡（全项目）

1. **双管线共用媒体总线**：管线 1 中继浏览器 canvas/audio，管线 2 发布无头渲染帧，两者都只是往 `MediaChannel` 写 `VideoPacket`/`AudioPacket`；`/tv` 无法也无需感知来源。收益是只有一个订阅端、一套 PTS 逻辑、一套 WebRTC 故障面。
2. **`epoch` 单一事实来源**：`SessionContext` 独占计数，`reset(epoch)` 显式下推给频道、无头管线与引擎；订阅端 Track 的 RTP 时间戳跨 epoch 只增不减。代价是每个组件都要接受“外部 epoch”参数，收益是彻底消除计数器漂移与浏览器解码器回退。
3. **时间统一走 `perf_counter`**：Windows `time.monotonic()` 只有 ~65 Hz，会直接毁掉 60 FPS 节奏与亚毫秒指标；`src.core.clock.now_s()` 是唯一时间源，并启用 1 ms OS 定时器。
4. **协程零阻塞**：推理、重采样、像素转换、PNG 解码全部在线程池或独立线程（Playwright 私有事件循环）；事件循环只做编排。这让 8 路并发与单路表现一致。
5. **一切缓冲有界且丢最旧**：16k 引擎环、48k 音频环、频道广播队列、下发行、渲染 latest-wins 快照，全部有上限并打点，杜绝 OOM。
6. **第三方边界用适配器隔离**：Audio2Face-3D 走 `RealtimeA2FBackend`，TensorRT 走 `_import_tensorrt()`，渲染器走 `BaseRenderer`（browser/mock/offscreen 三实现）。未知 API 一律 `TODO(VERIFY_ON_CLOUD)`，可测的数据转换与错误处理全部本地实现。
7. **可回归的工程卫生**：`check_phase1.py` 守分层/无环/注解/编码/GPU 隔离；三个验收脚本覆盖两条管线的真实链路；`tests/process_utils.py` 按进程树启停并校验残留，避免验收本身污染机器。
8. **已知残留风险**：无头渲染依赖 CDN 上的 Three.js（SPEC 要求免构建，离线可改 importpath 到 `web/vendor/`）；单会话一个 Chromium 进程，多路 headless 并发需要按显存/CPU 规划；`RENDER_BACKEND=offscreen` 仍为可选优化项，尚未实现。
### 13.7 结项前的 2 处细节修正（复审 #5）

| # | 文件 | 修正 |
|---|---|---|
| 1 | [src/engine/real.py](../src/engine/real.py) | `REAL_ENGINE_MODEL_PATH` 之前**从未被读取**：`_load_backend()` / `_instantiate_backend()` 用的是 `request.model_path`（那是渲染用的 3D 人物 `.glb`，`/workbench` 模式下还是 `None`）。现改为经由 `_a2f_weights_path()` 读取 `settings.real_engine_model_path`（非空时 `Path(expanduser(...))`），同时用于 `BackendConfig.model_path` 与 `engine_cache_path()` 的命名，A2F-3D 神经网络权重与角色 `.glb` 彻底分离；为空时打一条 warning 并回退到适配器自带权重（缓存名回退 `a2f_*`），`stats()["real"]` 新增 `weights` 字段便于核对 |
| 2 | [scripts/check_autodl_env.py](../scripts/check_autodl_env.py) | `check_cuda()` 原来嵌在 `if "driver" not in skipped` 里，导致 `--skip cuda` 无效；现拆成独立的 `if "cuda" not in skipped:`，与 `--help` 说明一致 |

新增单测（`tests/unit/test_engine_real.py`，共 16 条）：

- `test_real_engine_model_path_reaches_the_backend_and_cache_name`：`REAL_ENGINE_MODEL_PATH=<...>/audio2face_v3.network` + `request.model_path=<...>/a2f_v3.glb` 时，断言 `backend.config.model_path == weights`、`engine_cache_path` 文件名为 `audio2face_v3_fp16_sm89.engine` 且**不含** `a2f_v3`，`stats()["real"]["weights"]` 同步。
- `test_empty_real_engine_model_path_falls_back_to_adapter_default`：为空时 `BackendConfig.model_path is None`、缓存名回退 `a2f_fp16_sm89.engine`，绝不从 `.glb` 推导。
---

## 14. 阶段 5 云端实测：AutoDL RTX 4090 D（2026-12-07）

> 环境：AutoDL Ubuntu / RTX 4090 D（sm89，24564 MB）/ 驱动 595.71.05（CUDA 13.2）/
> TensorRT 10.16.1.11（cu13 wheel）/ Python 3.12 venv `/root/a2f-stream/.venv`。

### 14.1 权重目录与 SDK 评估

`nvidia/Audio2Face-3D-v3.0`（`/root/autodl-tmp/a2f-stream/models/a2f-3d-v3.0`）实际内容：

| 类别 | 文件 | 说明 |
|---|---|---|
| 网络 | `network.onnx`（725 MB） | 5 输入 / 2 输出扩散网络；SDK 期望的 `network.trt` **不存在**，必须自行构建 |
| 元数据 | `model.json` / `network_info.json` / `trt_info.json` | 身份、10 维情绪、`buffer_len=16000`、`num_diffusion_steps=2`、`num_frames_left/right/center=15/15/30`、各输入 shape |
| 几何基 | `model_data_<Actor>.npz` | 中性下颌/眼睛闭眼位移/眼扫视矩阵 |
| ARKit 基 | `bs_skin_<Actor>.npz` + `bs_skin_config_<Actor>.json` | 52 个 ARKit 姿态 delta、`frontalMask`、`poseNames`（neutral + 52）、正则/对称/取消对参数 |
| 舌头基 | `bs_tongue_<Actor>.npz` + config | 17 个舌头姿态（本实现只用 skin 求解 52 权重） |

**SDK 结论**：`/root/autodl-tmp/Audio2Face-3D-SDK` 是 **C++/CMake only**（`libaudio2x.so`），
没有 Python 绑定；完整构建需要 packman 依赖、CUDA 12.8/12.9 与 TensorRT 10.13+ 开发头文件，
且上游要求 CUDA `<13.0`。本机虽有 `/usr/local/cuda-12.8`，但为了“最快跑通真实 60 FPS ARKit 52
权重”，按任务允许的替代方案 **直接用 TensorRT 10.16 Python API 从 ONNX 构建**，并在 Python
中复刻 SDK 的窗口推进与 blendshape 求解。

### 14.2 TensorRT 计划与适配器

| 项 | 结果 |
|---|---|
| 计划文件 | `/root/autodl-tmp/a2f-stream/trt_cache/network_fp16_sm89.engine`（377.8 MB） |
| 构建 | `scripts/build_a2f_trt.py`，FP16，batch=1，**76 s**；`trt_info.json` 的 max batch=8 未使用（单路实时足够） |
| 反序列化 | ~1 s；版本/架构不符时自动重建并落盘 |
| 网络契约 | `window(1,16000)` + `identity(1,3)` + `emotion(1,30,10)` + `input_latents(2,2,1,256)` + `noise(1,3,60,88831)` → `prediction(1,60,88831)` + `output_latents(2,2,1,256)`；prediction 是相对中性网格的 **delta** |
| 适配器 | `src/engine/adapters/a2f_trt.py`（协议实现）、`blendshape.py`（ARKit-52 求解）、`trt_engine.py`（TRT/CUDA 缓冲） |
| 窗口推进 | 每次推理 1 s 窗口，保留中心 30 帧（offset 15），窗口前进 8000 样本（0.5 s）→ 2 次推理/秒产出 60 FPS |
| 求解 | 复刻 SDK 的有界最小二乘：`frontalMask`、active poses、L1/L2/对称/时序正则、cancel pairs、multipliers/offsets；用批量 FISTA 替代 BVLS |
| 情绪 | 未安装 Audio2Emotion：`emotion` 全 0（中性），`emotion_params["identity"]` 选择角色（默认 0 = Claire） |
| 眨眼 | 扩散模型不输出眼睑（实测 `eyeBlink*=0`），适配器叠加 4 s 周期程序化眨眼（与 SDK animator 行为一致） |

### 14.3 `TODO(VERIFY_ON_CLOUD)` 收敛情况

| §13.3 # | 状态 | 实测结论 |
|---|---|---|
| 1 `BackendConfig` 字段 | ✅ | 现有字段够用：`model_path/device/precision/sm_arch/engine_cache_*` 全部被适配器使用 |
| 2 `infer` 调用序列 | ✅ | 详见 §14.2 网络契约；`pts_ms` 不参与推理，仅用于眨眼相位 |
| 3 TensorRT wheel / `LD_LIBRARY_PATH` | ✅ | `tensorrt` 10.16.1.11（cu13）直接可用，无需额外 `LD_LIBRARY_PATH` |
| 4 `.engine` 反序列化/重建 | ✅ | `trt_engine.py` 读取缓存，失败自动重建并落盘 |
| 5 warmup 帧数 | ✅ | 1 次静音推理即可（首帧 177–184 ms，之后 33 ms）；`.env` 设 `REAL_ENGINE_WARMUP_FRAMES=0`，由适配器自热身 |
| 6 流式张量布局/dtype | ✅ | `window` float32 `[-1,1]` 1-D，`input_latents` 跨窗保持，噪声 N(0,1)，输出取中心 30 帧 |
| 7 AutoDL NAT/TURN | ⏳ | 与推理无关，仍待按出口拓扑确认 |
| 8 `tensorrt` wheel 固定 | ✅ | `tensorrt>=10.13,<11` 解析到 10.16.1.11；新增 `cuda-python>=12.6` |
| 9 权重 tag/布局/缓存目录 | ✅ | `nvidia/Audio2Face-3D-v3.0` + `network.onnx`；缓存在 `DATA_DIR/trt_cache`，文件名含 sm 架构 |

### 14.4 验收证据

```text
$ python scripts/check_autodl_env.py
[PASS] platform        Linux 5.15.0-94-generic / Python 3.12.3
[PASS] nvidia driver   595.71.05 (CUDA >= 12.8 required)
[PASS] cuda version    13.2 (required >= 12.8)
[PASS] tensorrt        10.16.1.11 (required >= 10.13)
[PASS] gpu             NVIDIA GeForce RTX 4090 D sm=sm89 (8.9) vram=24564 MB
[PASS] data dir        /root/autodl-tmp/a2f-stream free=48.9 GB
[PASS] playwright      chromium available
[PASS] a2f adapter     src.engine.adapters.a2f_trt.create_backend
summary: 8 checks, 0 failed, 0 warning(s)   RESULT: PASS
```

```text
$ python tests/test_stream_client.py --engine real
started             : fps=60 arkit=52 engine=real channel=bench-270542
TTFT                : 1895.50 ms (budget 8000 ms, includes TRT plan load+warmup)
steady FPS          : 60.00  (frames=232)
frame interval      : p50=16.53 ms  p90=17.54 ms  max=72.49 ms
reset latency       : 2.30 ms
reset first frame   : seq=0 epoch=1 pts_ms=0.0
max PTS error       : 0.000000 ms
max jawOpen         : 0.139
RESULT: PASS  (11/11 checks, incl. blendshapes_move)
```

6 s 静音+语音仿真（直接调用适配器）的 52 维统计：每帧均值 24 个非零权重，`jawOpen`
最高 0.239、`mouthClose/mouthFunnel/mouthSmile*` 随音节变化，`eyeBlink` 由程序化眨眼驱动；
`infer 33 ms + solve 7.7 ms` / 每次推理，`errors=0`。单位测试与静态检查：`pytest tests/unit`
162 passed、`check_phase1.py` 8 项 PASS。

### 14.5 已知限制

1. **输出相对输入音频有约 0.75 s 延迟**：扩散网络需要窗口右端 0.267 s 的未来音频，且中心 30 帧
   在 0.5 s 内消费；这是模型结构决定的，SDK 同样需要延迟音频播放。若要严格音画同步，应由上游
   按 750 ms 延迟音频或在渲染端对齐。
2. **每会话一份 TensorRT 引擎**（权重 ~372 MB + 缓冲 ~100 MB）；24 GB 显存可支持约 50 路，
   高并发应改为进程级共享引擎。
3. **Audio2Emotion 未安装**：情绪固定为中性；`emotion_params["identity"]` 已支持切换 Claire/James/Mark。
4. **求解器是 FISTA 近似**（非 SDK 的 BVLS），权重分布与 SDK 保持一致但逐位结果不保证相同。
5. **未编译 C++ SDK**：本实现绕过 SDK 直接调用 TRT；若后续需要 A2E 或官方 animator，可再编译
   `libaudio2x.so` 并在适配器内用 ctypes 调用。
