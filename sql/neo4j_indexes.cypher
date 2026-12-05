// 图谱列表页索引：节点标签 + name 的范围索引。
// 图谱列表/端点精确筛选（$source_name / $target_name）与按名称排序都能命中；
// keyword CONTAINS 仍走扫描，如需进一步优化可再建全文索引并改写 Cypher。
// 执行方式（任选其一）：
//   cypher-shell -u neo4j -p <password> -d neo4j -f sql/neo4j_indexes.cypher
//   或把下面每条语句粘到 Neo4j Browser 执行。全部带 IF NOT EXISTS，可重复运行。

CREATE INDEX graph_node_name_Disease IF NOT EXISTS FOR (n:Disease) ON (n.name);
CREATE INDEX graph_node_name_Symptom IF NOT EXISTS FOR (n:Symptom) ON (n.name);
CREATE INDEX graph_node_name_Drug IF NOT EXISTS FOR (n:Drug) ON (n.name);
CREATE INDEX graph_node_name_Food IF NOT EXISTS FOR (n:Food) ON (n.name);
CREATE INDEX graph_node_name_Check IF NOT EXISTS FOR (n:Check) ON (n.name);
CREATE INDEX graph_node_name_Department IF NOT EXISTS FOR (n:Department) ON (n.name);
CREATE INDEX graph_node_name_Producer IF NOT EXISTS FOR (n:Producer) ON (n.name);
