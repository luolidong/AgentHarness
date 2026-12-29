# 参考业务案例

[文档首页](../README.md) · [插件开发](../plugins/README.md)

三个示范插件使用同一 Harness，并非三套框架。

| 业务 | 代码 | 体验 |
|---|---|---|
| 工单分析（support） | [support.py](../../harness_plugins/support.py) | `python -m examples.execution_demo --plugin support --decision approve` |
| 量化研究（quant） | [quant.py](../../harness_plugins/quant.py) | `python -m examples.execution_demo --plugin quant --decision approve` |
| 知识目录（knowledge） | [manifest.json](../../harness_plugins/knowledge/manifest.json) | `python -m harness_sdk check harness_plugins/knowledge/manifest.json --fixture harness_plugins/knowledge/fixture.json` |

工单独立部署见 [部署清单示例](../../examples/deployment.support.json)，验证无需注册量化插件。受控写入示例 `python -m examples.action_demo` 使用合成外部账本，并非生产写入。

量化独立领域和早期 M0–M4 的兼容入口见 [量化业务案例](quant/README.md)。它们不是通用框架的依赖或 GA 门槛。
