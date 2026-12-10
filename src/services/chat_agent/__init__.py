"""
对话找商品的 PydanticAI 编排层。

- ``schemas``：模型可输出的强类型增量与终态结构
- ``deps``：运行期依赖与条件变更对比
- ``model_factory``：复用现有 OpenAI 兼容配置构造模型
- ``agent``：Agent 定义、只读工具、输出校验与流式桥接
"""
