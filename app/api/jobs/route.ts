import { NextRequest, NextResponse } from "next/server";
import { AUTH_COOKIE, ensureAuthTables, getChessUser } from "@/lib/auth";
import { neon } from "@neondatabase/serverless";
export const runtime = "nodejs";
export async function GET(request: NextRequest) {
  try {
    if (!process.env.DATABASE_URL) return NextResponse.json({ error: "Сервер пока не подключён к базе данных." }, { status: 503 });
    const sql = neon(process.env.DATABASE_URL);
    await ensureAuthTables(sql);
  await sql`ALTER TABLE chess_highlights.jobs ADD COLUMN IF NOT EXISTS music_base64 text`;
    const user = await getChessUser(sql, request.cookies.get(AUTH_COOKIE)?.value || "");
    if (!user) return NextResponse.json({ error: "Войди через GitHub." }, { status: 401 });
    const jobs = await sql`SELECT id, source_type, source_url, status, progress, progress_message, error_message, result_url, created_at, started_at, completed_at
      FROM chess_highlights.jobs WHERE user_id = ${user.id}::uuid
      ORDER BY created_at DESC LIMIT 50`;
    return NextResponse.json({ jobs });
  } catch (error) {
    console.error("List chess highlight jobs failed:", error);
    return NextResponse.json({ error: "Не удалось загрузить проекты." }, { status: 500 });
  }
}

export async function POST(request: NextRequest) {
 try {
  const contentType = request.headers.get("content-type") || "";
  let body: any;
  let musicBase64: string | null = null;
  if (contentType.includes("multipart/form-data")) {
   const form = await request.formData();
   body = { sourceType: form.get("sourceType"), sourceUrl: form.get("sourceUrl"), pgnText: form.get("pgnText") };
   const music = form.get("music");
   if (music instanceof File && music.size > 0) {
    if (music.size > 20 * 1024 * 1024) return NextResponse.json({error:"Музыкальный файл слишком большой. Максимум — 20 МБ."},{status:413});
    const ext = music.name.toLowerCase().split(".").pop();
    if (!["mp3","wav","m4a","aac"].includes(ext || "")) return NextResponse.json({error:"Поддерживаются MP3, WAV, M4A и AAC."},{status:400});
    musicBase64 = Buffer.from(await music.arrayBuffer()).toString("base64");
   }
  } else { body = await request.json(); }
  if (!process.env.DATABASE_URL) return NextResponse.json({error:"Сервер пока не подключён к базе данных."},{status:503});
  const sql = neon(process.env.DATABASE_URL);
  await ensureAuthTables(sql);
  const user = await getChessUser(sql, request.cookies.get(AUTH_COOKIE)?.value || "");
  if (!user) return NextResponse.json({error:"Войди через GitHub, чтобы создавать и сохранять проекты."},{status:401});
  if (body?.sourceType === "chesscom") {
   const sourceUrl = String(body?.sourceUrl || "").trim();
   let parsed: URL; try { parsed = new URL(sourceUrl); } catch { return NextResponse.json({error:"Укажи корректную ссылку Chess.com."},{status:400}); }
   if (!["https:","http:"].includes(parsed.protocol) || !["chess.com","www.chess.com"].includes(parsed.hostname) || !/^\/(live\/game|game|analysis)\//.test(parsed.pathname)) return NextResponse.json({error:"Поддерживаются ссылки на игры Chess.com."},{status:400});
   const rows = await sql`INSERT INTO chess_highlights.jobs (source_type,source_url,user_id,music_base64) VALUES ('chesscom',${sourceUrl},${user.id}::uuid,${musicBase64}) RETURNING id`;
   return NextResponse.json({id:rows[0].id},{status:201});
  }
  if (body?.sourceType === "pgn") {
   const pgnText = String(body?.pgnText || "").trim();
   if (pgnText.length < 40 || pgnText.length > 2000000 || !/\b1\./.test(pgnText)) return NextResponse.json({error:"Не удалось распознать PGN. Проверь текст партии."},{status:400});
   const rows = await sql`INSERT INTO chess_highlights.jobs (source_type,pgn_text,user_id,music_base64) VALUES ('pgn',${pgnText},${user.id}::uuid,${musicBase64}) RETURNING id`;
   return NextResponse.json({id:rows[0].id},{status:201});
  }
  return NextResponse.json({error:"Неизвестный тип источника."},{status:400});
 } catch (error) { console.error("Create chess highlight job failed",error); return NextResponse.json({error:"Не удалось создать задачу. Попробуй ещё раз."},{status:500}); }
}