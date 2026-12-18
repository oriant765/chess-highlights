import io, os, time, uuid, tempfile, subprocess, logging, requests, chess, chess.pgn, chess.engine, chess.svg, boto3
from PIL import Image, ImageDraw, ImageFont
from botocore.config import Config
import cairosvg, psycopg
from psycopg.rows import dict_row

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log=logging.getLogger("chess-worker")
DATABASE_URL=os.environ["DATABASE_URL"]
ENGINE_PATH=os.getenv("STOCKFISH_PATH","/usr/games/stockfish")

def db(): return psycopg.connect(DATABASE_URL, row_factory=dict_row)

def update_job(job_id, **fields):
    if not fields: return
    cols=list(fields); values=[fields[k] for k in cols]
    set_sql=", ".join(f"{k}=%s" for k in cols)
    with db() as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE chess_highlights.jobs SET {set_sql}, updated_at=now() WHERE id=%s", values+[job_id])

def decode_chesscom_tcn(move_list):
    """Decode Chess.com's two-character TCN moves into python-chess UCI moves."""
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!?{~}(^)[_]@#$,./&-*++="
    promotion_codes = {0: "q", 1: "n", 2: "r", 3: "b"}
    if not move_list or len(move_list) % 2:
        raise ValueError("Chess.com вернул неполный список ходов.")
    moves = []
    for offset in range(0, len(move_list), 2):
        first, second = move_list[offset], move_list[offset + 1]
        b, a = alphabet.find(first), alphabet.find(second)
        if b < 0 or a < 0:
            raise ValueError("Chess.com вернул неизвестный формат ходов (TCN).")
        if b > 75:
            raise ValueError("Эта партия использует нестандартные шахматные фигуры, пока они не поддерживаются.")
        promotion = ""
        if a > 63:
            code = (a - 64) // 3
            if code not in promotion_codes:
                raise ValueError("Не удалось распознать превращение пешки в партии.")
            promotion = promotion_codes[code]
            a = b + (-8 if b < 16 else 8) + ((a - 1) % 3) - 1
        from_square = chess.square(b % 8, b // 8)
        to_square = chess.square(a % 8, a // 8)
        moves.append(chess.Move(from_square, to_square, promotion=chess.Piece.from_symbol(promotion).piece_type if promotion else None))
    return moves

def callback_game_to_pgn(payload):
    game_data = payload.get("game") or {}
    move_list = game_data.get("moveList") or ""
    if not move_list:
        raise ValueError("Chess.com пока не предоставил ходы. Возможно, партия ещё идёт или недоступна.")
    headers = game_data.get("pgnHeaders") or {}
    initial_fen = (game_data.get("initialSetup") or "").strip()
    board = chess.Board(initial_fen) if initial_fen else chess.Board()
    game = chess.pgn.Game()
    if initial_fen:
        game.setup(board)
    for key, value in headers.items():
        if value is not None:
            game.headers[str(key)] = str(value)
    node = game
    for move in decode_chesscom_tcn(move_list):
        if move not in board.legal_moves:
            raise ValueError("Список ходов Chess.com содержит ход, невозможный в текущей позиции.")
        san = board.san(move)
        board.push(move)
        node = node.add_variation(move)
    exporter = chess.pgn.StringExporter(headers=True, variations=False, comments=False)
    return game.accept(exporter)

def fetch_chesscom(url):
    import re, html as htmlmod, json
    match = re.search(r"/(?:live/)?game/(\d+)", url, re.I)
    if match:
        game_id = match.group(1)
        callback_url = f"https://www.chess.com/callback/live/game/{game_id}"
        try:
            response = requests.get(callback_url, headers={
                "User-Agent": "Mozilla/5.0 (compatible; ChessHighlights/1.0; +https://chess-highlights-oriant765.vercel.app)",
                "Accept": "application/json, text/plain, */*",
                "Referer": url,
            }, timeout=30)
            response.raise_for_status()
            payload = response.json()
            if payload.get("game"):
                return callback_game_to_pgn(payload)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                raise ValueError(f"Chess.com вернул 404 для игры {game_id}: проверь, что ссылка ведёт на существующую публичную партию.")
            log.warning("Chess.com callback/TCN retrieval failed for %s: %s", game_id, exc)
        except Exception as exc:
            log.warning("Chess.com callback/TCN retrieval failed for %s: %s", game_id, exc)
    response=requests.get(url, headers={"User-Agent":"Mozilla/5.0 (compatible; ChessHighlights/1.0)"}, timeout=30)
    response.raise_for_status()
    html=response.text
    candidates=re.findall(r'"pgn"\s*:\s*"((?:\\.|[^"\\])*)"', html)
    for raw in candidates:
        try:
            decoded=json.loads('"' + raw + '" ')
            if decoded and "1." in decoded: return decoded
        except Exception: pass
    candidates=re.findall(r"""data-pgn=["']([^"']+)["']""",html)
    for raw in candidates:
        decoded=htmlmod.unescape(raw)
        if "1." in decoded: return decoded
    raise ValueError("Не удалось получить PGN с Chess.com. Проверь, что партия публичная и завершённая.")

def read_game(job):
    if job["source_type"]=="pgn": pgn=job["pgn_text"]
    else: pgn=fetch_chesscom(job["source_url"])
    game=chess.pgn.read_game(io.StringIO(pgn))
    if game is None: raise ValueError("Файл не содержит корректную PGN-партию.")
    if game.errors: raise ValueError("В PGN обнаружены ошибки: "+str(game.errors[0]))
    return game

def eval_cp(engine, board):
    info=engine.analyse(board, chess.engine.Limit(time=0.12))
    score=info["score"].white()
    return max(-1000,min(1000,score.score(mate_score=1000)))/100.0

def classify_move(ply, before, after, best_eval, move, best_move, board_before, board_after):
    """Classify a move by centipawn loss against Stockfish's best continuation."""
    mover_is_white = board_before.turn == chess.WHITE
    improvement = (after - before) if mover_is_white else (before - after)
    loss = max(0.0, (best_eval - after) if mover_is_white else (after - best_eval))
    tactical = board_after.is_check() or board_before.is_capture(move) or move.promotion is not None

    if tactical and loss <= 0.08 and improvement >= 0.7:
        return "Блестящий", "◆", "brilliant", improvement, loss
    # Opening theory is an engine-based approximation, not a named opening-book lookup.
    if ply <= 16 and loss <= 0.10:
        return "Теория", "T", "theory", improvement, loss
    if loss <= 0.10:
        return "Отличный", "★", "excellent", improvement, loss
    if loss <= 0.25:
        return "Хороший", "✓", "good", improvement, loss
    if loss <= 0.50:
        return "Неточность", "?!", "inaccuracy", improvement, loss
    if loss <= 1.00:
        return "Ошибка", "?", "mistake", improvement, loss
    return "Грубая ошибка", "??", "blunder", improvement, loss


def choose_moments(game, engine):
    board = game.board()
    info = engine.analyse(board, chess.engine.Limit(time=0.12))
    before = max(-1000, min(1000, info["score"].white().score(mate_score=1000))) / 100.0
    records = []
    for ply, move in enumerate(game.mainline_moves(), start=1):
        board_before = board.copy()
        san = board.san(move)
        best_move = info["pv"][0] if info.get("pv") else None
        best_eval = before
        board.push(move)
        info = engine.analyse(board, chess.engine.Limit(time=0.12))
        after = max(-1000, min(1000, info["score"].white().score(mate_score=1000))) / 100.0
        label, symbol, quality, improvement, loss = classify_move(
            ply, before, after, best_eval, move, best_move, board_before, board
        )
        records.append({
            "ply": ply, "san": san, "before": before, "after": after,
            "swing": abs(after - before), "improvement": improvement,
            "loss": loss, "classification": label, "symbol": symbol,
            "quality": quality, "fen": board.fen(), "move": move.uci(),
            "is_check": board.is_check(),
            "is_capture": board_before.is_capture(move),
        })
        before = after

    # Keep every brilliant move. If there are none, choose the strongest
    # positive turning points rather than simply the largest blunders.
    brilliant = [r for r in records if r["quality"] == "brilliant"]
    if brilliant:
        candidates = sorted(brilliant, key=lambda r: r["improvement"], reverse=True)[:5]
    else:
        tactical = [
            r for r in records
            if r["improvement"] >= 0.45 and r["quality"] in ("excellent", "good")
            and (r["is_check"] or r["is_capture"] or r["improvement"] >= 0.9)
        ]
        candidates = sorted(tactical, key=lambda r: r["improvement"], reverse=True)[:3]
        if not candidates and records:
            candidates = sorted(records, key=lambda r: r["improvement"], reverse=True)[:1]

    selected = []
    for item in sorted(candidates, key=lambda r: r["improvement"], reverse=True):
        if all(abs(item["ply"] - other["ply"]) > 5 for other in selected):
            selected.append(item)
    return sorted(selected, key=lambda r: r["ply"]), records


def font(size, bold=False):
    path="/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    return ImageFont.truetype(path,size)

QUALITY_STYLES = {
    "brilliant": ("#b8f4ff", "#123a4a", "◆"),
    "theory": ("#c8b7ff", "#302653", "▤"),
    "excellent": ("#a7f36b", "#263d1d", "★"),
    "good": ("#8bd5ff", "#19384b", "✓"),
    "inaccuracy": ("#ffd36e", "#4b3717", "?!"),
    "mistake": ("#ffad72", "#4b281b", "?"),
    "blunder": ("#ff7b83", "#4b1f28", "‼"),
}


def title_frame(title, subtitle, number):
    canvas = Image.new("RGB", (720, 1280), "#0b1018")
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((36, 44, 684, 1236), radius=34, fill="#111a26", outline="#293748", width=2)
    draw.text((68, 105), "CHESS HIGHLIGHTS", font=font(23, True), fill="#a7f36b")
    draw.rounded_rectangle((68, 250, 652, 310), radius=18, fill="#1d2b3a")
    draw.text((92, 267), f"КЛЮЧЕВОЙ МОМЕНТ  {number}", font=font(20, True), fill="#c6d5e5")
    draw.multiline_text((68, 405), title, font=font(46, True), fill="#f5f7fb", spacing=14)
    draw.multiline_text((68, 590), subtitle, font=font(25), fill="#aebdce", spacing=12)
    draw.line((68, 1000, 652, 1000), fill="#344457", width=2)
    draw.text((68, 1040), "ЛУЧШИЕ ХОДЫ ПАРТИИ", font=font(20, True), fill="#a7f36b")
    return canvas


def board_frame(fen, move_uci, ply, total, san, quality, episode, episode_total, key_move):
    board = chess.Board(fen)
    move = chess.Move.from_uci(move_uci)
    svg = chess.svg.board(
        board, size=660, coordinates=True, lastmove=move,
        colors={"square light": "#e9edf2", "square dark": "#687789",
                "margin": "#111a26", "coord": "#d6dee8"}
    )
    png = cairosvg.svg2png(bytestring=svg.encode(), output_width=660, output_height=660)
    board_img = Image.open(io.BytesIO(png)).convert("RGB")
    canvas = Image.new("RGB", (720, 1280), "#0b1018")
    draw = ImageDraw.Draw(canvas)

    draw.text((38, 42), "CHESS HIGHLIGHTS", font=font(20, True), fill="#a7f36b")
    draw.text((38, 83), f"МОМЕНТ {episode}/{episode_total}", font=font(17, True), fill="#9eacbd")
    draw.rounded_rectangle((36, 128, 684, 220), radius=20, fill="#172230", outline="#2d3c4d", width=2)
    draw.text((60, 146), f"{ply}. {san}", font=font(31, True), fill="#f5f7fb")
    draw.text((60, 188), "КЛЮЧЕВОЙ ХОД" if key_move else "ФРАГМЕНТ ПАРТИИ", font=font(15, True), fill="#a7f36b" if key_move else "#aebdce")

    canvas.paste(board_img, (30, 260))

    label, symbol, quality_name = quality
    fg, bg, icon = QUALITY_STYLES.get(quality_name, ("#dce5ef", "#263342", "•"))
    draw.rounded_rectangle((38, 962, 682, 1045), radius=19, fill=bg, outline=fg, width=2)
    draw.text((62, 981), f"{icon}  {label.upper()}", font=font(25, True), fill=fg)
    draw.text((62, 1075), f"ХОД {ply}  ИЗ {total}", font=font(19, True), fill="#c8d3df")
    draw.text((62, 1120), "Stockfish · оценка качества хода", font=font(16), fill="#8292a5")
    draw.rounded_rectangle((38, 1180, 682, 1190), radius=5, fill="#263342")
    draw.rounded_rectangle((38, 1180, 38 + int(644 * min(1, max(0, ply / max(1, total)))), 1190), radius=5, fill="#a7f36b")
    return canvas


def render_video(game, moments, records, workdir, job_id):
    moves = list(game.mainline_moves())
    board = game.board()
    snapshots = []
    for move in moves:
        san = board.san(move)
        board.push(move)
        snapshots.append((board.copy(), move, san))

    total = len(moves)
    if not moments:
        raise ValueError("Не удалось найти моменты для создания видео.")

    # Five moves before and three after each selected move. Merge overlapping
    # windows so a sequence is never repeated in the final montage.
    intervals = []
    for moment in moments:
        intervals.append([max(1, moment["ply"] - 10), min(total, moment["ply"] + 6), [moment]])
    intervals.sort(key=lambda x: x[0])
    merged = []
    for start, end, moment in intervals:
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
            merged[-1][2].extend(moment)
        else:
            merged.append([start, end, [moment]])

    record_by_ply = {r["ply"]: r for r in records}
    frame_dir = os.path.join(workdir, "frames")
    os.makedirs(frame_dir, exist_ok=True)
    idx = 0
    episode_total = len(merged)

    def save_frame(frame):
        nonlocal idx
        frame.save(os.path.join(frame_dir, f"{idx:05d}.png"))
        idx += 1

    for episode_no, (start, end, episode_moments) in enumerate(merged, start=1):
        key = max(episode_moments, key=lambda r: r["improvement"])
        headline = "БЛЕСТЯЩИЙ ХОД" if key["quality"] == "brilliant" else "ЛУЧШИЙ МОМЕНТ"
        save_frame(title_frame(
            headline,
            f"{key['ply']}. {key['san']}\n\nПять ходов подготовки,\nрешающий момент и продолжение.",
            episode_no
        ))
        for ply in range(start, end + 1):
            board_after, move, san = snapshots[ply - 1]
            record = record_by_ply[ply]
            key_move = any(ply == item["ply"] for item in episode_moments)
            quality = (record["classification"], record["symbol"], record["quality"])
            save_frame(board_frame(
                board_after.fen(), move.uci(), ply, total, san, quality,
                episode_no, episode_total, key_move
            ))

    save_frame(title_frame(
        "ПАРТИЯ РАЗОБРАНА",
        f"Найдено ключевых эпизодов: {len(moments)}\n\nКаждый ход отмечен своей оценкой.",
        episode_total
    ))

    output = os.path.join(workdir, "highlight.mp4")
    subprocess.run([
        "ffmpeg", "-y", "-framerate", "2", "-i", os.path.join(frame_dir, "%05d.png"),
        "-vf", "zoompan=z='min(zoom+0.0012,1.045)':d=15:s=720x1280:fps=30,format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-movflags", "+faststart", output
    ], check=True, capture_output=True)
    return output

def upload_video(path, key):
    required=["HF_S3_ACCESS_KEY","HF_S3_SECRET_KEY"]
    missing=[k for k in required if not os.getenv(k)]
    if missing: raise RuntimeError("Не настроены переменные Hugging Face S3: "+", ".join(missing))
    client=boto3.client("s3",endpoint_url="https://oriant765001.s3.hf.co",aws_access_key_id=os.environ["HF_S3_ACCESS_KEY"],aws_secret_access_key=os.environ["HF_S3_SECRET_KEY"],region_name="us-east-1",config=Config(s3={"addressing_style":"path"}))
    client.upload_file(path,"chess-highlights",key,ExtraArgs={"ContentType":"video/mp4"})
    return client.generate_presigned_url("get_object",Params={"Bucket":"chess-highlights","Key":key},ExpiresIn=604800)

def process(job):
    job_id = str(job["id"])
    update_job(job_id, status="processing", progress=5, progress_message="Загружаем партию")
    game = read_game(job)
    update_job(job_id, progress=15, progress_message="Анализируем каждый ход Stockfish")
    with chess.engine.SimpleEngine.popen_uci(ENGINE_PATH) as engine:
        moments, records = choose_moments(game, engine)
    update_job(job_id, progress=60, progress_message="Монтируем лучшие эпизоды партии")
    with tempfile.TemporaryDirectory() as workdir:
        video = render_video(game, moments, records, workdir, job_id)
        update_job(job_id, progress=80, progress_message="Загружаем готовое видео в хранилище")
        key = f"jobs/{job_id}/highlight.mp4"
        url = upload_video(video, key)
    update_job(job_id, progress=90, progress_message="Сохраняем найденные лучшие моменты")
    with db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM chess_highlights.highlights WHERE job_id=%s", (job_id,))
        for m in moments:
            cur.execute(
                "INSERT INTO chess_highlights.highlights(job_id,ply,san,evaluation_before,evaluation_after,swing,label) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (job_id, m["ply"], m["san"], m["before"], m["after"], m["swing"], m["classification"])
            )
        cur.execute(
            "UPDATE chess_highlights.jobs SET status='completed',progress=100,progress_message='Хайлайт готов',result_bucket_path=%s,result_url=%s,completed_at=now(),updated_at=now() WHERE id=%s",
            (key, url, job_id)
        )

def claim_job():
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM chess_highlights.jobs WHERE status='queued' ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED")
        job=cur.fetchone()
        if not job: return None
        cur.execute("UPDATE chess_highlights.jobs SET status='processing',started_at=now(),updated_at=now() WHERE id=%s",(job["id"],))
        return job

def fail_stale_jobs():
    """Close jobs left in processing after a worker crash or forced redeploy."""
    with db() as conn, conn.cursor() as cur:
        cur.execute("""
            UPDATE chess_highlights.jobs
            SET status='failed',
                error_message='Обработка была прервана: исполнитель перестал обновлять задачу. Попробуйте запустить её ещё раз.',
                progress_message='Обработка прервана',
                updated_at=now()
            WHERE status='processing'
              AND updated_at < now() - interval '10 minutes'
        """)
        count = cur.rowcount
    if count:
        log.warning("Marked %s stale processing job(s) as failed", count)

def main():
    log.info("Chess Highlights worker started")
    last_stale_check = 0
    while True:
        try:
            # Run periodically, including when the queue is empty. This also
            # recovers jobs left behind by a previous worker deployment.
            if time.monotonic() - last_stale_check >= 30:
                fail_stale_jobs()
                last_stale_check = time.monotonic()
            job=claim_job()
            if not job:
                time.sleep(4)
                continue
            try: process(job)
            except Exception as exc:
                log.exception("Job %s failed",job["id"])
                update_job(str(job["id"]),status="failed",error_message=str(exc)[:1000],progress_message="Ошибка обработки")
        except Exception:
            log.exception("Worker loop error")
            time.sleep(5)

if __name__=="__main__": main()