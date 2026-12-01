-- 咨询问答记录表。
--
-- 用法：python -m app.initdb
-- （initdb 会读这个文件，按分号切分逐条执行，所以每条语句用分号结尾即可，
--   不要在这里写存储过程或触发器。）
--
-- 设计说明：
--   answer_id 由应用生成（uuid hex），不使用自增主键——
--   记录可能在内存仓储和 MySQL 之间迁移，主键必须自带、不依赖数据库。
--   evidence_json 用 JSON 类型，写入时由 MySQL 校验格式，
--   读出来仍是字符串，解析在仓储层做（历史脏数据不该让整条记录读不出来）。

CREATE DATABASE IF NOT EXISTS `healthcare`
  DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `healthcare`.`qa_answer_records` (
  `answer_id`     VARCHAR(64)  NOT NULL                  COMMENT '回答唯一标识（应用生成）',
  `question`      VARCHAR(512) NOT NULL                  COMMENT '原始问题，上限 500 字',
  `answer`        MEDIUMTEXT   NOT NULL                  COMMENT '回答正文',
  `answer_status` VARCHAR(20)  NOT NULL                  COMMENT 'answered / insufficient / degraded / failed',
  `reliability`   VARCHAR(20)  NOT NULL                  COMMENT 'supported / partial / insufficient',
  `notice`        VARCHAR(512) NOT NULL DEFAULT ''       COMMENT '对咨询人员的提示语',
  `evidence_json` JSON         NULL                      COMMENT '依据列表（知识图谱 / 文献）',
  `operator`      VARCHAR(64)  NULL                      COMMENT '提问的咨询人员',
  `review_status` VARCHAR(20)  NOT NULL DEFAULT 'pending' COMMENT 'pending / approved / rejected',
  `final_reply`   TEXT         NULL                      COMMENT '审核定稿后对外回复的内容',
  `reviewer`      VARCHAR(64)  NULL                      COMMENT '审核人',
  `reviewed_at`   DATETIME     NULL                      COMMENT '审核时间',
  `created_at`    DATETIME     NOT NULL                  COMMENT '创建时间',
  PRIMARY KEY (`answer_id`),
  KEY `idx_created_at` (`created_at`),
  KEY `idx_review_status` (`review_status`, `created_at`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci
  COMMENT='咨询问答记录：一问一答 + 依据 + 审核状态';
