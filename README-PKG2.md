# 小鱼儿桌宠 包2：本地语音链路 + 白名单（README-PKG2）

验收标准（DESIGN.md）：对麦克风说话 2 秒内听到她的声音；喊“开 XX”能把软件打开。

```
麦克风 ─► 能量 VAD ─► 云端 ASR（可插拔）─► 云端桥 ws://<host>:18765（Bearer token）
                                              │ delta 流
                                              ▼
扬声器 ◄─ 播放队列 ◄─ GPT-SoVITS（本机 9880，菲比音色）◄─ 按标点切句
          ▲ 用户开口时打断（barge-in）          done.action(open_app) ─► whitelist.py
```

## 1. 文件

| 文件 | 作用 |
| --- | --- |
| `voice_service.py` | 主服务：麦克风采集、能量 VAD、ASR 适配器、桥客户端、切句、GPT-SoVITS 客户端、播放队列、打断 |
| `whitelist.py` | `open_app` 执行器：只认配置里登记的绝对路径 `.exe`，内置禁区，`shell=False` |
| `config.example.json` | 配置模板（只有占位符） |
| `test_voice.py` | Mock 测试，不需要麦克风、GPU 或外网 |

## 2. 安装

需要 Python 3.10 及以上（开发和测试用的是 3.13）。

```powershell
cd D:\DaMoXin\XiaoYuErPet
pip install "numpy>=1.24" "websockets>=12" sounddevice
```

| 依赖 | 用途 | 大致体积 |
| --- | --- | --- |
| numpy | VAD 能量计算、音频解码 | 约 15–20 MB（这台机器已安装） |
| websockets | 连云端桥、DashScope ASR | 约 0.5 MB（已安装） |
| sounddevice | 麦克风和扬声器（wheel 里自带 PortAudio） | 约 1 MB |
| GPT-SoVITS 整合包 | 本地 TTS（单独安装，见第 4 节） | 解压后约 5–10 GB；需要 NVIDIA 显卡，显存 4 GB 以上更稳 |
| 菲比权重 | GPT `.ckpt` 加 SoVITS `.pth` | 约 150 MB + 约 80 MB（v2，以实际训练产物为准） |

本服务本身不下载任何模型，VAD 只用能量阈值计算。

## 3. 配置

```powershell
Copy-Item config.example.json config.json
notepad config.json
```

- `bridge.url`：`ws://<云端地址>:18765`。走公网时建议用 `wss://` 反代，或者走 Tailscale/WireGuard（见 DEPLOY.md 第 2 节）。
- `bridge.token`：填云端插件配置里的 `pet_bridge_token`。也可以不写进文件，留占位符，改为设置环境变量 `PET_BRIDGE_TOKEN`：
  `setx PET_BRIDGE_TOKEN "<你的token>"`（设置后要新开一个终端才生效）。
- `asr.provider`：
  - `openai_compatible`（默认）：硅基流动的 `FunAudioLLM/SenseVoiceSmall`（免费模型）。在硅基流动控制台创建 API Key，填进 `asr.openai_compatible.api_key`，或设环境变量 `ASR_API_KEY`。换成 Groq Whisper 等其他 OpenAI 兼容服务时，只需改 `base_url`/`model`。这种方式在说完后整段上传。
  - `dashscope`：阿里云百炼 `paraformer-realtime-v2`，边说边传的真流式识别（有免费额度）。Key 填到 `asr.dashscope.api_key`，或设环境变量 `DASHSCOPE_API_KEY`。
  - `mock`：固定返回 `asr.mock.text`，适合离线调试。
  - 新增其他服务商：继承 `ASRAdapter`，再用 `@register_asr("名字")` 注册即可。
- `tts`：填菲比的参考音频绝对路径、参考音频对应的文本（`prompt_text`），以及两个权重文件的绝对路径（见第 4 节）。
- `whitelist.apps`：格式为 `"名字": "C:\\...\\xxx.exe"`，或 `{"path": "...", "args": ["固定参数"]}`。`aliases` 用来配置别名。
  - 只接受绝对路径的 `.exe`。`.lnk`、`.bat`、`.ps1`、命令行、注册表、系统设置、`explorer` 等都在禁区里，配置了也会被拒绝。
  - 云端发来的名字只做“大小写不敏感 + 去空格”的精确匹配，不做模糊匹配，也不会把它拼进命令行。
  - 同一个软件 3 秒内不会重复打开（`cooldown_sec`）。
- `vad`：环境吵时调高 `min_rms`/`noise_ratio`；觉得断句太快就调大 `end_silence_ms`。
- `barge_in.threshold_boost`：她说话期间，VAD 门限会乘以这个系数，防止扬声器回声误触发打断。外放回声大时调高；戴耳机可以调到 1.0。`enabled: false` 时为半双工：她说话期间不听麦克风。

`config.json` 里有真实 token，**不要提交，也不要发给任何人**。

## 4. 启动 GPT-SoVITS API（菲比音色）

前提：已在 GPT-SoVITS WebUI 里训练好菲比，得到下面这些文件：

- `GPT_weights_v2\Phoebe-eXX.ckpt`（GPT 权重）
- `SoVITS_weights_v2\Phoebe_eXX_sXXX.pth`（SoVITS 权重）
- 一段 3–10 秒的菲比参考音频 `ref.wav`，以及这段音频对应的文本

**方式 A：用 tts_infer.yaml 固定菲比权重（推荐）**

编辑 `GPT-SoVITS\GPT_SoVITS\configs\tts_infer.yaml`，把 `custom:` 段里的 `t2s_weights_path` 指向菲比的 `.ckpt`，`vits_weights_path` 指向菲比的 `.pth`，`version` 与训练时一致（如 `v2`）。然后：

```powershell
cd <GPT-SoVITS 根目录>
# 整合包用自带解释器：
.\runtime\python.exe api_v2.py -a 127.0.0.1 -p 9880 -c GPT_SoVITS/configs/tts_infer.yaml
```

**方式 B：启动后由本服务切换权重**

按默认配置启动 `api_v2.py`，在 `config.json` 里填好 `tts.gpt_weights`/`tts.sovits_weights`，并设 `"load_weights_on_start": true`。本服务启动时会调用 `/set_gpt_weights` 和 `/set_sovits_weights`。

监听地址保持 `127.0.0.1`，不要对局域网或公网开放。用旧版 `api.py`（v1）时，把 `tts.api_version` 设为 `"v1"`。

手动自测（PowerShell）：

```powershell
$b = @{text="你好呀，我是小鱼儿。"; text_lang="zh"; ref_audio_path="<参考wav绝对路径>"; prompt_text="<参考文本>"; prompt_lang="zh"; media_type="wav"} | ConvertTo-Json
Invoke-WebRequest -Uri http://127.0.0.1:9880/tts -Method Post -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($b)) -OutFile test.wav
```

## 5. 使用

```powershell
python -m unittest -v test_voice                         # 1) 离线测试
python voice_service.py --list-devices                   # 2) 查看设备号，可填 audio.input_device / output_device
python voice_service.py --config config.json --text 你好   # 3) 跳过麦克风/ASR：测 云端 + TTS + 播放
python voice_service.py --config config.json             # 4) 完整语音模式（Ctrl+C 退出）
```

日志里会依次出现：`user: ...`（识别结果）→ `pet: ...`（每句送 TTS）→ `emotion: ...` → `action ... -> OpenResult(ok=True ...)`。

## 6. 延迟预算（目标 2 秒内）

各环节耗时：VAD 判断说完约 0.8 s（`end_silence_ms`）+ ASR 约 0.3–0.6 s + 云端出首句约 0.5–1 s + GPT-SoVITS 首句约 0.3–1 s（视显卡而定）。这些都是估算，真机未测。想压延迟可以：

- 把 `end_silence_ms` 降到 500–600；
- 改用 `dashscope` 流式 ASR，省掉整段上传；
- 把 `splitter.min_chars` 调小，让首句更短。

## 7. 已知限制

- 能量 VAD 在嘈杂环境不如 Silero；外放时，回声仍可能误触发打断。
- 打断时，如果上一句还在 ASR 阶段，会一并丢弃，以新说的话为准。
- 每句话都是先合成完整 wav 再播放（`streaming_mode=false`），没有用 GPT-SoVITS 的分片流式输出。
