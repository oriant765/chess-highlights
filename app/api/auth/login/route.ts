import { NextResponse } from "next/server";
export const runtime = "nodejs";
export async function GET() {
  const returnTo = "https://chess-highlights-oriant765.vercel.app/api/auth/callback";
  const url = new URL("https://twitch-highlights.vercel.app/api/auth/sso/start");
  url.searchParams.set("return_to", returnTo);
  return NextResponse.redirect(url);
}
