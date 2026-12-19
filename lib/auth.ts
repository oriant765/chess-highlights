import { createHash } from "node:crypto";

export const AUTH_COOKIE = "chess_oriant_session";

export function hashSession(value: string) {
  return createHash("sha256").update(value).digest("hex");
}

export async function ensureAuthTables(sql: any) {
  await sql`CREATE TABLE IF NOT EXISTS chess_highlights.auth_sessions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL,
    github_login text NOT NULL,
    display_name text,
    email text,
    avatar_url text,
    token_hash text NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now()
  )`;
  await sql`CREATE INDEX IF NOT EXISTS chess_auth_sessions_user_id_idx ON chess_highlights.auth_sessions(user_id)`;
  await sql`CREATE INDEX IF NOT EXISTS chess_auth_sessions_expires_idx ON chess_highlights.auth_sessions(expires_at)`;
  await sql`ALTER TABLE chess_highlights.jobs ADD COLUMN IF NOT EXISTS user_id uuid`;
  await sql`ALTER TABLE chess_highlights.jobs ADD COLUMN IF NOT EXISTS music_base64 text`;
  await sql`ALTER TABLE chess_highlights.jobs ADD COLUMN IF NOT EXISTS music_url text`;
}

export async function getChessUser(sql: any, token: string) {
  if (!token) return null;
  await ensureAuthTables(sql);
  const rows = await sql`SELECT user_id, github_login, display_name, email, avatar_url
    FROM chess_highlights.auth_sessions
    WHERE token_hash = ${hashSession(token)} AND expires_at > now()
    LIMIT 1`;
  if (!rows.length) return null;
  await sql`UPDATE chess_highlights.auth_sessions SET last_seen_at = now()
    WHERE token_hash = ${hashSession(token)}`;
  const row = rows[0];
  return { id: String(row.user_id), github_login: row.github_login, name: row.display_name, email: row.email, avatar_url: row.avatar_url };
}
