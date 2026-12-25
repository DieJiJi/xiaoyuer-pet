# 小鱼儿动作包示例（`motions/sample`）

本目录是 Phase 1 的透明 WebM 动作包占位模板（不含任何受版权保护的美术/视频资产）。

当对应的 `.webm` 文件尚不存在或浏览器解码失败时，桌宠壳会自动、静默地回退到 `shell/web/assets/` 下的 PNG 情绪立绘（保留呼吸动画、离线徽章与像素级透明穿透）。

## 目录规范

```text
shell/web/motions/
  <pack>/
    manifest.json        # 动作包清单（必填）
    clips/               # 透明背景 WebM 视频片段（VP9 + Alpha）
      idle_calm_01.webm
      speaking_talk_01.webm
      ...
```

默认加载 `sample` 动作包；可通过 URL 参数 `?motion_pack=<pack>` 切换为自定义动作包（仅允许字母、数字、`-`、`_`）。

## `manifest.json` 字段说明

顶层字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `schema_version` | number | 清单协议版本，当前为 `1` |
| `pack_id` | string | 动作包唯一标识（如 `sample`、`whale_v1`） |
| `name` | string | 展示名称 |
| `version` | string | 动作包版本号 |
| `default_crossfade_ms` | number | 默认片段交叉淡入淡出时长（毫秒，默认 `220`） |
| `default_cooldown_ms` | number | 默认片段冷却时长（毫秒，默认 `4000`） |
| `clips` | array | 动作片段列表 |

每个 `clip` 条目：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string | 片段唯一 ID |
| `file` | string | 相对当前动作包目录的 `.webm` 路径（禁止 `..` 与远程 URL） |
| `category` | string | 分类名（通常与状态一致，便于按 DSH 多分类扩展） |
| `state` | string | 目标状态：`idle` / `listening` / `thinking` / `speaking` / `happy` / `sad` / `sleepy` / `excited` / `calm` |
| `emotions` | string[] | 适配情绪标签：`calm` / `happy` / `excited` / `sleepy` / `sad` |
| `triggers` | string[] | 可选交互触发器：`click` / `drag` |
| `loop` | boolean | 是否循环播放；`false` 时播完自动回归当前语音状态或 `idle` |
| `weight` | number | 加权随机权重（> 0，默认 `1`） |
| `duration_ms` | number | 预期时长（毫秒），用于非循环片段兜底超时回归 `idle` |
| `cooldown_ms` | number | 冷却时间（毫秒），避免同一片段短时间内反复抽中 |

## 制作透明 WebM（VP9 + Alpha）示例命令

将带透明通道的 PNG 序列（如 `frame_0001.png`）编码为 Chromium / Electron 原生支持的透明 WebM：

```bash
ffmpeg -framerate 24 -i frame_%04d.png \
  -c:v libvpx-vp9 -pix_fmt yuva420p -auto-alt-ref 0 \
  -b:v 800k -an clips/idle_calm_01.webm
```

注意事项：
- 必须带 `-pix_fmt yuva420p` 与 `-auto-alt-ref 0`，否则 VP9 不会保留 Alpha 透明通道；
- 建议使用 `-an` 去掉音轨，由本地 `voice_service.py` 统一播放语音；
- 推荐分辨率 512x512 或 720x720，单片段 2~5 秒，体积轻巧且切换流畅。
