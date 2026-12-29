# 银凇与黑流战术试验源码

默认入口不会启用试验内核。普通探索与试验探索的学习记录分别保存，已启动的任务和原局续接仍按原版本执行。适用条件见[集成战略说明](../ROGUELIKE.md)。

| 文件 | 用途 |
| --- | --- |
| [Decision.hpp](Decision.hpp)、[Observer.hpp](Observer.hpp) | 汇总战场状态和操作证据，检查技能重试与可用动作 |
| [PauseGuard.hpp](PauseGuard.hpp)、[Relief.hpp](Relief.hpp)、[Opening.hpp](Opening.hpp) | 暂停复核、限定关卡补位和开局候选检查 |
| [opening.py](opening.py)、[deployment.py](deployment.py) | 离线核对开局手牌、费用、格子变化。识别一致仍不能单独证明部署身份 |
| [tactics_native.py](../autostory/tactics_native.py)、[tactics_report.py](../autostory/tactics_report.py) | 校验内核选择和原局版本，整理动作与结算反馈 |

从 AutoStory 目录执行 `python -B -X utf8 verify_updates.py` 可运行离线战术测试。测试不加载定制 DLL。

[build.py](build.py) 和 [overlay.cmake](overlay.cmake) 是针对本地匹配版本的可选开发工具。构建依赖单独准备的 MAA 源码及其依赖、Windows x64 编译工具和 CMake。默认查找相对 AutoStory 的 `../skill_timing_rl/maa_src`，构建前会检查两个源文件的版本。指纹不匹配时应核对上游变更。构建工具仅修改构建目录中的副本。仓库不提供 MAA 源码树、编译产物、游戏资源、个人存档或试验启用标记。
