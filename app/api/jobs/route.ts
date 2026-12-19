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
    await sql`ALTER TABLE chess_highlights.jobs ADD COLUMN IF NOT EXISTS music_url text`;
    await sql`ALTER TABLE chess_highlights.jobs ADD COLUMN IF NOT EXISTS selected_ply integer`;
  await sql`ALTER TABLE chess_highlights.jobs DROP CONSTRAINT IF EXISTS jobs_status_check`;
  await sql`ALTER TABLE chess_highlights.jobs ADD CONSTRAINT jobs_status_check CHECK (status IN ('queued', 'processing', 'awaiting_selection', 'completed', 'failed'))`;
    await sql`DO $
      BEGIN
        IF NOT EXISTS (
          SELECT 1 FROM pg_constraint
          WHERE conrelid = 'chess_highlights.jobs'::regclass
            AND conname = 'jobs_status_check'
            AND pg_get_constraintdef(oid) LIKE '%awaiting_selection%'
        ) THEN
          ALTER TABLE chess_highlights.jobs DROP CONSTRAINT IF EXISTS jobs_status_check;
          ALTER TABLE chess_highlights.jobs ADD CONSTRAINT jobs_status_check
            CHECK (status IN ('queued', 'processing', 'awaiting_selection', 'completed', 'failed'));
        END IF;
      END $`;
    const user = await getChessUser(sql, request.cookies.get(AUTH_COOKIE)?.value || "");
    if (!user) return NextResponse.json({ error: "Войди через GitHub." }, { status: 401 });
    const jobs = await sql`SELECT id, source_type, source_url, status, progress, progress_message, error_message, result_url, selected_ply, created_at, started_at, completed_at
      FROM chess_highlights.jobs WHERE user_id = ${user.id}::uuid
      ORDER BY created_at DESC LIMIT 50`;
    const highlights = await sql`SELECT h.job_id, h.ply, h.san, h.evaluation_before, h.evaluation_after, h.swing, h.label
      FROM chess_highlights.highlights h
      JOIN chess_highlights.jobs j ON j.id = h.job_id
      WHERE j.user_id = ${user.id}::uuid AND h.label LIKE 'Блестящий%'
      ORDER BY h.job_id, h.ply`;
    const byJob = new Map<string, any[]>();
    for (const item of highlights) {
      const key = String(item.job_id);
      if (!byJob.has(key)) byJob.set(key, []);
      byJob.get(key)!.push(item);
    }
    return NextResponse.json({ jobs: jobs.map(job => ({ ...job, highlights: byJob.get(String(job.id)) || [] })) });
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
  let musicUrl: string | null = null;
  if (contentType.includes("multipart/form-data")) {
   const form = await request.formData();
   body = { sourceType: form.get("sourceType"), sourceUrl: form.get("sourceUrl"), pgnText: form.get("pgnText") };
   if (form.get("music") instanceof File) return NextResponse.json({error:"Обнови страницу: музыка теперь загружается напрямую в хранилище."},{status:400});
  } else { body = await request.json(); }
  if (body?.musicUrl) {
   let parsedMusic: URL;
   try { parsedMusic = new URL(String(body.musicUrl)); } catch { return NextResponse.json({error:"Не удалось проверить загруженный аудиофайл."},{status:400}); }
   if (parsedMusic.protocol !== "https:" || !parsedMusic.hostname.endsWith(".public.blob.vercel-storage.com")) return NextResponse.json({error:"Недопустимый адрес музыкального файла."},{status:400});
   musicUrl = parsedMusic.toString();
  }
  if (!process.env.DATABASE_URL) return NextResponse.json({error:"Сервер пока не подключён к базе данных."},{status:503});
  const sql = neon(process.env.DATABASE_URL);
  await ensureAuthTables(sql);
  await sql`ALTER TABLE chess_highlights.jobs ADD COLUMN IF NOT EXISTS selected_ply integer`;
  const user = await getChessUser(sql, request.cookies.get(AUTH_COOKIE)?.value || "");
  if (!user) return NextResponse.json({error:"Войди через GitHub, чтобы создавать и сохранять проекты."},{status:401});
  if (body?.sourceType === "chesscom") {
   const sourceUrl = String(body?.sourceUrl || "").trim();
   let parsed: URL; try { parsed = new URL(sourceUrl); } catch { return NextResponse.json({error:"Укажи корректную ссылку Chess.com."},{status:400}); }
   if (!["https:","http:"].includes(parsed.protocol) || !["chess.com","www.chess.com"].includes(parsed.hostname) || !/^\/(live\/game|game|analysis)\//.test(parsed.pathname)) return NextResponse.json({error:"Поддерживаются ссылки на игры Chess.com."},{status:400});
   const rows = await sql`INSERT INTO chess_highlights.jobs (source_type,source_url,user_id,music_base64,music_url) VALUES ('chesscom',${sourceUrl},${user.id}::uuid,${musicBase64},${musicUrl}) RETURNING id`;
   return NextResponse.json({id:rows[0].id},{status:201});
  }
  if (body?.sourceType === "pgn") {
   const pgnText = String(body?.pgnText || "").trim();
   if (pgnText.length < 40 || pgnText.length > 2000000 || !/\b1\./.test(pgnText)) return NextResponse.json({error:"Не удалось распознать PGN. Проверь текст партии."},{status:400});
   const rows = await sql`INSERT INTO chess_highlights.jobs (source_type,pgn_text,user_id,music_base64,music_url) VALUES ('pgn',${pgnText},${user.id}::uuid,${musicBase64},${musicUrl}) RETURNING id`;
   return NextResponse.json({id:rows[0].id},{status:201});
  }
  return NextResponse.json({error:"Неизвестный тип источника."},{status:400});
 } catch (error) { console.error("Create chess highlight job failed",error); return NextResponse.json({error:"Не удалось создать задачу. Попробуй ещё раз."},{status:500}); }
}