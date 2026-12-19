import { NextRequest, NextResponse } from "next/server";
import { AUTH_COOKIE, ensureAuthTables, getChessUser } from "@/lib/auth";
import { neon } from "@neondatabase/serverless";

export const runtime = "nodejs";
async function ensureSelectionStatus(sql: any) {
  const constraints = await sql`SELECT pg_get_constraintdef(oid) AS definition
    FROM pg_constraint
    WHERE conrelid = 'chess_highlights.jobs'::regclass
      AND conname = 'jobs_status_check'`;
  if (!String(constraints[0]?.definition || "").includes("awaiting_selection")) {
    await sql`ALTER TABLE chess_highlights.jobs DROP CONSTRAINT IF EXISTS jobs_status_check`;
    await sql`ALTER TABLE chess_highlights.jobs ADD CONSTRAINT jobs_status_check
      CHECK (status IN ('queued', 'processing', 'awaiting_selection', 'completed', 'failed'))`;
  }
}

export async function PATCH(
  request: NextRequest,
  context: { params: Promise<{ id: string }> }
) {
  try {
    if (!process.env.DATABASE_URL) {
      return NextResponse.json({ error: "Сервер пока не подключён к базе данных." }, { status: 503 });
    }
    const { id } = await context.params;
    const body = await request.json();
    const ply = Number(body?.selectedPly);
    if (!Number.isInteger(ply) || ply < 1) {
      return NextResponse.json({ error: "Выбери корректный ход из списка." }, { status: 400 });
    }

    const sql = neon(process.env.DATABASE_URL);
    await ensureAuthTables(sql);
    await sql`ALTER TABLE chess_highlights.jobs ADD COLUMN IF NOT EXISTS selected_ply integer`;
    await ensureSelectionStatus(sql);
    const user = await getChessUser(sql, request.cookies.get(AUTH_COOKIE)?.value || "");
    if (!user) return NextResponse.json({ error: "Войди через GitHub." }, { status: 401 });

    const candidate = await sql`SELECT h.ply
      FROM chess_highlights.highlights h
      JOIN chess_highlights.jobs j ON j.id = h.job_id
      WHERE h.job_id = ${id}::uuid AND h.ply = ${ply} AND h.label LIKE 'Блестящий%' AND j.user_id = ${user.id}::uuid
      LIMIT 1`;
    if (!candidate.length) {
      return NextResponse.json({ error: "Этот ход не найден среди проанализированных лучших ходов." }, { status: 404 });
    }

    const updated = await sql`UPDATE chess_highlights.jobs
      SET selected_ply = ${ply}, status = 'queued', progress = 0,
          progress_message = 'Выбран главный ход. Готовим видео…',
          error_message = NULL, updated_at = now()
      WHERE id = ${id}::uuid AND user_id = ${user.id}::uuid
        AND status IN ('awaiting_selection', 'failed')
      RETURNING id`;
    if (!updated.length) {
      return NextResponse.json({ error: "Эта партия уже обрабатывается или ход уже выбран." }, { status: 409 });
    }
    return NextResponse.json({ ok: true, id, selectedPly: ply });
  } catch (error) {
    console.error("Select chess highlight move failed:", error);
    return NextResponse.json({ error: "Не удалось выбрать главный ход. Попробуй ещё раз." }, { status: 500 });
  }
}
