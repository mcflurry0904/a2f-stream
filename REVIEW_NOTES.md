# REVIEW_NOTES — 阶段 1

> 本文件按 AGENT.md §3.2 要求维护：关键架构权衡、接口清单、`TODO(VERIFY_ON_CLOUD)` 索引、自测结果与验收对照。
>
> 当前阶段：**1（架构设计、协议契约与接口定义）**。仓库中不包含阶段 2+ 的业务实现。

---

## 1. 自测结果（2026-12-04，Windows 11 / Python 3.12.10 / 纯 CPU）

| 命令 | 结果 |
|---|---|
| `python scripts/check_phase1.py` | `PHASE 1 CHECKS PASSED`（19 模块可导入；20 导入边 / 18 运行时边无环；0 分层违规；4 个 ABC / 39 个抽象成员；86 个可调用对象全部有注解；52 ARKit 契约通过） |
| `pytest` | `22 passed` |
| `mypy`（strict + pydantic 插件） | `Success: no issues found in 19 source files` |

环境说明：本机未安装 CUDA/TensorRT，阶段 1 也没有 GPU 依赖；`ENGINE_TYPE=mock` 相关的延迟导入约束将在阶段 2/5 用测试固化。

---

## 2. 关键架构决策与权衡

### 2.1 用 `MediaChannel` 作为两条管线唯一的汇合点

**决策**：管线 1（浏览器渲染后 WebRTC 回传）与管线 2（服务端无头渲染）都只向 `MediaChannel` 发布统一的 `VideoPacket`（RGB24 + pts）与 `AudioPacket`（48k mono s16 + pts）；`/tv` 只按 `channel_id` 订阅。

**理由**：满足 SPEC“共用 `/tv`”的验收项；未来增加 RTMP/WHIP 输出时，只需新增 `BaseStreamPublisher` 实现，播放端无需改动。

**代价**：管线 1 的视频在服务端被解码为 RGB 再重新编码（CPU 开销）；本地 Demo 分辨率下可接受，生产环境若需要更高性能可改为 `MediaRelay` 或 SFU 转发（阶段 3 评估）。

### 2.2 reset 采用“epoch 失效”而非“等待并排空”

**决策**：`reset` 先递增 epoch，再清空所有有界缓冲并将 `seq/pts` 归零；正在执行的推理不被等待，其结果因 epoch 过期而被丢弃。

**理由**：满足 100ms 打断预算；避免慢推理（尤其云端 TRT）阻塞控制路径。各缓冲均有上限，清空是 O(1)~O(订阅者数)。

**代价**：需要所有下游（发送任务、频道订阅队列、前端）严格遵守 epoch 比较；已在 [src/core/session.py](src/core/session.py)、[src/core/queues.py](src/core/queues.py) 与 [docs/ARCHITECTURE.md §11](docs/ARCHITECTURE.md) 中固化为不变量 I1–I5。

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

---

## 3. 接口清单

| 文件 | 接口 | 用途 |
|---|---|---|
| [configs/arkit.py](configs/arkit.py) | `ARKIT_BLENDSHAPE_NAMES` 等 | 52 名称唯一事实来源 |
| [configs/settings.py](configs/settings.py) | `Settings` | 全量配置契约 |
| [src/schemas/protocol.py](src/schemas/protocol.py) | `StartCommand`/`ResetCommand`/`EndCommand`、`BlendshapeFrame`、`SessionStarted`/`ResetAck`/`Ended`/`ServerError`、信令消息 | 线上协议 |
| [src/core/queues.py](src/core/queues.py) | `BoundedQueue[T]`、`DropPolicy`、`QueueSnapshot` | 背压与 reset 规则 |
| [src/core/media.py](src/core/media.py) | `VideoPacket`、`AudioPacket` | 进程内媒体包（纯字节，无第三方依赖） |
| [src/core/execution.py](src/core/execution.py) | `TaskExecutor` | 线程池卸载协议 |
| [src/core/metrics.py](src/core/metrics.py) | `MetricsSink` | 指标协议 |
| [src/core/session.py](src/core/session.py) | `SessionContext`、`SessionStats`、`SessionResetResult` | 每会话状态与 reset 契约 |
| [src/engine/base.py](src/engine/base.py) | `BaseA2FEngine`、`EngineStartRequest`、`EngineFrame` | 引擎 ABC |
| [src/pipeline/base.py](src/pipeline/base.py) | `BaseRenderer`、`BaseStreamPublisher`、`HeadlessMediaPipeline`、`RenderFrame` | 渲染/推流契约 |
| [src/rtc/base.py](src/rtc/base.py) | `MediaChannel`、`MediaBroadcaster`、`MediaSubscription`、`ChannelRegistry`、`SignalingHub`/`SignalingPeer` | 媒体总线与信令 |
| [src/api/__init__.py](src/api/__init__.py) | 路由清单（文档） | API 规划 |

---

## 4. `TODO(VERIFY_ON_CLOUD)` 索引

**当前代码中 `TODO(VERIFY_ON_CLOUD)` 数量：0**（阶段 1 不包含任何真实 SDK 绑定）。

阶段 2/5 落地时必须在以下位置添加标记，并回填为“文件:行号 + 核对项”：

| 计划位置 | 需要核对的内容 |
|---|---|
| `src/engine/real.py` | NVIDIA Audio2Face-3D SDK 的模块名/工厂签名/模型加载参数 |
| `src/engine/real.py` | 输入张量布局（float32、16k、帧长/上下文）与状态式流式调用方式 |
| `src/engine/real.py` | 输出 blendshape 顺序、坐标系与时间戳语义 |
| `src/pipeline/renderer.py`（cloud renderer） | TensorRT/GPU 渲染后端、纹理格式、色彩空间 |
| `scripts/check_autodl_env.py` | CUDA 驱动 / TRT 版本 / GPU 型号 / 磁盘空间的实际检测命令 |
| `scripts/setup_autodl.sh` | A2F SDK wheel、TensorRT engine 缓存目录与 SM 架构后缀 |
| `src/rtc/hub.py` | TURN/WHIP 部署拓扑与 ICE 超时 |

约定：标记格式固定为 `# TODO(VERIFY_ON_CLOUD): <具体接口或参数>`，禁止在未核对的情况下假设底层签名。

---

## 5. 阶段 1 验收对照

| SPEC 阶段 1 验收标准 | 证据 | 结果 |
|---|---|---|
| 明确说明管线 1 与管线 2 如何共用 `/tv` | [docs/ARCHITECTURE.md §7](docs/ARCHITECTURE.md)；`MediaChannel`/`BaseStreamPublisher` 契约 | ✅ |
| 所有接口具备完整 Type Hints | `mypy --strict` 通过；自检 86 个可调用对象全注解 | ✅ |
| 无循环依赖 | AST 自检 20 条导入边无环；分层规则 0 违规 | ✅ |
| 最终目录树 | [docs/ARCHITECTURE.md §2](docs/ARCHITECTURE.md) | ✅ |
| 双管线 Mermaid 时序图（含 PTS 同步与 WebRTC 信令） | [docs/ARCHITECTURE.md §5/§6/§8/§11](docs/ARCHITECTURE.md) | ✅ |
| `BaseA2FEngine`/`BaseRenderer`/`SessionContext` 完整签名 | 对应源文件 + 契约测试 | ✅ |
| 打断（`reset`）清队列方案 | [docs/ARCHITECTURE.md §11](docs/ARCHITECTURE.md)、[src/core/queues.py](src/core/queues.py)、[src/core/session.py](src/core/session.py) | ✅ |

---

## 6. 请评审人重点确认的问题

1. **`start` 扩展字段**：`render_mode` 与 `publish_channel` 是否可以作为正式协议的一部分？（若不接受，可改为 URL 参数或独立端点，但会削弱两条管线共用 `/ws/audio` 的一致性。）
2. **reset 语义**：是否接受“epoch 失效 + 不等待推理”的方案？这是满足 100ms 打断预算的关键。
3. **本地渲染器形态**：阶段 4 的本地 CPU 渲染计划使用 Pillow 绘制风格化 2D 人脸（不栅格化上传的 glTF），仅用 `.glb` 校验 morph target 完整性；真实云端渲染另行实现。是否接受这一本地 Mock 取舍？
4. **单端点信令**：`/ws/rtc` 同时承载 publisher/subscriber（以 `role` 区分），而不是两个端点。是否可接受？
5. **协议严格性**：所有模型 `extra="forbid"`，客户端新增字段需同步升级服务端；是否接受这种“严格优先”的策略？
6. **A/V 同步目标**：阶段 4 的端到端音画偏差目标定为 < 120ms（本地 CPU），是否与实际业务预期一致？

---

## 7. 已知限制（阶段 1 范围内）

- 仅有契约与静态检查，没有可运行的 HTTP/WS 服务与前端页面（阶段 2/3 交付）。
- 未包含示例 `.glb` 资产与自动生成脚本（阶段 3 交付，计划 52 个 morph target 的合成球体）。
- 未验证 `aiortc` 在本机的实际推拉流（阶段 3 交付）；阶段 1 的依赖清单已包含 `aiortc`，但契约测试不依赖它。
- 未实现真实引擎；`ENGINE_TYPE=real` 的行为、延迟与 GPU 资源模型在阶段 5 验证。

---

## 8. 进入阶段 2 的前置条件

- 本文 §6 的问题得到明确答复（或确认按当前假设执行）；
- 用户明确回复“通过”（AGENT.md §3.1 要求）；
- 阶段 2 的验收基线保持不变：`pytest tests/unit/` 100% 通过、`test_stream_client.py` 58–62 FPS、reset ≤ 100ms、`/health` 与 `/metrics` 返回合法 JSON。
