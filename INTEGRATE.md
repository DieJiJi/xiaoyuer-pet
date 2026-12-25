# `astrbot_plugin_local_node` 桌宠桥集成指引（`INTEGRATE.md`）

将以下 3 个模块文件放入云端插件目录 `<AstrBot根目录>/data/plugins/astrbot_plugin_local_node/`（与 `main.py` 同级）：

- `bridge_server.py`
- `astrbot_reply.py`
- `pet_bridge.py`

---

## 1. `_conf_schema.json` 新增配置项

在 `astrbot_plugin_local_node/_conf_schema.json` 的顶层 JSON 对象中增加以下 **2 个配置项**（若原插件无 `_conf_schema.json`，直接新建该文件并写入下方完整内容）：

```json
{
  "pet_bridge_token": {
    "description": "桌宠 WebSocket 连接鉴权 Token（必填，为空时拒绝启动桌宠桥）",
    "type": "string",
    "default": ""
  },
  "pet_owner_umo": {
    "description": "主人会话 UMO（用于与 QQ 私聊共享会话记忆，可在私聊发送 /sid 获取，如 aiocqhttp:FriendMessage:123456789）",
    "type": "string",
    "default": ""
  }
}
```

---

## 2. `main.py` 改动清单

只需在 `astrbot_plugin_local_node/main.py` 中增加 **3 处（共 3 行核心调用）**：

### ① 顶部导入（增加 1 行）

```python
from .pet_bridge import start_pet_bridge, stop_pet_bridge
```

### ② 插件类 `__init__`（确认已保存 `config`）

如果原插件类 `__init__` 已接收并保存 `self.config = config`，无需改动；若原本只接收了 `context`，补上 `config` 参数：

```python
from astrbot.api import AstrBotConfig
from astrbot.api.star import Context, Star


class LocalNodePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}
```

### ③ `initialize` 启动与 `terminate` 停止（各加 1 行）

在插件类（`Star` 子类）的 `initialize` 和 `terminate` 生命周期钩子中分别调用（若原类尚未定义这两个方法，直接添加到类中）：

```python
    async def initialize(self):
        # ... 原有初始化逻辑（如有）...
        await start_pet_bridge(self.context, self.config)

    async def terminate(self):
        # ... 原有清理逻辑（如有）...
        await stop_pet_bridge()
```

---

## 3. 配置与验证要点

1. 在 AstrBot 管理面板打开 `插件（Plugins）` -> `astrbot_plugin_local_node` -> `配置（Config）`。
2. 填入高强度随机字符串 `pet_bridge_token` 与主人私聊 `pet_owner_umo`，保存并重载插件。
3. 查看日志：
   - 配置正常时输出：`pet_bridge: 桌宠 WebSocket 对接桥已启动 ws://0.0.0.0:18765 (owner_umo=...)`
   - `pet_bridge_token` 为空时输出错误日志并拒绝启动桥服务（不影响插件其余功能运行）。
