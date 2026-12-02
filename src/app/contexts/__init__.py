"""限界上下文（Bounded Context）。

一个上下文 = 一块能独立演进的业务能力，内部自带四层：

    domain          领域层：业务对象、规则、抽象接口。不 import 任何外部 SDK
    application     应用编排层：组织一次完整用例，只调度不干活
    infrastructure  基础设施层：Neo4j / MySQL / Milvus / LLM 的具体实现
    interfaces      接口层：HTTP 路由、请求响应模型

依赖方向只能自上而下：interfaces → application → domain ← infrastructure
（infrastructure 实现 domain 定义的接口，所以箭头最终指回 domain，这就是依赖倒置）

当前只有 consultation（咨询）一个上下文。以后加「知识维护」「销售助手」，
就在这里并列新建目录，互不影响。
"""
