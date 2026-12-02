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
  `admin_id`      VARCHAR(64)  NOT NULL                  COMMENT '管理员标识（应用生成）',
  `username`      VARCHAR(64)  NOT NULL                  COMMENT '登录用户名，统一小写保存',
  `display_name`  VARCHAR(64)  NOT NULL DEFAULT ''       COMMENT '界面展示名',
  `role`          VARCHAR(32)  NOT NULL DEFAULT 'admin'  COMMENT '角色，当前只有 admin',
  `password_hash` VARCHAR(255) NOT NULL                  COMMENT 'PBKDF2 密码哈希，不存明文',
  `is_active`     TINYINT(1)   NOT NULL DEFAULT 1        COMMENT '是否启用，停用后旧会话立即失效',
  `created_at`    DATETIME     NOT NULL                  COMMENT '创建时间',
  `updated_at`    DATETIME     NOT NULL                  COMMENT '最近修改时间',
  `last_login_at` DATETIME     NULL                      COMMENT '最近登录时间',
  PRIMARY KEY (`admin_id`),
  UNIQUE KEY `uk_username` (`username`)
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
  COMMENT='管理后台：知识变更单（非事实源，发布后写 Neo4j）';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_documents` (
  `filename`      VARCHAR(255) NOT NULL                  COMMENT 'docs/ 下的文件名',
  `size_bytes`    BIGINT       NOT NULL DEFAULT 0        COMMENT '文件大小',
  `uploaded_by`   VARCHAR(64)  NOT NULL DEFAULT 'admin'  COMMENT '上传人',
  `chunks`        INT          NOT NULL DEFAULT 0        COMMENT '最近一次索引的切片数',
  `index_version` VARCHAR(32)  NOT NULL DEFAULT ''       COMMENT '最近一次索引版本',
  `created_at`    DATETIME     NOT NULL                  COMMENT '上传时间',
  `updated_at`    DATETIME     NOT NULL                  COMMENT '最近索引时间',
  PRIMARY KEY (`filename`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='管理后台：文献上传元数据（文件本身在 docs/）';

CREATE TABLE IF NOT EXISTS `healthcare`.`management_config_overrides` (
  `config_key`    VARCHAR(80)  NOT NULL                  COMMENT '允许覆盖的配置键',
  `config_value`  VARCHAR(512) NOT NULL                  COMMENT '覆盖值（敏感项不在此表）',
  `updated_by`    VARCHAR(64)  NOT NULL DEFAULT 'admin'  COMMENT '修改人',
  `updated_at`    DATETIME     NOT NULL                  COMMENT '修改时间',
  PRIMARY KEY (`config_key`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='管理后台：配置覆盖项（下次启动生效）';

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
