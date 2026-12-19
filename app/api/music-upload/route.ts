import { NextRequest, NextResponse } from "next/server";
import { handleUpload } from "@vercel/blob/client";
import { neon } from "@neondatabase/serverless";
import { AUTH_COOKIE, ensureAuthTables, getChessUser } from "@/lib/auth";

export const runtime = "nodejs";

export async function POST(request: NextRequest) {
  try {
    const body = await request.json();
    const jsonResponse = await handleUpload({
      body,
      request,
      onBeforeGenerateToken: async () => {
        if (!process.env.DATABASE_URL) throw new Error("Database is not configured");
        const sql = neon(process.env.DATABASE_URL);
        await ensureAuthTables(sql);
        const user = await getChessUser(sql, request.cookies.get(AUTH_COOKIE)?.value || "");
        if (!user) throw new Error("Sign in is required to upload music");
        return {
          allowedContentTypes: ["audio/mpeg", "audio/wav", "audio/x-wav", "audio/mp4", "audio/aac", "audio/x-aac", "application/octet-stream"],
          maximumSizeInBytes: 20 * 1024 * 1024,
          addRandomSuffix: true,
          tokenPayload: JSON.stringify({ userId: user.id }),
        };
      },
      onUploadCompleted: async ({ blob, tokenPayload }) => {
        if (!tokenPayload) throw new Error("Missing upload owner");
        const payload = JSON.parse(tokenPayload);
        if (!payload.userId || !blob.pathname.startsWith("music/")) throw new Error("Invalid upload metadata");
      },
    });
    return NextResponse.json(jsonResponse);
  } catch (error) {
    console.error("Music upload failed:", error);
    return NextResponse.json({ error: "Не удалось загрузить музыку. Проверь вход в аккаунт и попробуй ещё раз." }, { status: 400 });
  }
}
