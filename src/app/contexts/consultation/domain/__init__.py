"""领域层。

这一层是系统的心脏，也是唯一一个「不碰外部技术」的层：
    - 不 import neo4j / pymysql / redis / openai
    - 不知道 HTTP、不知道 JSON
    - 可以直接用纯 Python 单元测试

它由三部分组成：
    model    实体与值对象（Question、Answer、Evidence、QaType …）
    service  领域服务（跨对象、但又不属于任何单个对象的业务规则）
    port     抽象接口，由 infrastructure 实现（依赖倒置的「接口」那一半）
"""
