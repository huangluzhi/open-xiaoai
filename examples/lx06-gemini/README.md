# 小爱音箱 Pro LX06 接入 Gemini Live

这个示例在小爱音箱 Pro LX06 的 1.94.41 固件上验证过。音箱识别开始和结束口令，在两条口令之间把音频传给配对的 Windows 电脑。电脑负责连接 Google Gemini Live，音箱播放中文回复。

原厂小爱仍负责普通指令。电脑关机、休眠或服务退出时，Gemini 不可用。这个示例使用专用的配对音频通道，无需开放 SSH 或让电脑执行音箱上的任意命令。

## 日常使用

| 操作 | 预期结果 |
| --- | --- |
| 说“小爱同学，开始双子对话” | 听到上升双音后开始提问 |
| 问“一加一等于几”，等回答结束后追问“再加三呢” | Gemini 连续回答，不用重复说唤醒词 |
| 说“小爱同学，结束双子对话” | 下降双音提示会话结束 |
| 等约 3 秒后说“小爱同学，现在几点” | 原厂小爱报时 |

每次通话最长 90 秒。为了避免两个助手同时答复，音箱只在完整匹配两条切换口令时短暂重启原厂语音服务，电脑端也要求模型对这两条口令保持静默。

## 配置电脑

以下命令在当前示例目录中运行。使用 Windows x64、Python 3.12 和 PowerShell。先阅读[项目协议](../../agreement.md)，准备好自己的 [Google AI Studio 密钥](https://aistudio.google.com/apikey)。实际调用可能产生费用。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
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

保留 `.local/pair`。配对程序不会覆盖已有密钥。安装与这对证书匹配的音箱端应用后，双击 [启动语音服务.cmd](启动语音服务.cmd)，或运行 `.\run_gemini.ps1 -Mode serve`。关闭窗口可结束手动启动的服务。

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

构建会写出含配对信息的本地镜像和校验报告，不自动批准写入。部署脚本的 `.local/verified-images.json` 只用于保存独立确认的本机镜像摘要 `image_sha256`，以及适用时上一版 40 MiB 读回摘要 `previous_slot_sha256`。中断恢复中的匹配规则针对特定传输记录，无法作为通用救砖方案。

## 隐私

电脑只在配对地址的 TCP 4399 端口监听，并核对客户端证书和来源地址。音箱开机发送一次就绪状态，语音会话期间的声音由电脑转发给 Google。应用日志只记录状态、时长、音量峰值和字节数，不保存通话录音或谈话文本。原厂小爱及 Google 各自的数据处理规则仍然适用。

请勿公开 `.local/`、`backups/` 或 `build/`。构建产物包含音箱端私钥。固件升级可能覆盖本应用。

## 离线测试

Windows 下的 16 项测试使用模拟 Gemini 客户端、临时证书和合成的系统槽数据。

```powershell
.\.venv\Scripts\python.exe -B -m unittest -v test_gemini_live test_lx06_live test_lx06_system1
```

Linux 或 WSL 下的 3 项测试使用 GCC、curl、OpenSSL、BusyBox 和模拟音频，在回环地址验证连续进出、精确口令匹配及指令文件的截断、替换、分段写入。

```sh
python3 -B -m unittest -v test_speaker_local
```

本示例基于 Del Wang 的 [Open-XiaoAI Gemini 示例](../gemini/README.md) 和 LX06 音频适配，保留 [MIT 许可和归属](LICENSE.open-xiaoai)。
