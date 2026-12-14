---
name: h3-dispatch
description: 为视频项目分配本机 MiniMax H3 和可选家庭 Windows 镜头，按任务号恢复、取回并验证 MP4 原片。适用于镜头排产、并行派工、交件中断和取件核验。支持指定一台 Windows 电脑通过家庭局域网运行已配置的 ComfyUI 文生视频工作流。
---

# H3 镜头调度与原片回传

从本 SKILL.md 所在目录定位脚本和示例，在用户自己的独立目录里保存镜头单和输出。运行前先检查 Python 3.10+、ffmpeg 和 ffprobe。优先复用已交付素材。纯剪辑、静图和 Metal 特效无需新推理。保留用户指定的设备、镜头依赖、传输许可和生成数量。提示词与首帧准备好后才排入本批。

1. 按 [Mac 镜头单和命令](references/mac.md)准备工作区内独立版本。以 `python3 -B -S scripts/dispatch.py plan <镜头单>` 开始，检查每镜去向、等待原因和保留在本机的连续镜头。无设备授权或无可核验取件路径就留待处理。计划不代表已执行。
2. 本轮获准新生成时才用 `run`。如需 Windows，先核对 [Windows 桥接指南](windows/GUIDE.md)，用本次明确允许的单一节点和素材。首次联调按 [回环测试](references/mac.md#回环测试)跑通原片取回。测试素材标 `fixture`，不可入剪。
3. 中断时原目录原任务执行 `resume --collect-only`。已尝试提交的镜头只查同一 ID，状态未知不改设备或另发。未开工镜头有授权才可用普通 `resume` 继续。
4. 只接收同时具备 `native.mp4`、`run.json` 及 `READY.json` 的镜头。核对任务号、文件指纹和 `fixture=false`，再看画面、首尾动作和相邻剪点。分别回报实际生成、取回、解码和目检状态。整片交付、运营登记、排期及发布不在此技能内。


指定 Windows 时，使用本机已配置的 H3_ENDPOINT、H3_CA 和 H3_BRIDGE_TOKEN。命令通过 --bridge 和 --ca 传入已核对的端点与公开 CA 文件路径，令牌只由环境提供。缺配置时列出缺项，勿要求把密钥发到聊天。

用户只想试用时，运行 `python3 -B -S scripts/demo.py`。它只用本机回环和合成视频。不要自行启动真实模型或更改网络设置。单个桥只接受固定的短镜头文生视频规格，显存互相独立。
