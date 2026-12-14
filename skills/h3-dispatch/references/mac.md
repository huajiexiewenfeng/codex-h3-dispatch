# Mac 调度与取件

以下命令在仓库根目录执行。如果只安装了技能，将 `D` 改为包含本技能 SKILL.md 的绝对目录。使用 Python 3.10+、ffmpeg 和 ffprobe。调度器使用 POSIX 文件锁，本指南针对 Mac。

```sh
D="$PWD/skills/h3-dispatch"
router="$D/scripts/dispatch.py"
python3 -B -S -c 'import sys; assert sys.version_info >= (3, 10)'
ffmpeg -version
ffprobe -version
```

## 回环测试

```sh
python3 -B -S "$D/scripts/demo.py"
```

临时令牌和临时回环端口由程序产生。只生成 12 帧测试图案，使用与实际任务相同的查询、下载、验证和恢复逻辑。演示标记为 `fixture=true`，程序退出即清理。

## 真机先看计划

1. 在 Windows 按 [接入指南](../windows/GUIDE.md) 准备自有的 ComfyUI 模板和受控服务。确认已经授权传输该镜头。两机需要相同的强随机令牌。用本机的凭据管理工具把它注入 `H3_BRIDGE_TOKEN`，不要把值写进聊天、命令行参数、清单、日志或仓库。
2. 在 Mac 上从自己保存的本机配置中提供 `H3_ENDPOINT` 和 `H3_CA`。前者形如 `https://<Windows 固定私网 IPv4>:18763`，后者是可信 CA 证书文件路径。服务证书要覆盖该 IP。若证书已由系统信任，命令可省略 `--ca "$H3_CA"`。不复制服务器私钥。
3. 为镜头单建独立目录，一次创建即可。复制后在自己的目录里改参数，勿直接改仓库里的样例。

```sh
mkdir -p "$HOME/h3-work"
manifest="$HOME/h3-work/paperboat.json"
cp -n "$D/examples/paperboat.example.json" "$manifest"
python3 -B -S "$router" plan "$manifest"
```

默认三个开关都关闭，首次计划应显示 `skip / no_new_generation`，不会实际生成。把 `profile`、模式、尺寸、帧数和帧率改成与 Windows 已核准的配置完全一致的值。样例规格对应文中成片，提示词和种子是示例。Windows 端支持不超过 6 秒的独立 T2V 镜头。

- `allow_windows=true` 允许这个项目使用指定的桥。镜头级的 `send=true` 表示允许发送该镜头的提示词、种子等必要信息。仅独立镜头设为 `independent=true`。
- 仅在确认本次允许生成时将 `allow_generate` 改为 true。保留 `allow_mac=false` 和 `device="windows"`。即使开关已开启，`plan` 也只查状态，不提交。
- 使用新镜头前，核实目标设备、生成数量及素材许可。提示词中不要放敏感内容。项目、版本、镜号和规格名可使用字母、数字、短横线和下划线，首字符为字母或数字，最长 64 位。

```sh
python3 -B -S "$router" plan "$manifest" --bridge "$H3_ENDPOINT" --ca "$H3_CA"
```

计划有 `hold` 先排查，退出码为 0 只表示计划生成成功。确认 `target=windows`、`reason=explicit_windows`，且已有本次执行授权后再跑下面一条命令。

```sh
python3 -B -S "$router" run "$manifest" --bridge "$H3_ENDPOINT" --ca "$H3_CA"
```

## 断线或关闭终端后继续取件

重新打开终端时恢复上面的变量和凭据，沿用原来的镜头单、目录、版本和桥。下列命令不会创建新的推理任务。

```sh
python3 -B -S "$router" resume "$manifest" --collect-only --bridge "$H3_ENDPOINT" --ca "$H3_CA"
```

前台默认每镜等待 1800 秒，`--wait 0` 不休眠。超时、断连、404 或 `unknown` 先查原单和 Windows 历史。409 表示冲突，不覆盖结果。一般执行返回 2 表示仍有镜头未就绪或输入错误。普通 `resume` 可以处理未开工镜头，只取件时务必保留 `--collect-only`。

验收结果在镜头单同级的 `h3-outputs/<project>/<version>/<shot>/`。核对 `run.json`、`native.mp4` 和 `READY.json`。完成回执只表示 Windows 端已生成。Mac 在检查文件指纹、规格、帧数和完整解码后才写入 READY。正式件必须满足 `status=verified` 且 `fixture=false`。画质和剪辑可用性需要另行看片。

## 可选的本机生成

Windows 派单无需本节配置。使用 [Mac 适配器](../scripts/mac_native.py) 时，机主需另备兼容其命令行的 mmh3、指定的五份本地权重和与其他本机任务共用的独占锁。该路径针对旧版 pi-H3 参数，未测试其他引擎。

| 变量 | 内容 |
| --- | --- |
| H3_MAC_ENGINE_DIR | 绝对目录，下面应有 target/release/mmh3 |
| H3_MAC_ENGINE_SHA256 | 已独立核准的二进制 SHA-256，64 位小写十六进制 |
| H3_MAC_MODELS_DIR | 模型根目录，布局见脚本 WEIGHTS |
| H3_MAC_LOCK_FILES | 已存在的普通锁文件绝对路径，以英文冒号分隔，至少一个 |

缺配置默认停用。只允许 `allow_mac=true` 的任务使用该路径。Mac 原生适配器限定 544×960 或 960×544、24 fps、22/39/56/73/90/107 帧，支持 t2v、i2v、i2va，首帧必须是镜头单目录内同尺寸 PNG。Windows 自带桥只接文生视频。

`auto` 规划需要真实同规格的 `mac_seconds`、服务规格的 `seconds` 和清单的 `transfer_seconds` 才能比较。未知值保留 null。比较结果是估算，文章使用的是明确指定的 Windows 节点。
