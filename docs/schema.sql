-- =============================================================================
-- lobeai 手动 SQL 运维说明 (prancy-splashing-goblet 计划配套)
-- =============================================================================
-- 重要：本文件内的 SQL 全部为**人工运维参考**，lobeai 程序永远不会读取或执行
-- 这里的语句。lobeai 运行期间不会自动迁移 `users_center` / `activation_codes` /
-- `tokens`，所有变更必须由 DBA 人工审核后手动执行。
--
-- 历史背景：2026-07 完成 OpenWebUI 服务剥离 + default/vip/svip 三种 API 套餐
-- 下线，lobeai 剩余业务：
--   1) NewAPI 用户注册 / 登录校验 / 重置密码
--   2) Claude Code 激活码生成 / 兑换 (通过 server_b 委派)
--   3) group="api" 批量令牌 (data/api.json 配置)
--   4) OpenRouter 模型价格查询
--
-- -----------------------------------------------------------------------------
-- 1) 盘点仍未使用的 default/vip/svip 历史激活码
--    用途：估算客服换码工作量；建议先看数量再决定是否作废
-- -----------------------------------------------------------------------------
SELECT plan_level, days, COUNT(*) AS unused_count
  FROM activation_codes
 WHERE plan_level IN ('default', 'vip', 'svip')
   AND used_at IS NULL
 GROUP BY plan_level, days
 ORDER BY plan_level, days;

-- -----------------------------------------------------------------------------
-- 2) 【可选】把历史套餐未使用激活码标记为作废 (保留行便于审计)
--    注意：不执行 DELETE；used_by 字段会被填为固定字符串，可追溯
-- -----------------------------------------------------------------------------
-- UPDATE activation_codes
--    SET used_at = NOW(), used_by = 'retired-plan-prancy-splashing-goblet'
--  WHERE plan_level IN ('default', 'vip', 'svip')
--    AND used_at IS NULL;

-- -----------------------------------------------------------------------------
-- 3) 盘点仍挂着旧 group 的 NewAPI 存量令牌
--    用途：评估 token 失效流程；套餐下线后这些 token 不再自动同步 model_limits
-- -----------------------------------------------------------------------------
SELECT "group", COUNT(*) AS alive_count
  FROM tokens
 WHERE "group" IN ('default', 'vip', 'svip')
   AND deleted_at IS NULL
 GROUP BY "group"
 ORDER BY "group";

-- -----------------------------------------------------------------------------
-- 4) users_center.plan_level 保持原值不迁移
--    该字段已退化为历史信息字段，不再参与 lobeai 任何业务判断。
--    建议：保留列、不更新值，避免影响前端兼容 (旧 user 可能仍依赖此字段展示)。
--    若确认前端已全部下线，才可执行：
--    -- ALTER TABLE users_center DROP COLUMN plan_level;
-- -----------------------------------------------------------------------------
-- (no SQL, 仅为说明)

-- -----------------------------------------------------------------------------
-- 5) openwebui 库的处理 (可选，需人工备份后操作)
--    lobeai 不再连接 openwebui DB；该库残留的 user/settings 数据可整库备份后
--    由 DBA 决定 DROP。lobeai 自身**不会**触发 DROP DATABASE。
-- -----------------------------------------------------------------------------
-- (no SQL, 仅为说明)

-- -----------------------------------------------------------------------------
-- 6) 服务器运行时残留文件清理
--    代码中已无任何路径引用 data/pricing_plan.json；可由运维直接删除：
--    rm -f /root/claude-web/data/pricing_plan.json
-- -----------------------------------------------------------------------------

-- =============================================================================
-- 附：表结构参考 (仅说明，DDL 不在本文件)
--   - users_center: (name, email, plan_level, plan_price, days_left,
--                    quota_left, recharge, token, ...)
--   - activation_codes: (encrypted_code, plan_level, days, code_id,
--                        quota, created_at, used_at, used_by)
--   - tokens: (id, key, name, status, remain_quota, unlimited_quota,
--              model_limits_enabled, model_limits, "group", expired_time, ...)
-- =============================================================================


-- -----------------------------------------------------------------------------

-- -----------------------------------------------------------------------------
-- 7) 邀请系统 invite_bindings / invite_rewards 已迁移至 claude_agent 库
--    说明：早期 lobeai 的 activation_codes/users_center 落在 oneapi 属于设计缺陷，
--    邀请系统为自有业务，表已改落在 claude_agent 库（见 /docs/schema.sql 第 14 节）
--    本文件不再建表，运维请在 claude_agent 库执行 /docs/schema.sql
-- -----------------------------------------------------------------------------
-- （已迁移，无 DDL）

-- -----------------------------------------------------------------------------
-- 8) 【需人工执行】激活码额度清零 / 退回 审计表（A 端 oneapi 库）
--    配套接口（仅管理员）：
--      POST /api/admin/activation-code/lookup   按激活码反查使用邮箱
--      POST /api/admin/activation-code/revoke   清零全部额度 / 只退回该码面额
--    用途：
--      a) 审计：谁（operator）在什么时候对哪个激活码（code_id）/哪个邮箱
--         （email）做了清零或退回，操作前后额度各是多少；
--      b) 幂等：mode='refund' 前先查本表，已有记录则拒绝，防重复扣额度。
--         审计表不存在时接口会 fail-closed 拒绝执行（不会“无审计”地扣额度）。
--    注意：本表在 A 端 oneapi 库（与 activation_codes 同库），不是 claude_agent 库。
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS activation_code_revocations (
    id            BIGSERIAL    PRIMARY KEY,
    code_id       VARCHAR(64)  NOT NULL,          -- 激活码 code_id（来自 payload）
    email         VARCHAR(255) NOT NULL,          -- 被操作的 key 归属邮箱
    mode          VARCHAR(16)  NOT NULL,          -- reset=清零全部 | refund=只退该码面额
    code_quota    BIGINT       NOT NULL DEFAULT 0,-- 激活码面额（quota）
    before_remain BIGINT       NOT NULL,          -- 操作前 remain_quota
    after_remain  BIGINT       NOT NULL,          -- 操作后 remain_quota
    deducted      BIGINT       NOT NULL DEFAULT 0,-- 实际扣减额度（不足额时小于 code_quota）
    used_quota    BIGINT,                         -- 操作时该 key 的已消耗额度（只读留痕）
    token_id      BIGINT,                         -- B 端 tokens.id
    operator      VARCHAR(128),                   -- 操作管理员
    reason        TEXT,                           -- 操作原因
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- 按激活码反查审计记录（幂等检查 / 溯源）
CREATE INDEX IF NOT EXISTS idx_acr_code_id ON activation_code_revocations (code_id);
-- 按邮箱反查该用户被扣过的额度
CREATE INDEX IF NOT EXISTS idx_acr_email   ON activation_code_revocations (email);
-- 幂等硬约束：同一激活码只允许一条 refund 记录（reset 可多次，天然幂等）
CREATE UNIQUE INDEX IF NOT EXISTS uq_acr_refund_code
    ON activation_code_revocations (code_id) WHERE mode = 'refund';

-- 自查：确认表与索引已建好
-- SELECT column_name, data_type FROM information_schema.columns
--  WHERE table_name = 'activation_code_revocations' ORDER BY ordinal_position;
-- SELECT indexname FROM pg_indexes WHERE tablename = 'activation_code_revocations';


-- =============================================================================
-- 9) 【2026-12-13 · D-111】激活码 / 门户用户表迁出 oneapi，独立 `lobeai` 库
-- =============================================================================
-- 背景：`activation_codes` / `activation_code_revocations` / `users_center` 是
-- lobeai 自建表（营收凭证 + 门户账号主数据），落在 new-api 的 oneapi 库会和
-- new-api 的库级备份/重建/版本升级绑在一起。本次迁到独立库，代码侧改由
-- `tools/DbScript.py:ActivationDatabaseManager` 连接（库名读
-- config.yaml 的 `activation_db.db_name`，缺省 "lobeai"）。
--
-- 全部为**人工执行**（lobeai 不会自动建库/建表/搬迁）。执行顺序不可颠倒。
-- -----------------------------------------------------------------------------

-- ---- 9.1 建库（在 postgres 容器内，超级用户执行）----
-- CREATE DATABASE lobeai;
-- 注意：同实例（postgres:2543），不需要动 DB_HOST / DB_PORT / DB_USERNAME。

-- ---- 9.2 建表：**优先用 pg_dump 复制结构**，不要手抄 ----
-- 理由（2026-12-13 实操结论）：
--   1) 手抄 DDL 有写错类型/nullable/默认值的风险，dump 出来的结构与 oneapi 100% 一致；
--   2) 2026-12-13 线上就是这么建的，逐列比对（information_schema.columns）完全一致。
--
--   docker exec postgres sh -c "pg_dump -U postgres -d oneapi -s --no-owner --no-privileges \
--     -t activation_codes -t activation_code_revocations -t users_center \
--     | psql -U postgres -d lobeai -q"
--
--   # users_center 瘦身（D-111）：删掉五个套餐制死列
--   docker exec postgres psql -U postgres -d lobeai -c \
--     "ALTER TABLE users_center DROP COLUMN plan_level, DROP COLUMN plan_price, DROP COLUMN days_left, DROP COLUMN quota_left, DROP COLUMN recharge;"
--
-- ⚠️ psql 交互坑（2026-12-13 踩过）：`docker exec -i postgres psql ...` **不带 -t 时没有 TTY**，
--    psql 进入非交互批处理模式：不打印提示符、不回显输入、语句必须见到 `;` 才执行。
--    屏幕上什么都没出现并不等于卡死。要交互就加 `-t`：`docker exec -it postgres psql ...`；
--    要批量执行就用 heredoc：`docker exec -i postgres psql -U postgres -d lobeai <<'SQL' ... SQL`。
--
-- 下面这段手写 DDL 仅作「空环境从零建表」的参考（等价于上面 dump 的结果），线上迁移不用它：
/*
CREATE TABLE IF NOT EXISTS activation_codes (
    id             SERIAL       NOT NULL,
    encrypted_code VARCHAR(512) NOT NULL,
    plan_level     VARCHAR(20)  NOT NULL,
    days           INTEGER      NOT NULL,
    code_id        VARCHAR(64)  NOT NULL,
    created_at     TIMESTAMP    DEFAULT NOW(),
    used_at        TIMESTAMP,
    used_by        VARCHAR(200),
    quota          INTEGER      DEFAULT 0,
    is_gift        BOOLEAN      NOT NULL DEFAULT false,  -- 赠送码（D-112，见第 10 节）
    CONSTRAINT activation_codes_pkey PRIMARY KEY (id),
    CONSTRAINT activation_codes_code_id_key UNIQUE (code_id),
    CONSTRAINT activation_codes_encrypted_code_key UNIQUE (encrypted_code)
);

CREATE TABLE IF NOT EXISTS activation_code_revocations (
    id            BIGSERIAL    PRIMARY KEY,
    code_id       VARCHAR(64)  NOT NULL,
    email         VARCHAR(255) NOT NULL,
    mode          VARCHAR(16)  NOT NULL,
    code_quota    BIGINT       NOT NULL DEFAULT 0,
    before_remain BIGINT       NOT NULL,
    after_remain  BIGINT       NOT NULL,
    deducted      BIGINT       NOT NULL DEFAULT 0,
    used_quota    BIGINT,
    token_id      BIGINT,
    operator      VARCHAR(128),
    reason        TEXT,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_acr_code_id ON activation_code_revocations (code_id);
CREATE INDEX IF NOT EXISTS idx_acr_email   ON activation_code_revocations (email);
CREATE UNIQUE INDEX IF NOT EXISTS uq_acr_refund_code
    ON activation_code_revocations (code_id) WHERE mode = 'refund';

CREATE SEQUENCE IF NOT EXISTS users_center_id_seq AS integer START WITH 1 INCREMENT BY 1;
CREATE TABLE IF NOT EXISTS users_center (
    id    INTEGER      NOT NULL DEFAULT nextval('users_center_id_seq'::regclass),
    name  VARCHAR(100) NOT NULL,
    email VARCHAR(255) NOT NULL,
    token VARCHAR(512),
    CONSTRAINT users_center_pkey      PRIMARY KEY (id),
    CONSTRAINT users_center_email_key UNIQUE (email),
    -- token 必须允许 NULL 且唯一：注册时写 NULL（空串会撞已有空串行）
    CONSTRAINT users_center_token_key UNIQUE (token)
);
ALTER SEQUENCE users_center_id_seq OWNED BY users_center.id;
*/

-- ---- 9.3 迁移数据（秒级；**不要在服务器上做备份**）----
-- 【备份规则】AGENTS.md 第 11 条：备份一律落**本地**仓库根 backup/（backup/* 已 gitignore），
--   禁止在线上目录留备份文件。而且本步骤**不需要备份**——oneapi 旧表在 9.6 DROP 之前
--   一直完好，本身就是最完整的备份。唯一不可逆点（DROP）之前由代码服务器执行：
--     cd /root/projects/claude-web
--     ssh -p 2222 root@<A> "docker exec postgres pg_dump -U postgres -d oneapi -Fc \
--       -t activation_codes -t activation_code_revocations -t users_center" \
--       > backup/oneapi.d111-users.$(date +%Y%m%d%H%M%S).bak
--
-- 9.3.1 两张激活码表（pg_dump -a 自带 setval，序列会自动对齐）
--   docker exec postgres sh -c "pg_dump -U postgres -d oneapi -a \
--     -t activation_codes -t activation_code_revocations \
--     | psql -U postgres -d lobeai -q"
--
-- 9.3.2 users_center：只搬四列（\copy 不落文件，psql 管道直传）
--   docker exec postgres psql -U postgres -d oneapi -c "\copy (SELECT id, name, email, token FROM users_center ORDER BY id) TO STDOUT CSV HEADER" \
--   | docker exec -i postgres psql -U postgres -d lobeai -c "\copy users_center (id, name, email, token) FROM STDIN CSV HEADER"
--
-- 9.3.3 ⚠️ users_center 序列必须手工 setval（\copy 不推进序列，否则下个注册用户撞主键）
--   docker exec postgres psql -U postgres -d lobeai -c "SELECT setval('users_center_id_seq', (SELECT MAX(id) FROM users_center));"
--   验证：BEGIN; SELECT nextval('users_center_id_seq'); ROLLBACK;  → 应等于 max(id)+1

-- ---- 9.4 校验（三项必须全部相等，否则不要起服、直接回滚）----
-- SELECT count(*), count(used_at), COALESCE(SUM(quota),0) FROM activation_codes;      -- lobeai
-- SELECT count(*), count(used_at), COALESCE(SUM(quota),0) FROM activation_codes;      -- oneapi（对比）
-- SELECT count(*) FROM activation_code_revocations;                                    -- 两边对比（2026-12-13: 1）
-- SELECT count(*) FROM users_center;                                                   -- 两边对比（2026-12-13: 978）

-- ---- 9.5 切配置 + 起服 ----
-- lobeai/config/config.yaml 增加：
--   activation_db:
--     db_name: "lobeai"
-- systemctl start lobeai
-- 验收：后台「激活码统计」页与历史数字一致；生成/兑换/lookup/revoke 各跑一次。

-- ---- 9.6 全功能验收通过后 DROP 旧表（D-111 第 7 条）----
-- ⚠️ 只在确认新库读写正常后执行；执行前确认 9.3 的备份已落到 /root/backup/
-- DROP TABLE IF EXISTS activation_codes;
-- DROP TABLE IF EXISTS activation_code_revocations;
-- DROP TABLE IF EXISTS users_center;
-- （在 oneapi 库执行，不是 lobeai 库）

-- ---- 9.7 回滚 ----
-- 删掉 config.yaml 的 activation_db 段 → systemctl restart lobeai（oneapi 旧表未 DROP 时
-- 立即生效）。若 9.6 已删表：先从 9.3 的 /root/backup/ dump 恢复 oneapi，再删配置段。
-- 注意切换后写入 lobeai 的新激活码不会自动回灌 oneapi，需按 code_id 手工补。

-- ============================================================================
-- 10. 赠送码标记（D-112，2026-12-13）
-- ============================================================================
-- 背景：后台无法区分「赠送」与「购买」；赠送码虽然照常发额度，但不算营收。
--
-- ---- 10.1 加列（线上 lobeai 库已执行）----
-- ALTER TABLE activation_codes
--   ADD COLUMN is_gift BOOLEAN NOT NULL DEFAULT false;
-- COMMENT ON COLUMN activation_codes.is_gift IS 'true=赠送码，不计入营收统计（D-112）';
--
-- 不建索引：全表 2.5k 行，统计本来就全表扫。
-- 不进签名 payload：is_gift 只是统计标记，兑换流程本来就按 code_id 查库，
--   加进 payload 会让存量码段数校验多一条分支，收益为零。
--
-- ---- 10.2 存量回填（可选，先确认判据再执行）----
-- 默认全部 false。要把历史某批标为赠送时，先用 SELECT 确认命中行数，再 UPDATE：
--   SELECT count(*), COALESCE(SUM(quota),0) FROM activation_codes
--    WHERE <判据>;                                  -- 先看数量与面额
--   UPDATE activation_codes SET is_gift = true
--    WHERE <判据>;                                  -- 再改
-- ⚠️ 回填会直接改变后台历史营收数字，执行前先落一份本地备份（见 AGENTS 第 11 条：
--    备份一律放代码服务器仓库根 backup/，不要在服务器上留 dump）。
--
-- ---- 10.3 统计口径（D-112）----
-- /api/admin/usage-summary：
--   summary.total_recharged = tokens 口径合计 − 赠送额（赠送不算营收）
--   by_plan = api（激活码核销口径） / claude code（激活码核销口径） /
--             赠送总额（不计营收） / 其他来源
--   分桶 by_week/by_month 的 recharged 只含售卖码，不含赠送
-- /api/admin/activation-codes/stats：
--   分组键加 is_gift（售卖/赠送分行），summary 加 gift_total / gift_used /
--   gift_available / gift_used_rmb
-- 复查：test/gift-codes-d112/verify.py（25 项断言，含口径自洽与分桶排除）

-- -----------------------------------------------------------------------------
-- 13) 【D-125】图片工作站任务表 api_image_tasks（lobeai 库，2026-12-14）
--     库：activation_db.db_name（线上 `lobeai`）—— 与 activation_codes 同库，
--         因为这是我们的业务数据，不属于 new-api。
--
--     一行 = 一次「点生成」的行为（一次请求可能回多张图，所以结果是数组）。
--     **不存** base64 / 参考图 / 明文 key / 上游响应体；图片本体在 R2
--     （`playground-images/<日期>/<uuid>.<ext>`，生命周期 1 天，D-119）。
--
--     状态机：pending → running → succeeded | failed
--     清理：lobeai 启动时 ① 把残留 pending/running 标 failed/interrupted
--          ② DELETE created_at < now() - 7 days（keep_days 可配）
--     读取方：api-console `/studio`（GET /api/v2/studio/tasks，只返回自己的行）
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS api_image_tasks (
    id            uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text        NOT NULL,
    key_id        bigint      NOT NULL,
    model         text        NOT NULL,
    prompt        text        NOT NULL,
    ratio         text        NOT NULL DEFAULT '1:1',
    size          text        NOT NULL DEFAULT '1K',
    mode          text        NOT NULL DEFAULT 'generate',   -- generate | edit
    status        text        NOT NULL DEFAULT 'pending',    -- pending | running | succeeded | failed
    image_urls    jsonb       NOT NULL DEFAULT '[]'::jsonb,  -- R2 公开 URL（1 天后 404）
    object_keys   jsonb       NOT NULL DEFAULT '[]'::jsonb,  -- R2 对象 key（清理/换域名重签用）
    error_code    text,
    error_message text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    started_at    timestamptz,
    finished_at   timestamptz,
    CONSTRAINT api_image_tasks_status_chk
        CHECK (status IN ('pending', 'running', 'succeeded', 'failed'))
);

CREATE INDEX IF NOT EXISTS idx_api_image_tasks_email_created
    ON api_image_tasks (email, created_at DESC);

COMMENT ON TABLE api_image_tasks IS '图片工作站任务（D-125）；图在 R2 保留 1 天，行保留 7 天';
