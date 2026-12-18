import { NextRequest, NextResponse } from "next/server";
import { AUTH_COOKIE, ensureAuthTables, getChessUser } from "@/lib/auth";
import { neon } from "@neondatabase/serverless";
export const runtime = "nodejs";
export async function POST(request: NextRequest) {
 try {
  const body = await request.json();
  if (!process.env.DATABASE_URL) return NextResponse.json({error:"Сервер пока не подключён к базе данных."},{status:503});
  const sql = neon(process.env.DATABASE_URL);
  await ensureAuthTables(sql);
  const user = await getChessUser(sql, request.cookies.get(AUTH_COOKIE)?.value || "");
  if (!user) return NextResponse.json({error:"Войди через GitHub, чтобы создавать и сохранять проекты."},{status:401});
  if (body?.sourceType === "chesscom") {
   const sourceUrl = String(body?.sourceUrl || "").trim();
   let parsed: URL; try { parsed = new URL(sourceUrl); } catch { return NextResponse.json({error:"Укажи корректную ссылку Chess.com."},{status:400}); }
   if (!["https:","http:"].includes(parsed.protocol) || !["chess.com","www.chess.com"].includes(parsed.hostname) || !/^\/(live\/game|game|analysis)\//.test(parsed.pathname)) return NextResponse.json({error:"Поддерживаются ссылки на игры Chess.com."},{status:400});
   const rows = await sql`INSERT INTO chess_highlights.jobs (source_type,source_url,user_id) VALUES ('chesscom',${sourceUrl},${user.id}::uuid) RETURNING id`;
   return NextResponse.json({id:rows[0].id},{status:201});
  }
  if (body?.sourceType === "pgn") {
   const pgnText = String(body?.pgnText || "").trim();
   if (pgnText.length < 40 || pgnText.length > 2000000 || !/\b1\./.test(pgnText)) return NextResponse.json({error:"Не удалось распознать PGN. Проверь текст партии."},{status:400});
   const rows = await sql`INSERT INTO chess_highlights.jobs (source_type,pgn_text,user_id) VALUES ('pgn',${pgnText},${user.id}::uuid) RETURNING id`;
   return NextResponse.json({id:rows[0].id},{status:201});
  }
  return NextResponse.json({error:"Неизвестный тип источника."},{status:400});
 } catch (error) { console.error("Create chess highlight job failed",error); return NextResponse.json({error:"Не удалось создать задачу. Попробуй ещё раз."},{status:500}); }
}