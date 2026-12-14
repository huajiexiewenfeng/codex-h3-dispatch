# 从镜头单到 Mac 收片

[![Mac 上的 Codex 发送纸船任务，Windows 上的 NVIDIA 显卡生成视频，Mac 自动收片](overview.png)](overview.png)

[返回首页](../README.md) · [高清图](architecture.png) · [可编辑 SVG](architecture.svg)

![主机、受控桥和本机推理的边界](architecture.png)

## 指定 Windows 生成一个镜头

绿色箭头表示 Mac 主动发起的请求，蓝色箭头表示返回的数据。图里跨机的所有请求都只到桥接服务。Windows 上的 ComfyUI 只接受本机调用。Mac 不向桥上传可执行命令、路径或任意工作流。

```mermaid
sequenceDiagram
    autonumber
    actor User as 使用者
    participant Agent as Mac 上的 Codex
    participant Mac as h3-dispatch
    participant Gate as Windows 接单桥
    participant State as Windows SQLite
    participant GPU as 本机 ComfyUI 与 GPU
    User->>Agent: 确认镜头、设备、授权和生成次数
    Agent->>Mac: plan 读取镜头单
    Mac->>Gate: GET /v1/status
    Gate->>GPU: 检查队列、显存、节点和模型
    Gate-->>Mac: 就绪状态与可用规格
    Mac-->>Agent: 派单计划或等待原因
    Agent->>Mac: 获准后 run
    Mac->>Gate: 提交前复查状态
    Mac->>Mac: 计算稳定任务号，先写 run.json
    Mac->>Gate: POST /v1/jobs，任务号、规格名、提示词、种子
    Gate->>State: 按任务号和请求摘要查重
    alt 新任务且已就绪
        Gate->>State: 先持久化预留编号
        Gate->>GPU: 只提交一次固定模板
        GPU-->>Gate: 返回执行编号
        Gate->>State: 更新状态与执行编号
    else 相同任务
        Gate->>State: 读取原状态，不再生成
    end
    Gate-->>Mac: 任务回执
    loop 等待期间按原任务号查询
        Mac->>Gate: GET /v1/jobs/{id}
        Gate->>GPU: 查询历史与队列
        GPU-->>Gate: 进度或指定节点的输出
        Gate-->>Mac: 排队、运行、失败、未知或完成
    end
    opt 完成并取得字节数与 SHA-256
        Mac->>Gate: GET /v1/jobs/{id}/video
        Gate-->>Mac: 局域网传回 MP4
        Mac->>Mac: 比对文件，核对规格，完整解码
        Mac-->>Agent: 写 native.mp4 和 READY.json
        Agent-->>User: 汇报技术验收，另行看片
    end
```

## 为什么不会一掉线就再发一单

- **Mac 先写账。** 项目、版本、镜号与输入指纹决定任务号。首次发出生成请求前就记入 [run.json 的写入逻辑](../skills/h3-dispatch/scripts/dispatch.py)。同一目录只允许一个调度进程执行。
- **Windows 再查重。** [桥接服务](../skills/h3-dispatch/windows/bridge.py) 用独占 SQLite 保存任务和请求摘要。相同内容取原状态，同号不同内容返回 409。对下游的请求中断、无法确认是否受理时，保留原状态，避免盲目重发。
- **完成和收片分开。** [ComfyUI 适配器](../skills/h3-dispatch/windows/backends.py) 按执行编号查历史，仅接收固定保存节点的对应 MP4。桥归档文件并返回大小和 SHA-256。Mac 的 [取件与核验逻辑](../skills/h3-dispatch/scripts/mac_io.py) 再检查视频流、帧数和完整解码。
- **恢复沿用原目录。** 运行 `resume --collect-only`。已验文件指纹匹配就复用，已生成的同一文件可重新下载。状态未知、编号冲突或本地文件异常时，先核对原任务和历史。切换状态库、清空目录或改项目版本会破坏原来的查重条件。

## 还有哪些执行路径

| 路径 | 谁生成 | 谁取件 | 范围 |
| --- | --- | --- | --- |
| 文章真机路径 | 指定的一台 Windows | Mac 通过 HTTPS 拉回文件 | 单个独立的短镜头 |
| 回环演示 | ffmpeg 合成测试图案 | 同机临时桥，自动清理 | 只验证协议和收片，禁止用于成片 |
| 可选 Mac 本机路径 | 机主单独配置的兼容 mmh3 进程 | Mac 本地核验 | 默认关闭，无需跨机发送素材 |

项目里的 Manager 可以拆镜头、指定机器和复核结果。额外的云端协调者可以传递分工和状态，仓库本身不依赖云端转发视频。这里的“局域网直连”描述的是派单接口和原片的传输路径，Codex 的模型请求另行处理。
