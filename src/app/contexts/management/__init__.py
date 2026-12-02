"""管理类限界上下文。

与 consultation 并列：consultation 服务咨询人员（只读问答），
management 服务系统管理员（配置、知识发布、文献与运行管理）。

依赖方向仍然是 interfaces → application → domain ← infrastructure。
管理端会写 Neo4j，但 consultation 的只读客户端与只读端口保持不变。
"""
