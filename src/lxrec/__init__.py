"""lxrec —— LX Music（洛雪）独立推荐推送系统。

包结构：
- data/      可复现基准数据生成、公开数据集适配
- signals/   细粒度播放行为信号（规则、会话、存储、采集）
- rec/       三层融合推荐引擎（音频 embedding / 协同 / 标签图谱）
- eval/      离线评测、消融、仿真收敛实验
- lx/        与洛雪桌面版对接（开放 API、Scheme URL）
"""

__version__ = "0.1.0"
