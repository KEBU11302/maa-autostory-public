# 托管与连续探索

[项目首页](../README.md) · [安装与关卡数据](USAGE.md) · [更新记录](../AutoStory/CHANGELOG.md)

## 打开实时值班台

Windows 下双击 [打开值班台.cmd](../AutoStory/打开值班台.cmd) 或 [打开值班台.vbs](../AutoStory/打开值班台.vbs)。也可以在 AutoStory 目录运行下面的命令。

```powershell
python -X utf8 -m autostory.ops_view --open
```

浏览器每 10 秒重新读取本机任务记录。连接中断时保留上一帧并提示重试。服务只监听本机回环地址的临时端口，连续 3 分钟没有访问便退出。若浏览器休眠后无法恢复，重新打开值班台即可。这个入口不会启动游戏、接管任务、写入告警历史或发送 webhook。

- 日常按各批次的 verified 累加核实场次。未核实的批次不计入胜场，部分完成会单独提示。
- 银凇监控需另行运行。只有同一局且时间有效的记录才会显示战况和详情链接。监控超过 90 秒未更新会提示“监控过期”，无法据此判定游戏卡死。“进展待核实”表示监控发现长时间无进展，或缺少有效监控且探索状态已超过 13 分钟没有更新。请先核对画面和日志。
- 静态报表和已打包的旧版 EXE 独立运行。更新源码后，重新打开本机实时入口即可使用新版。

## 生成离线快照

进入 AutoStory 目录，在已配置的 Python 环境中运行以下命令。

```powershell
python -X utf8 -m autostory.ops page
python -X utf8 -m autostory.ops status --json
```

打开本地 `runtime/ops/index.html`。首次运行没有历史记录时，页面只能显示可读取的状态。持续刷新可运行 `python -X utf8 -m autostory.ops watch --interval 60`。退出进程后停止刷新。命令不会启动游戏。可选 webhook 默认关闭。若启用，请将地址保存在本地 `ops.json`，参见 [ops.example.json](../AutoStory/ops.example.json)。

[observer.py](../AutoStory/autostory/observer.py) 提供独立的状态汇总函数，供离线分析。[实时入口](../AutoStory/autostory/ops_view.py) 与 [离线报表](../AutoStory/autostory/ops.py) 共用同一套状态判断。告警不会自行唤醒外部 AI。

## 接入实际设备前

- 托管脚本面向 Windows、MuMu 0、国服和 1280 × 720 识别坐标。设备地址与实例名称需匹配本机配置。部分双击脚本指定了 `.venv-gpu`，使用其他环境时请在已激活的环境里调用对应模块。
- [早晚托管](../AutoStory/care.py) 依赖本机首页账号模板、数字模板与基建参照图。请自行在本地准备，勿上传。缺少模板或无法确认账号时应停止操作。仓库不包含账号、定时任务、运行日志和训练室记录。
- [243 轮班](../AutoStory/shift243.py) 使用本地 `runtime/shift243/teams.json`。A 和 B 各为 13 个字符串的数组。数组顺序见 [shift_setup_1217.py](../AutoStory/shift_setup_1217.py) 中的 names，跳过首个空占位。每个字符串用空格分隔干员名。两班对应房间人数一致，共 62 个不重复人选。还需本地干员档案、房间截图与已核实的游戏内队列。不要直接套用其他账号的排班。
- [银凇止境](../AutoStory/autostory/sami_loop.py) 与 [黑流树海](../AutoStory/autostory/blackflow_loop.py) 共用设备，不能同时控制游戏。续接条件取决于实际画面和本地存档。原局不明确时先检查现场，避免重复开局。仓库不提供定制 DLL，银凇专用内核默认关闭。
- 作业站、补充索引和活动资源有各自时效。[作业来源配置](../AutoStory/job-sources.json) 中的离线索引、游戏数据和 MAA 资源需另行准备。部分测试依赖 `data/catalogue.json`、`data/job-source-*.json` 和上级 MAA 的 `resource` 目录。测试私有截图不随源码分发。
