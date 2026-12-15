# 小爱声台 · 小爱音箱 Pro LX06

这个示例在小爱音箱 Pro LX06 的 1.94.41 固件上验证过。在 Windows 上运行小爱声台，可以使用 Gemini Live、本地听写、虚拟麦克风和外部助手。默认由音箱拾音和播放，Windows 识别和处理。另有[音箱端关键词检测实验版](DEVICE_WAKE.md)，可用内存、安全回退与安装条件见说明。

原厂小爱仍负责普通指令。小爱声台功能依赖电脑在线。音箱与电脑通过配对证书建立双向 TLS 音频连接。

## 日常使用

| 操作 | 预期结果 |
| --- | --- |
| 说“小爱同学，开始双子对话” | 听到上升双音后开始提问 |
| 问“一加一等于几”，等回答结束后追问“再加三呢” | Gemini 连续回答，不用重复说唤醒词 |
| 说“小爱停” | 下降双音提示会话结束 |
| 等约 3 秒后说“小爱同学，现在几点” | 原厂小爱报时 |

每段音频最长 90 秒。电脑待机识别开启、时长设置为 90 秒且临近上限仍在下发模型音频时，服务会尝试重新连接音箱续播，提示音后重新开麦。播放期间请等回答结束再追问。为了避免两个助手同时答复，音箱只在完整匹配两条切换口令时短暂重启原厂语音服务，电脑端也要求模型对这两条口令保持静默。

在[小爱声台](http://127.0.0.1:4400/)选择工作模式并保存。原有开始口令会进入保存的模式。在「口令分流」模式下，听到上升双音后先说保存的自定义词，等短音再说内容。待机版固件轮询上线后，可以在「唤醒词」中主动开启「待机直接唤醒」。此时直接说保存的口令，听到上升双音再说内容。电脑识别模式按约 15 秒分段传送待机音频。支持设备识别的镜像可选择在音箱上连续检测主词，命中后才建立会话。正式会话仍需电脑。

「输入与输出」可配置听写去向、90 秒以内的会话时长，以及将声音送到已安装的 Steam 或 VB-CABLE 虚拟麦克风。选择「音频输入」或「音频＋文字」后，也可以从本机接口 `GET /api/pcm` 读取流，需携带 `X-LX06: 1` 请求头。格式为 16 kHz、16 位小端、单声道 PCM。「模型与联动」可配置 Gemini 参数、OpenAI 兼容接口和 Webhook。AI 服务报错时，同一会话改为仅在工作台显示的本地听写。下次唤醒使用原配置。

## Windows 桌面功能

- 启动服务后可双击 [启动悬浮语音按钮](启动悬浮语音按钮.cmd)，或运行 `install_widget_autostart.ps1` 注册登录启动。输入时点击按钮或按 Alt + Q 启停听写，Alt + A 调用助手。选中文字后点击翻译会将选区发送给 Gemini。桌面输入仅适用于允许当前进程键入的窗口。
- 工作台支持个人发音校准。通过校验的特征由 Windows DPAPI 保护。调试采集选项可能保存敏感音频，勿分享本机数据。
- 本机助手桥接使用回环端口 4401。启用前请检查 [执行器](agent_bridge.py) 的工具权限和数据处理范围。接入的助手可以执行电脑任务，并可能把请求发给外部服务。任务记录和认证材料位于本地 .local 目录。
- 神经播报使用 Edge TTS，需要网络和 ffmpeg，失败时退回 Windows 本地语音。

## 配置电脑

以下命令在当前示例目录中运行。使用 Windows x64、Python 3.12 和 PowerShell。建议先阅读[项目协议](../../agreement.md)。如需使用 Gemini Live，准备自己的 [Google AI Studio 密钥](https://aistudio.google.com/apikey)，实际调用可能产生费用。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\install_asr.py
```

安装脚本从 sherpa-onnx 的发布页下载并校验 X-ASR 中英语音识别模型和 Zipformer 中英关键词模型，只解出运行所需数据。模型保存在 `.local/`，安装完成后在本机运行。Gemini 用户可以另外设置密钥和测试播报。

```powershell
.\configure_gemini.ps1
.\run_gemini.ps1 -Mode test
```

测试将请求一句中文语音，保存为 `build/gemini-live-check.wav`，不调用麦克风。服务默认使用 `gemini-4-live`，也可用 `-Model` 指定账号可用的 Live 音频模型。密钥由当前 Windows 账户使用 DPAPI 加密保存。也可由进程环境变量 `GEMINI_API_KEY` 提供，已保存的密钥优先。

首次配对时，为电脑和音箱分别保留一个固定的局域网 IPv4 地址。下面的命令读取这两个地址，生成一对仅用于本机部署的证书。

```powershell
$computer = Read-Host '电脑的局域网 IPv4'
$speaker = Read-Host '音箱的局域网 IPv4'
.\.venv\Scripts\python.exe .\pair_lx06.py $computer $speaker
```

保留 `.local/pair`。配对程序不会覆盖已有密钥。安装与这对证书匹配的音箱端应用后，双击 [启动语音服务.cmd](启动语音服务.cmd)，或运行 `.\run_gemini.ps1 -Mode serve`，再打开[本机工作台](http://127.0.0.1:4400/)。设置 `.\install_autostart.ps1` 可让服务在当前 Windows 账户登录后自动启动，取消后续启动可执行 `.\install_autostart.ps1 -Uninstall`。

## 音箱端和本机资料

**仓库只发布源码，不含可直接刷入的镜像。** 示例仅针对 LX06 的特定固件布局。写入错误镜像或写入中断可能使设备无法启动。不要套用其他机型、其他固件版本或其他音箱的备份。不要在未核对自己设备的启动槽、分区范围与恢复途径时写入。

| 文件 | 用途 |
| --- | --- |
| [speaker/](speaker/) | 本地文件变化通知、口令判断、开始和结束提示音控制、共享音频采集和播放 |
| [gemini_live.py](gemini_live.py) 和 [lx06_live.py](lx06_live.py) | Gemini Live 会话、回声抑制、双向 TLS 和 PCM 转换 |
| [identify_lx06.py](identify_lx06.py) 和 [backup_lx06.py](backup_lx06.py) | Windows 下的只读识别与双读备份，依赖本机已有的 VirtualBox USB v5 驱动。环境变量 `LX06_USB_PORT` 必须与当前集线器的实际物理端口匹配 |
| [verify_lx06_slot.py](verify_lx06_slot.py) 和 [verify_lx06_repack.py](verify_lx06_repack.py) | 核对 system1 的读取范围，在 WSL 比较重打包前后的文件内容、权限和链接 |
| [compile_events.py](compile_events.py) 和 [build_voice_image.py](build_voice_image.py) | 在 Linux 或 WSL 编译 ARMv7 本地监听器，使用仓库中的 [LX06 音频配置](../../packages/client-patch/patches/LX06) 构建并复核镜像 |
| [lx06_system1.py](lx06_system1.py) | 本机部署与恢复代码，限定 system1。校验原件、配对镜像和另一系统槽，写入后逐字节读回两次。默认缺少私人校验记录时会停止 |

离线构建使用 `gcc-arm-linux-gnueabihf`、`libc6-dev-armhf-cross`、`binutils`、`file`、`squashfs-tools`、`patch` 和 `openssl`。从仓库检出时应保留完整的 `packages/client-patch` 目录。音箱端脚本要求 LF 换行。

构建器在 `backups/factory/` 下读取自己设备核验过的 `LX06_1.94.41_system1.squashfs` 和 `LX06_1.94.41_system1_40MiB.img`。前者按 SquashFS 的实际长度保存，后者是该机的原始 40 MiB 范围。先验证原件，再构建，以下步骤不会访问 USB。

```sh
python3 -B verify_lx06_repack.py
python3 -B compile_events.py
python3 -B build_voice_image.py
```

构建会写出含配对信息的本地镜像和校验报告。确认镜像归属并保留原厂备份、原有 Gemini 配对镜像与校验记录后，将两份原始 SquashFS 的 SHA-256 保存到 `.local/verified-images.json`。原有 Gemini 镜像使用 `image_sha256`，待机版使用 `standby_image_sha256`，原流程适用的上一版 40 MiB 读回摘要使用 `previous_slot_sha256`。镜像文件须位于 `build/LX06-1.94.41-voice-<摘要前 12 位>.squashfs`。

`lx06_system1.py upgrade-standby` 只接受准确匹配原有 Gemini 镜像的系统槽，`rollback-standby` 反向恢复该镜像。两个操作都核对备用槽、双读当前槽，再双读目标槽并复核备用槽。回退后可使用原 `restore` 流程恢复已核实的原厂备份。中断恢复规则只适用于相应的匹配记录。

## 隐私

音箱服务在已配对的电脑局域网地址 TCP 4399 监听，核对客户端证书与来源地址。工作台仅在 Windows 本机回环地址监听。待机直唤默认关闭。启用后，电脑识别模式将待机声音传给配对电脑，不保留音频。仅音箱识别模式的待机声音在音箱上处理。音箱优先模式允许自动回到电脑识别。正式会话按所选模式处理。Gemini Live 向 Google 发送声音，外部助手只向配置的地址发送识别文字。原厂小爱及第三方服务各自的数据处理规则仍然适用。

已完成的听写文字和可选 WAV 数据仅保留在本机进程内存中，下一次会话或会话结束 10 分钟后清空。语音保留、自动键入与自动复制需主动配置。端点密钥用当前 Windows 账户的 DPAPI 保存。

请勿公开 `.local/`、`backups/` 或 `build/`。构建产物包含音箱端私钥。固件升级可能覆盖本应用。

## 离线测试

Windows 下的测试使用模拟服务、临时证书和合成的系统槽数据。部分测试需要已安装的识别模型、Windows 语音或虚拟声卡。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m unittest discover -v
```

Linux 或 WSL 下的音箱脚本测试使用 GCC、curl、OpenSSL、BusyBox 和模拟音频，在回环地址验证连续进出、原有口令、待机唤醒和原厂入口抢占。

```sh
python3 -B -m unittest -v test_speaker_local
```

本示例基于 Del Wang 的 [Open-XiaoAI Gemini 示例](../gemini/README.md) 和 LX06 音频适配，保留 [MIT 许可和归属](LICENSE.open-xiaoai)。
