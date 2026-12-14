# 用 Codex 调度家里闲置的 NVIDIA GPU

[![Mac 上的 Codex 发送纸船任务，Windows 上的 NVIDIA 显卡生成视频，Mac 自动收片](docs/overview.png)](docs/overview.png)

在 Mac 上告诉 Codex 要做哪个镜头。它通过 `$h3-dispatch` 把任务交给家里的 Windows，等 ComfyUI 生成视频，再按任务号把 MP4 取回 Mac，核对文件指纹和视频规格，最后完整解码。

这是文章《别让显卡吃灰，我用 Codex 统一调度家里的 NVIDIA GPU》的配套仓库。**一次把完整镜头派给一台电脑，两台机器的显存各自独立。**

[![Mac、家庭局域网和 Windows 之间的派单、进度查询、取件和验收架构](docs/architecture.png)](docs/architecture.png)

[放大看矢量图](docs/architecture.svg) · [完整时序与断线恢复](docs/architecture.md) · [Mac 操作指南](skills/h3-dispatch/references/mac.md) · [Windows 接入指南](skills/h3-dispatch/windows/GUIDE.md)

## 先用一台电脑试收片

在 Mac 上准备 Python 3.10 或更新版本、带 libx264 的 ffmpeg 和 ffprobe。Python 代码只用标准库。这一步不用显卡、模型、Windows 或真实凭据。

```sh
git clone https://github.com/huajiexiewenfeng/codex-h3-dispatch.git
cd codex-h3-dispatch
python3 -B -S skills/h3-dispatch/scripts/demo.py
```

脚本在临时目录生成 12 帧测试图案，启动只监听本机的临时桥，依次执行计划、提交、下载、解码和同单复查，退出时清理。看到下面这些值，说明模拟收片通过。

```json
{"fixture":true,"submissions":1,"status":"verified","frames":12,"fullDecode":true,"sameBytes":true,"resume":"reuse"}
```

`fixture=true` 表示使用模拟素材。演示用时和真机推理速度没有可比性。

## 交给 Codex 使用

阅读 [SKILL.md](skills/h3-dispatch/SKILL.md) 和脚本后，可以把下面两行一起发给 Codex。

```text
$skill-installer 请安装这个仓库里的 h3-dispatch 技能
https://github.com/huajiexiewenfeng/codex-h3-dispatch/tree/main/skills/h3-dispatch
```

手动安装也可以。将整个 `skills/h3-dispatch` 复制到项目的 `.agents/skills/h3-dispatch` 目录，保留子目录结构。已有同名技能时先比较版本，保留自己的配置。重新打开项目后可以先这样说。

```text
用 $h3-dispatch 做一次本机回环演示，只用合成样片，不连接其他电脑。
告诉我是否只提交了一次，原片能否完整解码，再查同一单会不会重复生成。
```

## 接入真正的 Windows 显卡

1. **先让 Windows 独立生成一段 MP4。** 在 ComfyUI 中运行自己的 H3 文生视频工作流，导出并审核 API 模板。模型、插件、工作流和真实配对材料需自行准备。
2. **配置接单端。** 按 [Windows 指南](skills/h3-dispatch/windows/GUIDE.md) 填写 [配置样例](skills/h3-dispatch/examples/windows.example.json)，核准节点映射、模型、显存和视频参数。真实跨机连接需要匹配目标地址的证书，以及双方约定的随机令牌。ComfyUI 仅供 Windows 本机访问。
3. **配置 Mac。** 复制 [纸船镜头单](skills/h3-dispatch/examples/paperboat.example.json)，按 [Mac 指南](skills/h3-dispatch/references/mac.md) 调整规格，先看计划。示例默认不开启生成或外发。Mac 只负责派单时无需安装本机 H3 引擎。
4. **只提交一单。** 等 Windows 运行完，查看 `native.mp4`、`run.json` 和 `READY.json`。异常中断后使用原目录和 `resume --collect-only`，不要换号重试。

## 这次实测到了哪里

| 纸船单镜头 | 作者家中原工作流的记录 |
| --- | --- |
| 设备 | Mac Studio 指定一台 Windows，RTX 4060 Ti 8 GB |
| 任务 | ComfyUI 和 MiniMax H3 文生视频，家庭局域网直连 |
| 耗时 | Windows 生成 66.47 秒，Mac 提交到验收约 76 秒，已含生成 |
| 文件 | H.264，704 × 384，24 fps，124 帧，约 5.17 秒 |
| 技术验收 | 两端 SHA-256 一致，完整解码通过，原任务复查复用文件 |

上表来自文章的原始真机任务。此仓库将本机专用路径改为可选配置，公开版本在 Mac 做了回环演示和离线测试，未另跑一条真机生成。技术验收不评价画质。Windows 桥一次服务一个已确认的文生视频规格，仅支持一个在途任务。自动选机、多卡并行和同参数提速没有真机实测结论。

## 开发与复核

从仓库根目录运行下列命令。路由测试需要支持 `fcntl` 的系统。测试只用合成素材和模拟后端。

```sh
python3 -B -S skills/h3-dispatch/tests/test_router.py
python3 -B -S skills/h3-dispatch/windows/test_bridge.py
python3 -B -S skills/h3-dispatch/scripts/demo.py
```

运行时文件、提示词、工作流、密钥和模型放在仓库外。反馈问题时只附脱敏后的错误码、软件版本和规格。
