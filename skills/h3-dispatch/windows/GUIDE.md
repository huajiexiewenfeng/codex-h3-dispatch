# Windows 取件桥 · 协议 v1

Mac 派一条独立镜头，Windows 在本机排队、保留原始 MP4，Mac 按原任务号取件。仅支持单节点、单个固定的文生视频规格。没有上传工作流、指定路径、执行命令或取消他人任务的入口。I2V、I2VA、首尾帧和音频驱动请交给另行核准的本机流程。

只需 Python 3.10+ 标准库和 PATH 可用的 ffprobe。自测另需带 libx264 的 ffmpeg。运行代码只需同目录的 `bridge.py` 和 `backends.py`，无需安装服务。先看 [调度入口](../SKILL.md)。以下测试不接入真实 ComfyUI。

## 在 Mac 上自测

从仓库根目录运行以下命令。只启动临时回环服务和模拟后端，不加载 H3。

```sh
python3 -B -S skills/h3-dispatch/scripts/demo.py
python3 -B -S skills/h3-dispatch/windows/test_bridge.py
```

## 机主在 Windows 上接入已有 ComfyUI

将本目录下的 `bridge.py` 和 `backends.py` 一起复制到 Windows 上的独立工作目录，在该目录打开 PowerShell。将实际配置和模板放在仓库之外。未确认使用远端和本次镜头前，不启动真实工作流。不要为此开放 ComfyUI 到局域网。

1. 在 Windows 上选已人工验证的本地 T2V 工作流，导出 API 格式节点字典 `workflow-api.json`。核对工作流无远程模型、付费节点、执行脚本、路径拼接或无关保存节点。只接受人为审过的纯文本输入、整数种子、单一 MP4 保存节点，后者须能改 `filename_prefix`。客户端文本只能进入纯文字编码输入。模板与配置设为机主可写，其他人只读或不可访问。
2. 用同一机器、模型、节点版本和输出设置，核实真实宽、高、帧数、帧率、显存预算和保存文件格式。固定为不旋转、恒定整数帧率的一路视频，可带音轨，最大 512 MiB。只支持输出根目录下的 `h3_<64位任务号>_<计数>_.mp4` 或不带末尾下划线的形式。历史节点要给出一份 `type=output`、`subfolder=""` 的文件记录。桥不会搜索“最新文件”，也不会用客户端路径拼装下载地址。
3. 参考下例或复制 [Windows 配置样例](../examples/windows.example.json) 为 `config.json`。值仅演示字段，**没有预置可运行的 Windows 规格**。相对路径按配置文件目录解释。核对真实 API 端口、CUDA 设备索引、输出根目录、参数映射和模型清单。列出该模板依赖的每个模型，`category` 对应本机 `/models/<category>`，`node` 和 `input` 定位模板里已选的实际模型名。显存下限按该工作流实测确定。单镜占用秒数未知保留 null。配置与模板缺失或未确认时启动失败。
4. 在 PowerShell 用 `(Get-FileHash -Algorithm SHA256 -LiteralPath .\workflow-api.json).Hash.ToLowerInvariant()` 取模板摘要。核对后填入准确值，全部确认才将 `verified` 改为 true。它是机主确认，程序还会实时检查 ComfyUI 队列、节点类、模型文件名和显存。程序无法证明模型文件内容正确或这次一定不会显存不足。

```json
{
  "verified": false,
  "workflow": "workflow-api.json",
  "workflow_sha256": "替换为机主核准的64位小写十六进制摘要",
  "output_root": "ComfyUI/output",
  "comfy_port": 8188,
  "device_index": 0,
  "min_free_mib": 0,
  "profile": {"name":"owner-t2v-v1","mode":"t2v","width":0,"height":0,"frames":0,"fps":0,"seconds":null},
  "mapping": {"prompt":["6","text"],"seed":["3","seed"],"prefix":["9","filename_prefix"]},
  "models": [{"category":"diffusion_models","node":"12","input":"unet_name"}]
}
```

`mapping` 每项为节点 ID 与该节点 inputs 键名。可用的文本字段为 text、positive、positive_prompt、prompt，种子为 seed 或 noise_seed。只替换这三个值，其他尺寸和模型均来自固定模板。规格名以字母或数字开头，允许字母、数字、短横线与下划线，至多 64 字符，禁用 smoke。seconds 为 null 或小于 86400 的正数。

### 启动与停止

准备一个服务端证书（含对应 IP 的 SAN）和匹配的私钥。仅 Windows 保留私钥，Mac 取得用于校验的 CA 证书。在 Windows 本机设置 `H3_PRIVATE_IPV4` 为已授权的网卡地址。

由机主通过受信任渠道在两端独立注入同一随机 `H3_BRIDGE_TOKEN`，建议至少 32 字节随机数编码为无空白可打印 ASCII。真机要求 32–512 字符且至少 12 种字符。请勿在命令行、聊天或项目目录填写值。先只在本机检查。专用状态目录用本地 NTFS，和 ComfyUI 输出根及 fixture 目录分离，父目录必须已存在，不用网络挂载、软链接或目录联接。

```powershell
py -3 -B -S .\bridge.py --config .\config.json --state-dir .\bridge-state
```

此时只监听 127.0.0.1。使用 Ctrl+C 退出。只有机主已确认本次接入、具备固定的单个私网 IPv4 接口和有效服务器证书时，才改用以下方式。证书需包含该 IP 的 SAN，Mac 在路由配置中信任对应 CA，禁止关闭校验。仅支持 RFC 1918 地址，拒绝通配监听。请使用现有允许的网络环境，不做端口转发和防火墙变更。

```powershell
py -3 -B -S .\bridge.py --config .\config.json --state-dir .\bridge-state `
  --listen $env:H3_PRIVATE_IPV4 --cert .\server-chain.pem --key .\server-key.pem --port 18763
```

ComfyUI 保持在 Windows 的 127.0.0.1。桥只请求其 `/system_stats`、`/object_info`、`/models/<category>`、`/queue`、`/prompt` 和 `/history/<uuid>`，不走代理或重定向。让桥独占该节点，同一时间不要另开桥、换状态目录或从网页插单。外部独立客户端仍有可能在检查后插队。

## 任务恢复与收件

- 所有桥请求均需 Bearer 认证。真实模式返回 `X-H3-Mode: comfy`。GET /v1/status 仅在本机可用且无未决任务时返回 ready=true。POST /v1/jobs 只接收上述四字段，正文上限 64 KiB，提示词至多 8192 字符，seed 为非负 64 位整数。
- 桥先将请求摘要、原 ID 和预留 UUID 持久化到 `bridge.sqlite`，再发一次 ComfyUI 请求。客户端只用原 ID 做 GET /v1/jobs/<id>。回执丢失、状态未知、404、重定向或超时均不能改 ID 重发。旧版 ComfyUI 若自行改派 UUID 且回执丢失，须人工核对其本机队列和历史。
- 本桥按查询推进取件。GET 原任务会检查历史与队列，故中断后要续查原单。默认 1800 秒，可用 `--job-timeout` 指定 1–86400 秒。超时标为 unknown，保留槽位，既不取消推理也不盲目重派。已确认的拒绝或执行错误才是 failed。原单若稍后成功，可再查取件。没有结果时请由机主停桥检查历史与原始输出，不删库或强制解锁。
- done 只说明桥在本地独占目录归档了原始 MP4，并记下 SHA-256、字节数。GET /v1/jobs/<id>/video 返回二进制，下载中断可整件重取。Mac 端须再验指纹、规格、帧数并完整解码，最后另查剪辑可用性。不能把生成回执当成 Mac 已收片。
- 停桥不终止 ComfyUI 现有任务。重启同一节点时沿用原配置文件、模板和状态目录。配置字节或输出路径变化会拒绝复用原目录。先收齐并核验旧任务，再为新配置启用新目录。不要清空原目录以绕过未决状态。
- 桥不落明文提示词或令牌到任务库，不将桥令牌转给 ComfyUI。原始 MP4 可能带有 ComfyUI 自己嵌入的提示词、模板元数据，回传前应核准其内容范围。
