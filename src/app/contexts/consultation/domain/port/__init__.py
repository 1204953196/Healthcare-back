"""领域层对外部的抽象接口（端口）。

这里是「依赖倒置」的接口那一半：
    domain 只声明「我需要什么能力」
    infrastructure 负责「用什么技术实现」

好处很直接：
    - 换数据库只改 infrastructure，domain 一行不动
    - 写测试时可以塞假实现，不需要真连 Neo4j
"""
