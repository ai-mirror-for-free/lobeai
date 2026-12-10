-- API 控制台（D-097）用户凭据表
--
-- 库：A 端 oneapi（lobeai 的库；new-api 同库不同表）。执行：由管理员手动执行，不在代码里建表。
--
-- 存的是 new-api scoped personal access token（nap_ 前缀）的密文副本，
-- 用于 api-console 代用户调用 /api/token/*。绝不存用户密码。
--
-- 自检（应返回 9 行）：
--   SELECT column_name, data_type FROM information_schema.columns
--    WHERE table_name = 'user_napi_credentials' ORDER BY ordinal_position;

CREATE TABLE IF NOT EXISTS user_napi_credentials (
    id           SERIAL PRIMARY KEY,
    email        VARCHAR(255) NOT NULL UNIQUE,   -- 用户标识（写入时 lower(email)）
    napi_user_id INTEGER      NOT NULL,          -- new-api users.id
    token_enc    TEXT         NOT NULL,          -- Fernet 密文（ENCRYPTION_KEY）
    scopes       TEXT         NOT NULL,          -- JSON 数组，实际授予的权限
    expires_at   BIGINT       NOT NULL DEFAULT 0,-- 0 = 永久（new-api 语义）
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    last_used_at TIMESTAMPTZ,
    revoked_at   TIMESTAMPTZ                     -- 非空 = 用户在原生后台撤销/我们主动作废
);

CREATE INDEX IF NOT EXISTS idx_user_napi_credentials_uid
    ON user_napi_credentials(napi_user_id) WHERE revoked_at IS NULL;
