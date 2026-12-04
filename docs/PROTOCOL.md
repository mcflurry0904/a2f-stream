# a2f-stream 协议契约（阶段 1）

> 源码唯一事实来源：[src/schemas/protocol.py](../src/schemas/protocol.py)。
> 本文件描述字段语义、时序与错误码；若文档与模型不一致，以模型为准并提 issue 修正文档。
>
> 协议版本：`PROTOCOL_VERSION = 1`。所有 Pydantic 模型均为 `extra="forbid"`，未知字段会直接报错。

---

## 1. 通用约定

| 约定 | 值 |
|---|---|
| 编码 | JSON UTF-8（控制/信令），PCM 为二进制帧 |
| 时间 | `pts_ms` 为毫秒浮点数，原点 = 会话（或最近一次 `reset`）的媒体起点 |
| 序列 | `seq` 从 0 递增；`reset` 后重新从 0 开始 |
| 纪元 | `epoch` 从 0 开始，每次 `reset` +1；旧 epoch 的帧必须被丢弃 |
| ID | `session_id` / `channel`：1–64 字符，`[A-Za-z0-9._:-]` |
| 权重 | 严格 52 个标准 ARKit 名称，值域 `[0, 1]` |
| 音频 | 16 kHz、16-bit signed little-endian、单声道（上游）；48 kHz mono s16（WebRTC 下行） |

---

## 2. 端点总览

| 端点 | 方向 | 用途 | 阶段 |
|---|---|---|---|
| `WS /ws/audio` | 双向 | 控制指令 + PCM 上行 / weights 下行 | 2 |
| `WS /ws/rtc` | 双向 | WebRTC 信令（publisher / subscriber） | 3 |
| `GET /workbench/` | 静态 | 管线 1 实验台 | 3 |
| `GET /tv/` | 静态 | 统一播放端 | 3 |
| `GET /health` | HTTP | 存活/配置摘要 | 2 |
| `GET /metrics` | HTTP | 指标 JSON（含 sessions/channels/rtc） | 2 |
| `GET /metrics/prometheus` | HTTP | Prometheus 文本（可关闭） | 2 |
| `GET /api/arkit` | HTTP | 52 个 ARKit 名称 | 2 |
| `GET /api/info` | HTTP | 引擎/渲染/采样率等前端所需默认值 | 2 |
| `GET /api/models` | HTTP | 可用 `.glb` 列表 | 2 |
| `GET /api/models/inspect?model_id=` | HTTP | 模型的 morph target 检测结果 | 2 |
| `GET /api/sessions` | HTTP | 活跃会话快照 | 2 |
| `GET /api/channels` | HTTP | 频道快照（订阅数、队列丢弃等） | 3 |
| `GET /api/rtc` | HTTP | PeerConnection 快照 | 3 |
---

## 3. `WS /ws/audio`

### 3.1 建立顺序

1. 客户端建立 WebSocket。
2. 服务端在 `WS_START_TIMEOUT_S`（默认 10s）内等待首条 JSON `start`；超时发送 `error(start_timeout)` 并 `close(1008)`。
3. 服务端回复 `started`。
4. 客户端开始发送二进制 PCM；服务端并行推送 `blendshape` 帧。
5. 客户端发送 `reset`（可多次）或 `end`（一次）。
6. `end` 后服务端冲刷尾帧，发送 `end` 并 `close(1000)`。

### 3.2 上行控制帧

#### `start`

| 字段 | 类型 | 必填 | 默认 | 约束/说明 |
|---|---|---|---|---|
| `type` | `"start"` | ✅ | — | 判别字段 |
| `session_id` | string | ✅ | — | 见通用约定；同一时刻不可重复 |
| `sample_rate` | int | — | 16000 | 8000/16000/22050/24000/32000/44100/48000 |
| `channels` | int | — | 1 | 1 或 2（推荐 1） |
| `model_id` | string \| null | — | null | 沙箱内相对路径，必须以 `.glb` 结尾；禁止 `..`、绝对路径、盘符 |
| `emotion_params` | object<string,float> | — | `{}` | 最多 32 项，值域 `[-1,1]`；如 `smile`、`brow_raise`、`mouth_funnel`、`blink_rate` |
| `render_mode` | `"none"` \| `"headless"` | — | `"none"` | 管线 1 用 `none`；管线 2 用 `headless` |
| `publish_channel` | string \| null | — | null | 缺省等于 `session_id`；`/tv` 用它订阅 |

> `render_mode="headless"` 时 `model_id` 必填（服务端返回 `error(model_required)`）。
>
> **阶段 4 行为**：`render_mode="none"` 与 `render_mode="headless"` 都已启用。
> - `none`：管线 1，浏览器自渲染，服务端只回推 blendshape。
> - `headless`：管线 2，服务端用 `RENDER_BACKEND` 指定的渲染器把 `.glb` 渲成视频帧，
>   与 48 kHz 音频按同一 `t0` 合流后发布到 `publish_channel`，`/tv` 直接订阅即可播放；
>   `started` 会在渲染器预热（Playwright 启动 + 模型绑定，约 1~2 s）完成后才返回。
> - `model_id` 始终可选（`none` 模式下仅用于回填 `morph_targets_found/missing`）。

```json
{"type":"start","session_id":"demo-001","sample_rate":16000,"channels":1,
 "model_id":"demo/arkit_demo.glb","render_mode":"headless","publish_channel":"demo-001"}
```

#### `reset`（打断）

```json
{"type":"reset"}
```

服务端行为：epoch+1 → 清空引擎输入缓冲/无头音频缓冲/频道订阅队列 → 引擎状态归零（`seq=0`、`pts_ms=0`）→ 回复 `reset_ack`。不等待在途推理。

#### `end`（正常结束）

```json
{"type":"end"}
```

服务端行为：冲刷 `AudioChunker` 残余 → `engine.end_stream()` → 输出零填充尾帧（默认 300ms，最后一帧 `is_final=true`）→ 发送 `end` → `close(1000)`。

### 3.3 上行二进制 PCM

| 项 | 约定 |
|---|---|
| 格式 | s16le，交错（`channels=2` 时 L/R 交错） |
| 包长 | 任意，允许不按 20ms 对齐；不是整样本的尾部字节会被裁剪并计数 |
| 上限 | `WS_MAX_MESSAGE_BYTES`（默认 1MiB），超出 → `error(frame_too_large)` |
| 背压 | 后端缓冲有上限，溢出丢最旧样本并计数；不会无界堆积 |

### 3.4 下行帧

#### `started`

| 字段 | 类型 | 说明 |
|---|---|---|
| `type` | `"started"` | |
| `protocol_version` | int | 当前为 1 |
| `session_id` | string | |
| `channel` | string | `/tv` 订阅用 |
| `fps` | int | 引擎输出帧率（60） |
| `sample_rate` / `channels` | int | 实际生效值 |
| `render_mode` | `"none"`/`"headless"` | |
| `engine_type` | `"mock"`/`"real"` | |
| `model_id` / `model_path` | string \| null | 服务端解析后的沙箱路径 |
| `morph_targets_found` | string[] | 模型内匹配到的 ARKit 名称 |
| `morph_targets_missing` | string[] | 缺失的 ARKit 名称（前端提示，不致命） |
| `arkit_count` | int | 52 |
| `server_time_ms` | float | 服务器 Unix 毫秒时间戳 |

#### `blendshape`（目标 60 FPS）

| 字段 | 类型 | 说明 |
|---|---|---|
| `type` | `"blendshape"` | |
| `session_id` | string | |
| `seq` | int ≥ 0 | 每帧 +1；`reset` 后从 0 开始 |
| `pts_ms` | float ≥ 0 | `seq * 1000 / fps` |
| `fps` | int | 60 |
| `epoch` | int ≥ 0 | `reset` 后递增 |
| `is_final` | bool | 尾帧为 true（每会话恰好一帧） |
| `encoding` | `"json"` | 预留二进制扩展位 |
| `weights` | object | 严格 52 个 ARKit 名称，值 `[0,1]` |

以下示例省略了 `weights` 的其余 50 项：

```json
{"type":"blendshape","session_id":"demo-001","seq":42,"pts_ms":700.0,"fps":60,
 "epoch":0,"is_final":false,"encoding":"json",
 "weights":{"jawOpen":0.71,"eyeBlinkLeft":0.0}}
```

> 未来二进制扩展：保持 `type/session_id/seq/pts_ms/epoch/is_final` 为 JSON 头，`weights` 改为 `encoding="binary"` 的 base64 载荷；客户端必须先读 `encoding` 再解析。

#### `reset_ack`

| 字段 | 类型 | 说明 |
|---|---|---|
| `type` | `"reset_ack"` | |
| `session_id` | string | |
| `epoch` | int | 新纪元；客户端据此丢弃旧帧 |
| `server_time_ms` | float | |

#### `end`

| 字段 | 类型 | 说明 |
|---|---|---|
| `type` | `"end"` | |
| `session_id` | string | |
| `frames` | int | 本会话发送的总帧数 |
| `reason` | string | 默认 `client_end` |

#### `error`

| 字段 | 类型 | 说明 |
|---|---|---|
| `type` | `"error"` | |
| `code` | enum | 见 §5 |
| `message` | string | 人类可读 |
| `detail` | object \| null | 可选上下文 |

### 3.5 客户端状态机

```mermaid
stateDiagram-v2
    [*] --> AwaitStart
    AwaitStart --> Streaming: 发送 start / 收到 started
    AwaitStart --> [*]: error(start_timeout) / close(1008)
    Streaming --> Streaming: 二进制 PCM / blendshape
    Streaming --> Streaming: reset / reset_ack（epoch+1）
    Streaming --> Flushing: end
    Flushing --> [*]: 收到 end / close(1000)
    Streaming --> [*]: 断开 / 服务器关闭
```

---

## 4. `WS /ws/rtc`

### 4.1 查询参数

| 参数 | 必填 | 值 | 说明 |
|---|---|---|---|
| `role` | ✅ | `publisher` \| `subscriber` | 同一端点承担两种角色 |
| `channel` | ✅ | 频道 ID | 与 `publish_channel`/`/tv` 输入一致 |

示例：`wss://host/ws/rtc?role=publisher&channel=wb-1234`

### 4.2 客户端 → 服务端

| 消息 | 字段 | 说明 |
|---|---|---|
| `hello` | `role`, `channel` | 可选；查询参数已提供时仅作确认 |
| `offer` | `sdp`，可选 `role`/`channel` | 与查询参数不一致会返回 `role_mismatch`/`channel_mismatch` |
| `ice` | `candidate`（可为 `null` 表示结束） | trickle ICE；`candidate` 为浏览器 `RTCIceCandidateInit` 对象 |
| `bye` | — | 主动关闭 |

### 4.3 服务端 → 客户端

| 消息 | 字段 | 说明 |
|---|---|---|
| `welcome` | `protocol_version`, `role`, `channel`, `server_time_ms` | 连接建立后立即发送 |
| `answer` | `sdp`, `role`, `channel` | 对 offer 的应答 |
| `ice` | `candidate` | 服务端候选；在 `answer` 之后发送，之前产生的候选会被缓存 |
| `state` | `state`, `role`, `channel` | `new/connecting/connected/disconnected/failed/closed` |
| `channel` | `channel`, `kind`, `publisher_online`, `subscribers`, `video_ready`, `audio_ready` | 频道状态变化（发布者上线/离线、订阅数变化） |
| `error` | `code`, `message`, `detail?` | 信令错误 |

### 4.4 发布者（管线 1）流程

```mermaid
sequenceDiagram
    autonumber
    participant WB as 浏览器
    participant SIG as /ws/rtc
    participant CH as MediaChannel
    WB->>SIG: connect ?role=publisher&channel=wb-1
    SIG-->>WB: welcome
    WB->>WB: new RTCPeerConnection + addTrack(canvas video, audio)
    WB->>SIG: offer
    SIG->>CH: get_or_create(channel) + set_publisher
    SIG-->>WB: answer
    SIG-->>WB: ice（trickle，可多条）
    WB-->>SIG: ice（trickle，可多条）
    SIG->>CH: onTrack → relay 解码为 VideoPacket/AudioPacket
    WB->>SIG: bye / 断开
    SIG->>CH: clear_publisher + 通知订阅者
```

- 同一频道的新 publisher 会替换旧 publisher（旧连接收到 `error(replaced)` 后被关闭）。
- 发布者离线不会立刻销毁频道；订阅者收到 `channel{publisher_online:false}`，便于 UI 提示“推流已结束”。

### 4.5 订阅者（`/tv`）流程

```mermaid
sequenceDiagram
    autonumber
    participant TV as /tv
    participant SIG as /ws/rtc
    participant CH as MediaChannel
    TV->>SIG: connect ?role=subscriber&channel=test
    SIG-->>TV: welcome
    TV->>TV: addTransceiver(video, recvonly) + addTransceiver(audio, recvonly)
    TV->>SIG: offer
    SIG->>CH: get_or_create(channel)（允许先订阅后推流）
    SIG->>CH: subscribe() → 每订阅者有界队列
    SIG-->>TV: answer（挂载 ChannelVideoTrack/ChannelAudioTrack）
    SIG-->>TV: ice（trickle）
    CH-->>TV: 音视频 RTP
```

- 订阅先于发布者建立是合法场景：Track 会等待首个包，期间发送静音音频/不发送视频。
- 频道不存在时自动创建为 `kind="pending"`，后台清扫任务回收长期无发布者且无订阅者的频道。

### 4.6 ICE 顺序要求

1. 客户端必须在收到 `answer` 且 `setRemoteDescription` 完成后才能应用服务端 ICE；服务端会缓存 answer 之前的候选并在 answer 之后按序发送。
2. 服务端收到早于 `offer` 的客户端候选时直接忽略；客户端应在 `setLocalDescription` 后立即开始发送候选。
3. 本地/局域网无需 STUN；跨 NAT 通过 `ICE_SERVERS` 配置 STUN/TURN（阶段 5 验证 TURN）。

### 4.7 阶段 3 实现说明

- **中继开销控制**：浏览器画面先按 `RELAY_MAX_WIDTH`/`RELAY_MAX_HEIGHT`（默认 640×480）等比缩放，再用漏桶限速到 `RELAY_MAX_FPS`（默认 30），避免纯 CPU 机器被 720p/60fps 转码跑满。
- **单发布者**：同一频道出现新 publisher 时，旧连接收到 `error(replaced)` 并被关闭。
- **零订阅仍可推流**：发布者不要求有订阅者；`/tv` 可随时加入。
- **频道清扫**：无发布者且无订阅者超过 60 s 的频道由后台任务回收。
- **重置联动**：`/ws/audio` 的 `reset` 会通过 `SessionContext.media_channel` 触发 `MediaChannel.reset_media(epoch)`，清空订阅者队列中旧 epoch 的音视频包。

---

## 5. 错误码

| code | 触发场景 | 处理建议 |
|---|---|---|
| `bad_request` | `/ws/rtc` 角色/频道非法 | 修正参数后重连 |
| `bad_start` | `start` JSON 校验失败 | 按 `detail` 修正字段 |
| `start_timeout` | 10s 内未收到 `start` | 重连并立即发送 |
| `model_error` | 模型路径非法/解析失败 | 检查 `model_id` |
| `model_not_found` | 沙箱内不存在该模型 | 用 `/api/models` 查询 |
| `model_required` | `render_mode=headless` 未给 `model_id` | 补充模型 |
| `session_rejected` | 重复 session_id 或超过 `MAX_SESSIONS` | 换 ID / 稍后重试 |
| `engine_error` | 引擎启动失败 | 查看服务端日志 |
| `engine_unavailable` | Real 引擎/GPU/TRT 不可用 | 切回 `ENGINE_TYPE=mock` 或检查部署 |
| `frame_too_large` | 二进制包超过 1MiB | 减小包长 |
| `bad_message` | 控制帧 JSON/字段非法 | 修正 |
| `already_started` | 同一 socket 重复 `start` | 复用会话或新建连接 |
| `not_implemented` | 使用了当前阶段尚未交付的能力（如 `RENDER_BACKEND=offscreen`，阶段 5 交付） | 改用 `mock` / `browser` 或等待阶段说明 |
| `internal_error` | 未捕获异常 | 服务端日志定位 |
| `bad_signaling` | 信令 JSON 非法 | 修正 |
| `role_mismatch` / `channel_mismatch` | offer 与连接参数不一致 | 保持三者一致 |
| `offer_failed` | SDP 协商失败 | 重试；检查编解码器 |
| `replaced` | 同频道出现新 publisher | 旧发布端应停止推流 |

---

## 6. HTTP 接口（阶段 2/3 契约）

### `GET /health`

```json
{"status":"ok","app":"a2f-stream","version":"0.1.0","engine_type":"mock",
 "engine_fps":60,"render":{"width":640,"height":480,"fps":30},
 "data_dir":"E:\\repo\\a2f-stream\\.local_data","data_dir_writable":true,
 "uptime_s":12.34,"sessions_active":1,"channels_active":1,"rtc_peers":2,
 "server_time_ms":1764800000000.0}
```

- `data_dir` 不可写时返回 HTTP 503 且 `status="degraded"`。

### `GET /metrics`

```json
{"timestamp":1764800000.0,"uptime_s":12.34,
 "counters":{"blendshape_frames_total":720,"audio_bytes_in_total":230400},
 "gauges":{"ws_audio_active":1,"sessions_active":1,"rtc_peers_active":2},
 "timings":{"ws_ttff_ms":{"count":1,"avg_ms":8.2,"max_ms":8.2,"last_ms":8.2}},
 "runtime":{"pid":1234,"python":"3.12.10","threads":9,"platform":"win32","engine_type":"mock"},
 "sessions":[],"channels":[],"rtc_peers":[]}
```

### 其余接口

- `GET /api/arkit` → `{"count":52,"names":[...]}`
- `GET /api/info` → 引擎/渲染/采样率/`demo_model` 等前端默认值
- `GET /api/models` → `{"models":[{"model_id":"...","name":"...","root":"...","size_bytes":1}],"roots":[...]}`
- `GET /api/models/inspect?model_id=...` → `GlbInfo`（`target_names`、`arkit_found/missing`、`valid`）
- `GET /api/sessions` → `{"sessions":[SessionContext.snapshot()]}`
- `GET /api/channels` → `{"channels":[MediaChannel.stats()]}`
- `GET /api/rtc` → `{"peers":[SignalingPeer.stats()]}`

---

## 7. 兼容性与演进

- `PROTOCOL_VERSION` 当前为 1；不兼容变更必须递增并同步更新前端。
- 新增可选字段可以向后兼容，但由于服务端 `extra="forbid"`，**客户端新增字段必须同步升级服务端**。
- `encoding` 字段预留二进制权重扩展；在 `encoding="json"` 之前不得假设权重为压缩格式。
- 所有时间相关字段均为“单调媒体时间”，不得用墙钟（`Date.now()`）与 `pts_ms` 做加减；只有 `server_time_ms` 是 Unix 时间。
