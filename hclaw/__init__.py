"""hclaw —— Windows 优先、中文原生的本地化桌面智能体工作台。

顶层包只导出稳定的公共入口，内部模块按五层架构组织：

    基础设施层  hclaw.infra
    核心调度层  hclaw.core
    适配层      hclaw.core.runtime_adapter / hclaw.protocol
    扩展能力层  hclaw.ext
    交互展示层  hclaw.ui
"""

__version__ = "0.2.1"
__codename__ = "seed"

VERSION = __version__

