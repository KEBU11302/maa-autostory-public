# MAA 自动推图助手（MAA AutoStory）

> 公开源码快照 · v0.9.72 · 非 MAA 官方项目 · 仓库：<https://github.com/KEBU11302/maa-autostory-public>

MAA 自动推图助手是面向《明日方舟》的 Windows 本地辅助工具，通过 MAA 的 Python API 和 ADB 实现关卡扫描、作业匹配、演习及作战结果核验。这是独立社区项目，与 MAA 官方团队无隶属关系。

**源码已包含在本仓库中**：核心逻辑在 [`autostory/`](AutoStory/autostory)，任务入口为 [`worker.py`](AutoStory/worker.py)。可点击 GitHub 页面上的 **Code → Download ZIP** 下载，或执行：

```powershell
git clone https://github.com/KEBU11302/maa-autostory-public.git
```

**源码更新 · [推图、日常与离线验证](docs/OPERATIONS.md#离线验证)**

- 普通推图会保留混合搜索页中关卡和难度都匹配的作业，继续补搜其他来源。现场已经满星的关卡可跳过演习。旧关补打中断后优先处理尚未尝试的关卡。
- 日常按材料库存分配批次，分开显示已核实消耗和开战后待核实的理智。银凇按普通节点敌人总数筛选经验，重连前等待内核停止并处理迟到的结算。
- 下载后在 `AutoStory` 目录运行 `python -B -X utf8 verify_updates.py` 可执行不依赖 MAA 资源的离线测试。本轮更新只发布源码，桌面打包版本仍为 v0.9.72。

**[托管与连续探索](docs/OPERATIONS.md)**

- 双击 [打开值班台.cmd](AutoStory/打开值班台.cmd)，每 10 秒查看任务进度、代理核实场次和银凇战况。也可生成[离线快照](docs/OPERATIONS.md#生成离线快照)。
- 在值班台打开[肉鸽复盘](docs/OPERATIONS.md#肉鸽复盘)，按关卡查看失败次数、结算难度、计划首发与换层异常。
- [六主题集成战略入口](AutoStory/ROGUELIKE.md) 可只读预览候选作业。傀影、水月、萨卡兹和界园从已核实的空闲入口启动，银凇与黑流各自提供自适应连刷。
- [银凇止境](AutoStory/autostory/sami_loop.py) 支持在已识别的地图节点存档让行，并在恢复时复核主题、楼层和地图。
- [日常托管](AutoStory/care.py) 与 [基建轮班](AutoStory/shift243.py) 共享时间窗口。需要自行配置本地模板及班表。

**[黑流树海自动优化](AutoStory/BLACKFLOW.md)** 提供独立的[源码入口](AutoStory/autostory/blackflow.py)。它根据每局的部署记录、单关结果和生命值变化，为下次探索选择部署顺序。当前覆盖前三层的 17 张常规地图，仍在进行实战验证。 机械师连刷可用 `--preview` 只读预览，或从[自适应连刷入口](AutoStory/启动黑流自适应连刷.cmd)启用按原版败率调整部署的模式。

**[旧关自动补打](AutoStory/autostory/backlog.py)**。桌面端点「旧关自动补打」，网页端选「辅助操作 → 旧关自动补打」。首次使用请先[准备关卡数据并扫描进度](docs/USAGE.md)。程序会跨章节复查缺星记录，演习满星后再消耗理智。

仓库提供源码和开发文档。运行需要另行准备 MAA、模拟器和本地数据。许可状态见文末。

## 目录结构

```text
AutoStory/    源码、配置、启动脚本、测试与构建工具
docs/         使用指南与贡献说明
README.md     项目介绍
```

运行前，将仓库内的整个 `AutoStory` 文件夹放到 MAA 安装目录下；进入该文件夹后执行使用指南中的命令。

## 源码导航

| 路径 | 作用 |
|---|---|
| [`autostory/`](AutoStory/autostory) | 核心包：控制器、导航、OCR/视觉、作业、恢复、状态；`autostory/core.py` 封装 MaaCore 任务 |
| [`worker.py`](AutoStory/worker.py) | 命令行任务入口；获取任务锁、写状态、分发 scan/run 等动作 |
| [`server.py`](AutoStory/server.py) | 仅监听 `127.0.0.1` 的控制面；提供页面 API 并启动 worker |
| [`desktop.py`](AutoStory/desktop.py) | 统一启动入口：desktop / `--server` / `--worker` / 自检 |
| [`web/index.html`](AutoStory/web/index.html) | 本地控制台单页；由 `server.py` 注入进程级随机 token |
| [`tests/`](AutoStory/tests) | unittest 回归；部分用例依赖未随仓库提供的夹具 |
| [`packaging/`](AutoStory/packaging) | PyInstaller spec、构建/安装/审计脚本、C# WebView2 host |

最短阅读路径：`worker.py` → `autostory/controller.py` → `autostory/navigation.py` → `autostory/core.py`；控制面从 `server.py` 和 `desktop.py` 进入。

## 能做什么

- **关卡扫描与断点续跑**：读取普通、突袭等难度进度并逐关保存；中断后可从检查点继续，未识别状态保留为未知。
- **作业匹配与执行**：从公开作业源获取作业，按关卡、难度、干员与练度筛选；按配置先演习、再正式作战，并回读结算和地图标记；0 理智且无演习入口的关卡走单独分支。
- **干员与练度核对**：通过 MAA `OperBox` 刷新干员并写回 MAA 快照；对候选干员补读技能/专精信息。
- **失败记录与换作业**：按作业内容与实际队伍记录失败；续跑时跳过相同条件，预算或候选耗尽时停止/跳过。
- **本地控制面**：网页或桌面窗口显示进度、日志和停止按钮；服务只绑定回环地址。
- **可选 GPU OCR**：配置可请求 DirectML；运行库缺少 DML provider 时会回退 CPU 并记录原因。

### 本版的自动补打范围

- 已识别的主线与往期活动普通关、突袭关可进入补打队列。程序会复查关卡、难度、星级和理智。未扫描或未确认的关卡保留原状态。
- 同一关尝试两份作业后，若还有其他可负担的目标，先让其他关卡尝试，再回头继续。程序记录失败作业和对应阵容，避免重复尝试。
- MAA 明确确认某个技能等级不足时，程序可在作者指定的替补组内重新匹配，并按配置借用一名助战。旧关补打不会自动升级干员、用理智药或源石。
- 本版在 MAA v6.21.1 上验证了 R8-9 突袭的替补重选、演习、正式作战与地图满星复查。固定编队、地图缺失、仅开放剧情和部分高难关卡仍有限制。

## 使用与文档

| 需要做什么 | 入口 |
| --- | --- |
| 准备环境、配置设备、生成关卡目录、从源码启动 | [使用指南](docs/USAGE.md) |
| 查看构建方法、兼容性限制和测试要求 | [使用与开发指南](docs/USAGE.md) |
| 反馈问题、提交改动、处理日志与隐私 | [贡献说明](docs/CONTRIBUTING.md) |
| 查阅旧版本开发与实机验证记录 | [历史记录](AutoStory/CHANGELOG.md)（按原文件名折叠） |

程序依赖 Windows、MAA 运行时、ADB 和模拟器，关卡数据需自行准备。当前源码不等于完整安装包，也不保证全章节无人值守通关；具体限制见使用指南。

通过 [Issues](https://github.com/KEBU11302/maa-autostory-public/issues) 反馈问题或建议，请附版本、环境、复现步骤和脱敏日志。

## 许可与第三方权利

本仓库目前公开展示源码，**尚未添加开源许可证**。修改、再分发及商业使用的授权方式待维护者明确。

MAA、游戏素材、OCR 模型、WebView2 SDK 和作业数据等第三方内容遵循各自的许可与使用条款，本仓库不改变其授权条件。
