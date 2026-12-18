import { NextRequest, NextResponse } from "next/server";
import { neon } from "@neondatabase/serverless";
import { AUTH_COOKIE, getChessUser } from "@/lib/auth";
export const runtime = "nodejs";
export async function GET(request: NextRequest) {
  if (!process.env.DATABASE_URL) return NextResponse.json({ user: null }, { status: 503 });
  try {
    const sql = neon(process.env.DATABASE_URL);
    const user = await getChessUser(sql, request.cookies.get(AUTH_COOKIE)?.value || "");
    return NextResponse.json({ user });
  } catch (error) {
    console.error("Chess auth lookup failed:", error);
    return NextResponse.json({ user: null }, { status: 500 });
  }
}
