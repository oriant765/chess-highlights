import { NextResponse } from "next/server";
export const runtime = "nodejs";
export async function GET() {
  const returnTo = "https://chess-highlights-brown.vercel.app/api/auth/callback";
  const url = new URL("https://twitch-highlights.vercel.app/api/auth/github/start?sso=1");
  url.searchParams.set("return_to", returnTo);
  return NextResponse.redirect(url);
}
