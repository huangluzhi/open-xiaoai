# LX06 音箱端关键词检测

## 构建与适用条件

音箱端在原厂共享音频通道上持续读取 PCM，运行独立 ARM 进程，使用 sherpa-onnx 关键词模型。待机期间仅发送资源状态和命中模式，不上传待机录音。模型、词表和运行库由已配对电脑下发，音箱通过固件内的 SHA-256 清单逐个核对文件。没有添加 SSH 或通用远程执行入口。首次加载需要配对电脑在线，断电后临时文件会丢失，必须重新加载。会话仍由电脑处理，命中后必须得到电脑确认，听到上升双音才能说话。电脑离线时普通原厂小爱指令仍由原系统处理。

当前仅针对 LX06 1.94.41 的独立分区布局。建议先运行新版电脑服务，保留电脑识别模式。此时依旧接收待机音频。安装支持音箱端识别的镜像并重新开机，打开[唤醒词页](http://127.0.0.1:4400/#wake)刷新查看设备内存，再决定是否切换。

| 选择 | 行为 |
| --- | --- |
| 电脑识别 | 使用原有待机路径，音箱将待机音频分段发给电脑 |
| 音箱优先 | 优先使用设备端，资源不足、加载失败或词表不兼容时允许恢复电脑识别和待机音频上传 |
| 仅音箱识别 | 只允许设备侧识别。不可用时暂停自定义直唤，不改为传输待机声音 |

设备端只支持词表可编码的三字以上普通话主词，别名只用于电脑转写匹配。应避免使用同音词、常用短语和含其他口令的长句。音箱端有「听」与「停」的竞争路径和词尾停顿检查，并不使用电脑的完整转写器。两种引擎的识别表现可能不同。

首次加载要求内核可见总内存至少 176 MiB、可用内存至少 88 MiB、临时目录可用空间至少 40 MiB。缓存已在时要求至少 52 MiB 可用内存。运行时周期检查可用内存和模型的处理进度。冷启动约 18 秒未就绪、运行约 10 秒无进展或可用内存低于 12 MiB 时停止检测。只有设备完成模型初始化并处理输入后才上报本地状态。128 MB 机型不会加载。此处是加载保护条件，实际实时性、温度、识别距离与持续运行情况仍须在具体设备上验证。

## 可复核的离线构建

从示例根目录执行。Windows 下用已有 Python 3.12 环境下载锁定摘要的依赖。下载只为本机使用，请勿分发构建目录、固件、配对证书、私钥和未经许可的第三方模型或二进制。

~~~powershell
.\.venv\Scripts\python.exe -B build_device_kws.py --fetch
~~~

在 x86_64 Ubuntu 或 WSL 中使用 Python 3.10 以上版本、requests、dpkg-deb 和原有镜像构建工具。ARM 编译工具和用户态库从 arm-packages.json 中指定的 Ubuntu 22.04 包解出，不替换系统库。GCC、GNU C 库及其运行时例外和版权信息可在各个 deb 包的 usr/share/doc 中核对。sherpa-onnx C API 与模型使用原有的 [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx/releases/tag/v2.0.4) 和[官方关键词模型](https://k2-fsa.github.io/sherpa/onnx/kws/pretrained_models/)。ONNX Runtime 由上游二进制包提供，见 [Microsoft ONNX Runtime 许可](https://github.com/microsoft/onnxruntime/blob/main/LICENSE)。所有构建文件均在本机使用。

~~~sh
python3 -B build_device_kws.py
python3 -B build_voice_image.py --device-wake
python3 -B -m unittest test_speaker_local
~~~

第一步生成 build/kws-arm/runtime 和校验清单。当前固件内置清单只能配合同一份运行包，重新构建前请备份该目录。第二步需要已核验的原厂固件、配对资料与编译好的原厂口令监听器，额外封入本地识别控制脚本和清单，不把运行库塞进 system1。模型与加载器进入音箱私有临时目录，不写入 /data。对单个资产的校验失败会禁止执行。

## 升级、验收和回退

USB 更新会写入 system1，中途断电、设备不匹配或 USB 传输中断有导致无法开机的风险。保留已验证的旧待机版、原厂双槽备份和新镜像。独立复核新镜像与原厂及旧版的文件差异、清单和脚本后，在 .local/verified-images.json 保留原有字段，补入 device_image_sha256 对应的完整 64 位小写 SHA-256。先离线运行预检，两条命令不打开 USB。

~~~powershell
.\.venv\Scripts\python.exe -B lx06_system1.py upgrade-device --preflight
.\.venv\Scripts\python.exe -B lx06_system1.py rollback-device --preflight
~~~

只有核对实物、端口、供电和原始备份并决定写入后才运行不带 --preflight 的相应命令。upgrade-device 从待机版升级，rollback-device 回到原待机版。两个方向都会检查备用槽，当前源槽必须完整匹配并双读一致才开始写入，结束后完整双读目标槽并复核备用槽。中断后不要强制再次写入不明镜像。

真机验收时先核对原厂报时和原有会话开关，查看后台资源值。开启「仅音箱识别」后应显示「音箱识别中」，电脑端待机收音标记 waking 应为 false。分别说四个主词，每次会话结束后等恢复待机再说下一个。核对是否进入对应模式、首字是否完整、原厂口令是否抢占、近音短语是否误触。关掉直唤后确认本地监听停止。仅看到轮询或通过模拟测试不能证明真机识别成功。
