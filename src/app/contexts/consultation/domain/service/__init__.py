"""领域服务。

放「跨多个领域对象、但不属于任何单个对象」的业务规则。
典型成员（下一步实现）：

    question_classifier.py   问题理解：识别大健康对象与用户意图，产出 Interpretation
    answer_composer.py       把知识事实组织成咨询人员能直接读的回答

为什么不做成实体方法？因为「理解一句话」不属于 Question，也不属于 Answer，
它是两个对象之间的转换规则。
"""
