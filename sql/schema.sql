-- 咨询会话与轮次。
--
-- 用法：python -m app.initdb
-- （initdb 会读这个文件，按分号切分逐条执行，所以每条语句用分号结尾即可，
--   不要在这里写存储过程或触发器。）
--
-- 改造要点（多轮智能助手）：
--   conversations      一段咨询 = 一个会话
--   qa_answer_records  一条记录 = 会话中的一轮问答，靠 conversation_id + turn_index 归属
--
-- 老库升级：本文件的 CREATE TABLE IF NOT EXISTS 不会给已存在的表补列，
-- 补列逻辑放在 initdb 里（查 information_schema 后按需 ALTER），重复执行安全。
--
-- 设计说明：
--   answer_id / conversation_id 由应用生成（uuid hex），不使用自增主键——
--   记录可能在内存仓储和 MySQL 之间迁移，主键必须自带、不依赖数据库。
--   evidence_json 用 JSON 类型，写入时由 MySQL 校验格式，
--   读出来仍是字符串，解析在仓储层做（历史脏数据不该让整条记录读不出来）。

CREATE DATABASE IF NOT EXISTS `healthcare`
  DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `healthcare`.`conversations` (
  `conversation_id` VARCHAR(64)  NOT NULL                  COMMENT '会话唯一标识（应用生成）',
  `title`           VARCHAR(120) NOT NULL DEFAULT '新咨询' COMMENT '会话标题（首问自动生成，可改）',
  `operator`        VARCHAR(64)  NULL                      COMMENT '发起咨询的咨询人员',
  `turn_count`      INT          NOT NULL DEFAULT 0        COMMENT '已完成的轮次数',
  `last_question`   VARCHAR(512) NOT NULL DEFAULT ''       COMMENT '最近一轮问题，列表预览用',
  `created_at`      DATETIME     NOT NULL                  COMMENT '创建时间',
  `updated_at`      DATETIME     NOT NULL                  COMMENT '最近活动时间',
  PRIMARY KEY (`conversation_id`),
  KEY `idx_updated_at` (`updated_at`),
  KEY `idx_operator` (`operator`, `updated_at`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='咨询会话：一段多轮咨询';

CREATE TABLE IF NOT EXISTS `healthcare`.`qa_answer_records` (
  `answer_id`     VARCHAR(64)  NOT NULL                  COMMENT '轮次唯一标识（应用生成）',
  `conversation_id` VARCHAR(64) NULL                     COMMENT '所属会话，老数据为空',
  `turn_index`    INT          NOT NULL DEFAULT 0        COMMENT '会话内序号，从 1 开始',
  `interrupted`   TINYINT(1)   NOT NULL DEFAULT 0        COMMENT '是否为流式中断留下的半截回答',
  `question`      VARCHAR(512) NOT NULL                  COMMENT '原始问题，上限 500 字',
  `answer`        MEDIUMTEXT   NOT NULL                  COMMENT '回答正文',
  `answer_status` VARCHAR(20)  NOT NULL                  COMMENT 'answered / insufficient / degraded / failed',
  `reliability`   VARCHAR(20)  NOT NULL                  COMMENT 'supported / partial / insufficient',
  `notice`        VARCHAR(512) NOT NULL DEFAULT ''       COMMENT '对咨询人员的提示语',
  `evidence_json` JSON         NULL                      COMMENT '依据列表（知识图谱 / 文献）',
  `evidence_total` INT         NULL                      COMMENT '知识图谱真实命中总数；大于依据条数表示被截断',
  `rag_trace_json` JSON        NULL                      COMMENT '检索执行轨迹：命中数、最高分、索引版本、降级原因',
  `grounding_json` JSON        NULL                      COMMENT '接地校验结论：引用越界、数值溯源、字面重合',
  `used_model`    TINYINT(1)   NOT NULL DEFAULT 0        COMMENT '正文是否由模型生成（0=模板）',
  `operator`      VARCHAR(64)  NULL                      COMMENT '提问的咨询人员',
  `created_at`    DATETIME     NOT NULL                  COMMENT '创建时间',
  PRIMARY KEY (`answer_id`),
  KEY `idx_created_at` (`created_at`),
  KEY `idx_conversation` (`conversation_id`, `turn_index`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='咨询问答轮次：一轮问答 + 依据 + 归属会话';

-- 管理后台。
--
-- 事实源仍是 Neo4j（已发布知识）和 docs/ + Milvus（已发布文献）。
-- 下面几张表只存「变更过程」和「运维痕迹」，不存业务事实：
--   management_admins             管理人员账号（密码只存哈希）
--   management_admin_sessions     登录会话（只存令牌摘要，可单独撤销）
--   management_knowledge_changes  提交—审核—发布的状态机草稿
--   management_documents          文献文件的上传元数据
--   management_config_overrides   管理端可改的配置覆盖项
--   management_audit_logs         管理操作审计

CREATE TABLE IF NOT EXISTS `healthcare`.`management_admins` (
  `admin_id`      VARCHAR(64)  NOT NULL                  COMMENT '管理人员标识（应用生成）',
  `username`      VARCHAR(64)  NOT NULL                  COMMENT '登录用户名，统一小写保存',
  `display_name`  VARCHAR(64)  NOT NULL DEFAULT ''       COMMENT '界面展示名',
  `role`          VARCHAR(32)  NOT NULL DEFAULT 'manager' COMMENT '角色：manager（统一管理人员）',
  `permissions_json` JSON      NULL                      COMMENT '功能权限键数组，所有账号均按此生效',
  `password_hash` VARCHAR(255) NOT NULL                  COMMENT 'PBKDF2 密码哈希，不存明文',
  `is_active`     TINYINT(1)   NOT NULL DEFAULT 1        COMMENT '是否启用，停用后旧会话立即失效',
  `created_at`    DATETIME     NOT NULL                  COMMENT '创建时间',
  `updated_at`    DATETIME     NOT NULL                  COMMENT '最近修改时间',
  `last_login_at` DATETIME     NULL                      COMMENT '最近登录时间',
  PRIMARY KEY (`admin_id`),
  UNIQUE KEY `uk_username` (`username`),
  KEY `idx_admin_role_active` (`role`, `is_active`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='管理后台：管理人员账号';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_admin_sessions` (
  `session_id`  VARCHAR(64)  NOT NULL                  COMMENT '会话标识（应用生成）',
  `admin_id`    VARCHAR(64)  NOT NULL                  COMMENT '所属管理员',
  `token_hash`  CHAR(64)     NOT NULL                  COMMENT '登录令牌的 SHA-256 摘要，不存明文',
  `expires_at`  DATETIME     NOT NULL                  COMMENT '过期时间',
  `revoked_at`  DATETIME     NULL                      COMMENT '主动退出/重置密码后的撤销时间',
  `created_at`  DATETIME     NOT NULL                  COMMENT '签发时间',
  PRIMARY KEY (`session_id`),
  UNIQUE KEY `uk_token_hash` (`token_hash`),
  KEY `idx_admin_id` (`admin_id`),
  KEY `idx_expires_at` (`expires_at`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='管理后台：账号登录会话';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_knowledge_changes` (
  `change_id`     VARCHAR(64)  NOT NULL                  COMMENT '变更单标识（应用生成）',
  `label`         VARCHAR(32)  NOT NULL                  COMMENT '节点标签，白名单内',
  `name`          VARCHAR(128) NOT NULL                  COMMENT '知识对象名称',
  `payload_json`  JSON         NOT NULL                  COMMENT '属性与关系，写入 Neo4j 前经白名单校验',
  `status`        VARCHAR(20)  NOT NULL DEFAULT 'draft' COMMENT 'draft/pending_review/approved/published/rejected',
  `review_note`   VARCHAR(512) NOT NULL DEFAULT ''       COMMENT '审核意见或驳回原因',
  `created_by`    VARCHAR(64)  NOT NULL DEFAULT 'admin' COMMENT '单角色版本，固定为 admin',
  `published_at`  DATETIME     NULL                      COMMENT '发布时间，未发布为空',
  `created_at`    DATETIME     NOT NULL                  COMMENT '创建时间',
  `updated_at`    DATETIME     NOT NULL                  COMMENT '最近修改时间',
  PRIMARY KEY (`change_id`),
  KEY `idx_status` (`status`, `updated_at`),
  KEY `idx_name` (`name`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='管理后台：旧版合并知识变更单（保留存量数据，已拆分为节点/关系两张表）';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_node_changes` (
  `change_id`       VARCHAR(64)  NOT NULL                  COMMENT '节点变更单标识（应用生成）',
  `label`           VARCHAR(32)  NOT NULL                  COMMENT '节点标签，白名单内',
  `name`            VARCHAR(128) NOT NULL                  COMMENT '节点名称',
  `properties_json` JSON         NOT NULL                  COMMENT '节点属性，写入 Neo4j 前经白名单校验',
  `status`          VARCHAR(20)  NOT NULL DEFAULT 'draft' COMMENT 'draft/pending_review/approved/published/rejected',
  `review_note`     VARCHAR(512) NOT NULL DEFAULT ''       COMMENT '审核意见或驳回原因',
  `created_by`      VARCHAR(64)  NOT NULL DEFAULT 'admin' COMMENT '创建人',
  `published_at`    DATETIME     NULL                      COMMENT '发布时间，未发布为空',
  `created_at`      DATETIME     NOT NULL                  COMMENT '创建时间',
  `updated_at`      DATETIME     NOT NULL                  COMMENT '最近修改时间',
  PRIMARY KEY (`change_id`),
  KEY `idx_node_status` (`status`, `updated_at`),
  KEY `idx_node_name` (`label`, `name`),
  KEY `idx_node_updated` (`updated_at`, `change_id`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='节点管理子模块：节点变更单（非事实源，发布后写 Neo4j）';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_relation_changes` (
  `change_id`     VARCHAR(64)  NOT NULL                  COMMENT '关系变更单标识（应用生成）',
  `source_label`  VARCHAR(32)  NOT NULL                  COMMENT '源节点标签，白名单内',
  `source_name`   VARCHAR(128) NOT NULL                  COMMENT '源节点名称',
  `relation_type` VARCHAR(64)  NOT NULL                  COMMENT '关系类型，白名单内',
  `target_label`  VARCHAR(32)  NOT NULL                  COMMENT '目标节点标签，由关系类型确定',
  `target_name`   VARCHAR(128) NOT NULL                  COMMENT '目标节点名称',
  `status`        VARCHAR(20)  NOT NULL DEFAULT 'draft' COMMENT 'draft/pending_review/approved/published/rejected',
  `review_note`   VARCHAR(512) NOT NULL DEFAULT ''       COMMENT '审核意见或驳回原因',
  `created_by`    VARCHAR(64)  NOT NULL DEFAULT 'admin' COMMENT '创建人',
  `published_at`  DATETIME     NULL                      COMMENT '发布时间，未发布为空',
  `created_at`    DATETIME     NOT NULL                  COMMENT '创建时间',
  `updated_at`    DATETIME     NOT NULL                  COMMENT '最近修改时间',
  PRIMARY KEY (`change_id`),
  KEY `idx_relation_status` (`status`, `updated_at`),
  KEY `idx_relation_source` (`source_label`, `source_name`, `relation_type`),
  KEY `idx_relation_target` (`target_label`, `target_name`),
  KEY `idx_relation_updated` (`updated_at`, `change_id`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='关系管理子模块：关系变更单（非事实源，发布后写 Neo4j）';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_documents` (
  `doc_id`         VARCHAR(64)  NOT NULL DEFAULT ''       COMMENT '文献标识（文件名 slug + 哈希），与向量库 doc_id 一致',
  `filename`       VARCHAR(255) NOT NULL                  COMMENT 'docs/ 下的文件名',
  `title`          VARCHAR(512) NOT NULL DEFAULT ''       COMMENT '文献标题（PDF 元数据或首页推断）',
  `authors`        VARCHAR(1024) NOT NULL DEFAULT ''      COMMENT '作者，多个以分号分隔',
  `publish_year`   SMALLINT UNSIGNED NOT NULL DEFAULT 0   COMMENT '发表年份，未知为 0',
  `abstract`       TEXT         NULL                      COMMENT '摘要',
  `doi`            VARCHAR(128) NOT NULL DEFAULT ''       COMMENT 'DOI',
  `content_hash`   CHAR(64)     NOT NULL DEFAULT ''       COMMENT '文件正文 SHA256，用于一致性核对',
  `size_bytes`     BIGINT       NOT NULL DEFAULT 0        COMMENT '文件大小',
  `uploaded_by`    VARCHAR(64)  NOT NULL DEFAULT 'admin'  COMMENT '上传人',
  `chunks`         INT          NOT NULL DEFAULT 0        COMMENT '该文献最近一次索引的切片数',
  `index_version`  VARCHAR(32)  NOT NULL DEFAULT ''       COMMENT '最近一次索引版本',
  `status`         VARCHAR(16)  NOT NULL DEFAULT 'active' COMMENT '状态：active / deleted',
  `created_at`     DATETIME     NOT NULL                  COMMENT '上传时间',
  `updated_at`     DATETIME     NOT NULL                  COMMENT '最近索引时间',
  PRIMARY KEY (`filename`),
  KEY `idx_doc_id` (`doc_id`),
  KEY `idx_title` (`title`),
  KEY `idx_publish_year` (`publish_year`),
  KEY `idx_index_version` (`index_version`),
  KEY `idx_doc_status_filename` (`status`, `filename`),
  KEY `idx_doc_status_year` (`status`, `publish_year`, `filename`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='管理后台：文献元数据事实源（文件本身在 docs/）';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_document_chunks` (
  `chunk_id`      VARCHAR(64)  NOT NULL                  COMMENT '块标识，与 Milvus 主键 id 一致',
  `doc_id`        VARCHAR(64)  NOT NULL                  COMMENT '文献标识',
  `filename`      VARCHAR(255) NOT NULL                  COMMENT 'docs/ 下的文件名',
  `chunk_seq`     INT          NOT NULL                  COMMENT '切片序号，从 0 开始',
  `page`          INT          NOT NULL DEFAULT 0        COMMENT '原 PDF 页码，从 1 开始',
  `text_hash`     CHAR(64)     NOT NULL DEFAULT ''       COMMENT '切片正文 SHA256，用于核对向量内容',
  `index_version` VARCHAR(32)  NOT NULL DEFAULT ''       COMMENT '所属索引版本',
  `created_at`    DATETIME     NOT NULL                  COMMENT '写入时间',
  PRIMARY KEY (`chunk_id`),
  KEY `idx_chunk_doc` (`doc_id`, `chunk_seq`),
  KEY `idx_chunk_version` (`index_version`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='管理后台：MySQL 元数据与 Milvus 向量记录的切片映射';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_index_versions` (
  `version`            VARCHAR(32)  NOT NULL             COMMENT '索引版本指纹',
  `embedding_model`    VARCHAR(256) NOT NULL DEFAULT ''  COMMENT '向量模型',
  `chunk_size`         INT          NOT NULL DEFAULT 0   COMMENT '切片长度',
  `chunk_overlap`      INT          NOT NULL DEFAULT 0   COMMENT '切片重叠',
  `total_chunks`       INT          NOT NULL DEFAULT 0   COMMENT '切片总数',
  `total_documents`    INT          NOT NULL DEFAULT 0   COMMENT '文献总数',
  `schema_fingerprint` VARCHAR(256) NOT NULL DEFAULT ''  COMMENT '检索 schema 指纹',
  `is_active`          TINYINT(1)   NOT NULL DEFAULT 0   COMMENT '是否当前生效版本',
  `built_at`           VARCHAR(32)  NOT NULL DEFAULT ''  COMMENT '构建时间（ISO 字符串）',
  `created_at`         DATETIME     NOT NULL             COMMENT '记录时间',
  PRIMARY KEY (`version`),
  KEY `idx_active_version` (`is_active`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='管理后台：索引版本指纹，与 milvus_manifest.json 对应';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_config_overrides` (
  `config_key`    VARCHAR(80)  NOT NULL                  COMMENT '允许覆盖的配置键',
  `config_value`  VARCHAR(512) NOT NULL                  COMMENT '覆盖值（敏感项不在此表）',
  `updated_by`    VARCHAR(64)  NOT NULL DEFAULT 'admin'  COMMENT '修改人',
  `updated_at`    DATETIME     NOT NULL                  COMMENT '修改时间',
  PRIMARY KEY (`config_key`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='管理后台：配置覆盖项（保存后立即生效，重启后继续生效）';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_audit_logs` (
  `log_id`        VARCHAR(64)  NOT NULL                  COMMENT '审计标识（应用生成）',
  `operator`      VARCHAR(64)  NOT NULL DEFAULT 'admin'  COMMENT '操作人（单角色版本固定 admin）',
  `action`        VARCHAR(64)  NOT NULL                  COMMENT '动作：knowledge.submit / document.delete 等',
  `target_type`   VARCHAR(32)  NOT NULL DEFAULT ''       COMMENT '对象类型',
  `target_id`     VARCHAR(128) NOT NULL DEFAULT ''       COMMENT '对象标识',
  `detail_json`   JSON         NULL                      COMMENT '变更前后摘要，不含敏感值',
  `created_at`    DATETIME     NOT NULL                  COMMENT '操作时间',
  PRIMARY KEY (`log_id`),
  KEY `idx_created_at` (`created_at`),
  KEY `idx_action` (`action`, `created_at`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='管理后台：操作审计';
