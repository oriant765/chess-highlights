import { NextRequest, NextResponse } from "next/server";
import { neon } from "@neondatabase/serverless";
import { AUTH_COOKIE, hashSession } from "@/lib/auth";
export const runtime = "nodejs";
export async function POST(request: NextRequest) {
  const token = request.cookies.get(AUTH_COOKIE)?.value || "";
  if (token && process.env.DATABASE_URL) {
    try {
      const sql = neon(process.env.DATABASE_URL);
      await sql`DELETE FROM chess_highlights.auth_sessions WHERE token_hash = ${hashSession(token)}`;
    } catch (error) {
      console.error("Chess logout failed:", error);
    }
  }
  const response = NextResponse.json({ ok: true });
  response.cookies.set(AUTH_COOKIE, "", { httpOnly: true, secure: true, sameSite: "lax", path: "/", maxAge: 0 });
  return response;
}
