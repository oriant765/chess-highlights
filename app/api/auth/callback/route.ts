import { randomBytes } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";
import { neon } from "@neondatabase/serverless";
import { AUTH_COOKIE, ensureAuthTables, hashSession } from "@/lib/auth";
export const runtime = "nodejs";
export async function GET(request: NextRequest) {
  const code = request.nextUrl.searchParams.get("code") || "";
  if (!code || !process.env.DATABASE_URL) return NextResponse.redirect(new URL("/?auth_error=1", request.url));
  try {
    const upstream = await fetch("https://twitch-highlights.vercel.app/api/auth/sso/redeem", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ code }),
      cache: "no-store"
    });
    const data = await upstream.json();
    if (!upstream.ok || !data?.user?.id || !data?.user?.github_login) throw new Error("SSO code rejected");
    const sql = neon(process.env.DATABASE_URL);
    await ensureAuthTables(sql);
    const token = randomBytes(48).toString("base64url");
    await sql`INSERT INTO chess_highlights.auth_sessions
      (user_id, github_login, display_name, email, avatar_url, token_hash, expires_at)
      VALUES (${data.user.id}::uuid, ${data.user.github_login}, ${data.user.name || data.user.github_login},
        ${data.user.email || null}, ${data.user.avatar_url || null}, ${hashSession(token)}, now() + interval '30 days')`;
    const response = NextResponse.redirect(new URL("/", request.url));
    response.cookies.set(AUTH_COOKIE, token, {
      httpOnly: true, secure: true, sameSite: "lax", path: "/", maxAge: 30 * 24 * 60 * 60
    });
    return response;
  } catch (error) {
    console.error("Chess SSO callback failed:", error);
    return NextResponse.redirect(new URL("/?auth_error=1", request.url));
  }
}
