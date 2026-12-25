# 小鱼儿桌宠 包1 云端对接桥部署说明（`DEPLOY.md`）

本文档说明如何将包1整合验收通过的 `bridge_server.py` 与 `astrbot_reply.py` 部署到云端 AstrBot 插件 `astrbot_plugin_local_node`。

---

## 1. 部署前准备与备份

1. **备份线上现有插件目录**（必做，用于秒级回滚）：
   ```bash
   cd <AstrBot根目录>/data/plugins
   cp -a astrbot_plugin_local_node astrbot_plugin_local_node.bak.$(date +%Y%m%d_%H%M%S)
   ```
   若插件目录纳入 Git 管理，同时记录当前提交号：
   ```bash
   git -C astrbot_plugin_local_node rev-parse HEAD
   ```

2. **确认运行依赖**：
   在 AstrBot 所在的 Python 环境（或容器内）确认已安装 `websockets`（兼容 `v11` ~ `v17+`）：
   ```bash
   python -c "import websockets; print(websockets.__version__)"
   ```
   若未安装，执行 `pip install "websockets>=12.0"`。

3. **获取主人 QQ 私聊真实 UMO**：
   在 QQ 私聊窗口向小鱼儿发送 `/sid`，记录返回的 `unified_msg_origin`（例如 `aiocqhttp:FriendMessage:123456789`），用于打通桌宠与 QQ 私聊的同一份历史记忆。

---

## 2. 端口规划

| 用途 | 默认端口 | 监听地址建议 | 说明 |
| :--- | :--- | :--- | :--- |
| 云端插件 WebSocket 桥 (`ws_port`) | **`18765`** (TCP) | `127.0.0.1`（反代/组网）或 `0.0.0.0`（直连） | 插件配置项控制，避免与常见 8000/8765 调试端口冲突 |
| `bridge_server.py` 本地单跑调试 | `8765` (TCP) | `127.0.0.1` | 仅本地独立运行脚本时使用 |

- **推荐网络拓扑（安全优先）**：
  - `ws_host` 设为 `127.0.0.1`，通过 Nginx / Caddy 反向代理暴露为 `wss://`（TLS 加密，防止公网传输明文 Token），或通过 Tailscale / WireGuard 内网直连。
- **公网直连模式**：
  - `ws_host` 设为 `0.0.0.0`，在云厂商安全组及系统防火墙（如 `ufw allow 18765/tcp`）放行 `TCP 18765`，**必须配合下方高强度 Token 鉴权**，建议同时限制家庭宽带/常用网段白名单。

---

## 3. 鉴权配置（Token 校验必须开启）

`bridge_server.py` 内置常量时间（`hmac.compare_digest`）Token 校验，云端部署**必须**开启 `require_auth=True` 并配置高强度随机 Token（若 `require_auth=True` 且未配置非空 Token，`BridgeServer.start()` 将直接抛错拒绝启动，防止空口令裸奔）。

### 3.1 生成高熵 Token
在本机或云端生成至少 32 字节的随机 Token：
```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### 3.2 服务端 Token 配置途径
1. **插件配置项（推荐）**：在 AstrBot 管理面板配置 `ws_auth_token`，实例化 `BridgeServer(..., auth_token=token, require_auth=True)`。
2. **环境变量兜底**：未显式传参时，`BridgeServer` 会自动读取环境变量 `BRIDGE_AUTH_TOKEN`。

### 3.3 客户端携带方式（任选其一，按优先级匹配）
1. **Authorization 请求头（推荐，不落 URL 日志）**：
   ```http
   Authorization: Bearer <你的Token>
   ```
2. **自定义请求头**：
   ```http
   X-Bridge-Token: <你的Token>
   ```
3. **URL Query 参数（仅用于不支持自定义握手头的受限客户端）**：
   ```text
   ws://<云端地址>:18765/?token=<你的Token>
   ```

### 3.4 鉴权失败行为
握手后未携带 Token 或 Token 不匹配时，服务端不会注册连接、更不会触发 LLM，而是立即返回：
```json
{"type": "error", "code": "unauthorized", "message": "invalid or missing auth token"}
```
随后以 WebSocket 自定义状态码 **`4401` (`unauthorized`)** 主动断开连接。

---

## 4. 插件部署步骤

### 步骤 1：拷贝核心模块
将本目录下的以下两个文件上传至 `<AstrBot根目录>/data/plugins/astrbot_plugin_local_node/`：
- `bridge_server.py`
- `astrbot_reply.py`

### 步骤 2：在 `_conf_schema.json` 中增加桥接配置项
在 `astrbot_plugin_local_node/_conf_schema.json` 中合并以下字段：
```json
{
  "enable_ws_bridge": {
    "description": "是否启用桌宠 WebSocket 对接桥",
    "type": "bool",
    "default": true
  },
  "ws_host": {
    "description": "WebSocket 监听地址（反代/组网填 127.0.0.1，直连填 0.0.0.0）",
    "type": "string",
    "default": "127.0.0.1"
  },
  "ws_port": {
    "description": "WebSocket 监听端口",
    "type": "int",
    "default": 18765
  },
  "ws_auth_token": {
    "description": "桌宠连接鉴权 Token（必填，留空将拒绝启动桥接服务）",
    "type": "string",
    "default": ""
  },
  "owner_qq": {
    "description": "主人 QQ 号（用于与 QQ 私聊共享同一会话记忆）",
    "type": "string",
    "default": ""
  },
  "qq_platform_id": {
    "description": "QQ 平台适配器 ID",
    "type": "string",
    "default": "aiocqhttp"
  },
  "owner_umo_override": {
    "description": "可选：完整覆盖目标 UMO（填 /sid 返回值，优先级高于 owner_qq）",
    "type": "string",
    "default": ""
  },
  "persona_id": {
    "description": "可选：指定人格 ID（留空则沿用会话绑定人格或默认人格）",
    "type": "string",
    "default": ""
  },
  "allowed_apps": {
    "description": "可选：云端允许触发 open_app 的软件名白名单（为空则交由本地端白名单把关）",
    "type": "list",
    "default": []
  }
}
```

### 步骤 3：在 `main.py` 生命周期中挂载与卸载桥服务
在 `astrbot_plugin_local_node/main.py` 的插件类中接入（注意在 `terminate` 中优雅关闭释放端口）：

```python
from .astrbot_reply import AstrBotReplyBridge, ReplyBridgeConfig
from .bridge_server import BridgeServer


# 在插件 initialize(self)（或异步启动钩子）中：
async def _start_pet_bridge(self) -> None:
    if not self.config.get("enable_ws_bridge", True):
        return

    self.reply_bridge = AstrBotReplyBridge(
        context=self.context,
        config=ReplyBridgeConfig(
            owner_qq=str(self.config.get("owner_qq", "")),
            qq_platform_id=str(self.config.get("qq_platform_id", "aiocqhttp")),
            owner_umo_override=str(self.config.get("owner_umo_override", "")),
            persona_id=str(self.config.get("persona_id", "")),
            allowed_apps=set(self.config.get("allowed_apps", [])),
        ),
    )
    self.bridge_server = BridgeServer(
        host=str(self.config.get("ws_host", "127.0.0.1")),
        port=int(self.config.get("ws_port", 18765)),
        generate_reply=self.reply_bridge.generate_reply,
        auth_token=str(self.config.get("ws_auth_token", "")),
        require_auth=True,  # 云端强制要求非空 Token
    )
    await self.bridge_server.start()


# 在插件 terminate(self) 卸载钩子中：
async def terminate(self) -> None:
    bridge = getattr(self, "bridge_server", None)
    if bridge is not None:
        await bridge.stop()
        self.bridge_server = None
```

### 步骤 4：填配置并重载插件
1. 打开 AstrBot 管理后台 -> `插件（Plugins）` -> 找到 `astrbot_plugin_local_node` -> 点击 `配置（Config）`。
2. 填入生成的 `ws_auth_token`、`owner_qq`（或 `owner_umo_override`），保存。
3. 重载 `astrbot_plugin_local_node` 插件，检查控制台日志出现：
   ```text
   INFO bridge: bridge server listening on ws://127.0.0.1:18765 (auth=enabled)
   ```

### 步骤 5：上线后最小验收
1. **鉴权拦截验证**：不带 Token 连接 `ws://<地址>:18765`，确认立即收到 `code="unauthorized"` 并以 `4401` 断开。
2. **本人流式对话验证**：携带 `Authorization: Bearer <Token>` 连接并发送：
   ```json
   {"type": "chat", "text": "你好呀", "session_id": "default"}
   ```
   确认收到逐句 `delta`（不含 `[[META:...]]`）及末尾 `done`（`emotion` 合法），随后在 QQ 私聊追问能接上刚才的话题。

---

## 5. 回滚办法

出现异常（端口冲突、LLM 调用报错、历史异常等）时，按影响程度分级回滚：

### 5.1 一级秒级止血（不动文件，仅关桥接入口）
1. 在 AstrBot 管理后台进入 `astrbot_plugin_local_node` 配置，将 `enable_ws_bridge` 设为 `false`，保存并点击 `重载（Reload）`（或直接停用该插件）。
2. 或在服务器防火墙临时封禁端口：`ufw deny 18765/tcp`。
3. 此操作立即切断外部 WebSocket 连接，**不影响** AstrBot 主进程及 QQ 私聊正常对话。

### 5.2 二级完整代码回滚（恢复部署前版本）
1. 用第 1 节保存的备份目录覆盖还原（或 Git 回退）：
   ```bash
   cd <AstrBot根目录>/data/plugins
   rm -rf astrbot_plugin_local_node
   cp -a astrbot_plugin_local_node.bak.<时间戳> astrbot_plugin_local_node
   ```
   若使用 Git：
   ```bash
   cd <AstrBot根目录>/data/plugins/astrbot_plugin_local_node
   git checkout <部署前commit>
   rm -f bridge_server.py astrbot_reply.py
   ```
2. 在 AstrBot 管理后台重载插件，或重启 AstrBot 服务/容器（确保旧监听套接字彻底释放）：
   ```bash
   # Docker 部署示例
   docker restart astrbot
   ```
3. 检查端口已释放：`ss -tlnp | grep 18765` 无输出即回滚完毕。

### 5.3 会话历史回滚
若联调测试向主人 QQ 会话写入了脏测试对话，在 QQ 私聊向小鱼儿发送 `/reset`（或通过 AstrBot 会话管理切回上一个对话分支）即可清理，不影响人格设定与长期配置。

---

## 6. 本地语音低延迟调优与 ASR 选型参考

### 6.1 已内置的零下载延迟优化
- **VAD 短指令自适应端点**：`vad.short_end_silence_ms = 380`（有效语音 <= `2200ms` 时生效，普通长句仍保持 `600ms` 停顿容忍），相比原固定 `800ms` 直降约 `420ms`。
- **ASR 连接预热与复用**：`OpenAICompatibleASR` 支持 `keep_alive: true` 与 `use_system_proxy: false`，并在 `VADEvent("start")` 阶段后台预热 TLS 连接，消除每次识别的重复握手延迟。
- **本地快路径即时反馈**：`fast_path.cue_mode = "beep"`（可选 `"beep"` / `"tts_parallel"` / `"tts"` / `"none"`）对打开/关闭/窗口/媒体/动作等本地操作直接播放内存缓存的 `<1ms` 轻柔双音提示音，跳过本地 GPT-SoVITS 约 `2.5s ~ 4.5s` 的合成耗时；信息查询类（报时、系统状态）与失败提示仍走 `CueAudioCache` 缓存 + 并行 TTS。
- **阶段耗时日志**：每轮交互均会记录 `latency_profile path=... vad_speech_ms=... vad_silence_ms=... asr_ms=... route_ms=... skill_ms=... tts_first_ms=... cue_ms=... reaction_ms=...`。

### 6.2 若需进一步降低 ASR 延迟（流式 / 本地模型体积参考）
- **推荐零下载流式方案**：将 `config.json` 中 `asr.provider` 切换为已内置的 `"dashscope"`（`paraformer-realtime-v2` WebSocket 双工流式，边说边传，**0 MB 本地模型下载**）。
- **本地离线/流式 ASR 模型体积（均大于 50MB，本项目默认绝不自动下载，仅作选型参考）**：
  - `sherpa-onnx-streaming-zipformer-bilingual-zh-en`（int8 流式双语）：约 **160 MB**
  - `FunAudioLLM/SenseVoiceSmall`（ONNX int8）：约 **230 MB**（FP32 全精度约 **890 MB**）
  - `faster-whisper-small`（CTranslate2 int8）：约 **480 MB**

### 6.3 关闭白名单应用的确认流程配置
- **默认安全流程（需确认）**：说出“关闭豆包 / 把豆包后台关掉” -> 本地快路径立即触发 `close_app` -> 桌宠弹出**强制置顶且临时解除鼠标穿透**的确认框并响起轻柔确认提示音 -> 用户可**点击【允许】**，或直接**口头说“确认 / 允许 / 关掉”**（说“取消 / 不要”则拒绝）-> 先向顶层窗口发 `WM_CLOSE`，若为纯后台或超时则按子进程优先终止整个进程树（最多 2 轮并复核零残留）。
- **可选本地白名单免确认**：若希望用户本人通过本地语音明确下达的白名单应用指令免二次弹窗，可在 `config.json` 的 `skills` 中配置：
  - `"auto_approve_apps": ["豆包"]`（仅针对指定白名单应用在 `local_fastpath` 下免确认），或
  - `"auto_approve_local_whitelist": true`（所有白名单应用在 `local_fastpath` 下免确认）。
  - 云端触发（`source == "cloud"`）**永远强制要求确认**，不受上述开关影响。
