# 静态情绪立绘占位说明（`shell/web/assets/`）

为尊重第三方美术素材版权，本公开仓库**不包含**任何鲸鱼娘或其他第三方受版权保护的 PNG 图片（`calm.png`、`happy.png`、`sad.png` 已通过 `.gitignore` 从公开发布内容中排除）。

## 如何放置你自己的静态回退立绘

当本地未安装透明 WebM 动作包（或某个 `.webm` 片段缺失/解码失败）时，`shell/web/pet-avatar.js` 会自动回退到本目录下的 3 张透明背景 PNG 立绘，并基于图片 Alpha 通道计算像素级鼠标点击穿透区域：

| 文件名 | 对应状态 / 情绪 | 建议规格 |
| :--- | :--- | :--- |
| `calm.png` | `calm`、`sleepy`、`offline`（默认常态） | 透明背景 PNG，推荐约 350×350 ~ 512×512 |
| `happy.png` | `happy`、`excited`、`shy` | 透明背景 PNG，推荐与 `calm.png` 视觉比例一致 |
| `sad.png` | `sad` | 透明背景 PNG，推荐与 `calm.png` 视觉比例一致 |

请将你原创绘制或拥有合法使用授权的透明背景 PNG 放入本目录（源码运行）并按上表命名，或直接配置透明 WebM 动作包（详见根目录 [README.md](../../../README.md) 与 [motions/sample/README.md](../motions/sample/README.md)）。
