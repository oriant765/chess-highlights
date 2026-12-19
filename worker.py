import io, os, time, uuid, tempfile, subprocess, logging, requests, json, chess, chess.pgn, chess.engine, chess.svg, boto3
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

def score_for_color(info, color):
    """Return Stockfish's centipawn score from the requested side's perspective."""
    score = info["score"].pov(color).score(mate_score=100000)
    return max(-1000, min(1000, score)) / 100.0


def classify_move(loss, is_brilliant=False):
    """Conservative labels: avoid calling small engine-eval fluctuations mistakes."""
    if is_brilliant:
        return "Блестящий", "!!", "brilliant"
    if loss <= 0.25:
        return "Отличный", "!", "excellent"
    if loss <= 0.80:
        return "Хороший", "★", "good"
    if loss <= 1.50:
        return "Неточность", "?!", "inaccuracy"
    if loss <= 3.00:
        return "Ошибка", "?", "mistake"
    return "Грубая ошибка", "??", "blunder"


def choose_player_color(game, github_login=None):
    names = {chess.WHITE: str(game.headers.get("White", "")).strip().lower(),
             chess.BLACK: str(game.headers.get("Black", "")).strip().lower()}
    login = (github_login or "").strip().lower()
    if login:
        for color, name in names.items():
            if name and (name == login or login in name or name in login):
                return color
    result = game.headers.get("Result", "*")
    return chess.WHITE if result != "0-1" else chess.BLACK


def apimira_select_moments(candidates, max_picks=1):
    """Choose contextual story moments from Stockfish-vetted player moves."""
    api_key = os.getenv("APIMIRA_API_KEY")
    if not api_key or not candidates:
        log.warning("ApiMira selection skipped: missing key or no eligible candidates")
        return None
    model = os.getenv("APIMIRA_MODEL", "openai/gpt-5.4-mini")
    system_prompt = """
Ты — редактор шахматных хайлайтов. Выбери самые интересные моменты для короткого видео,
учитывая контекст партии, а не только минимальную потерю оценки.
- Выбирай ТОЛЬКО переданные integer ID. Не придумывай и не исправляй ходы.
- Stockfish — единственный источник оценок и меток. Не меняй classification, loss или оценки.
- Выбирай только ходы игрока из списка.
- Не выбирай рутинные дебютные ходы только потому, что они точные.
- Учитывай предыдущие и следующие ходы, FEN до/после, угрозы, тактику, взятия,
  шахи, превращения, выигрыш материала, точную защиту под давлением, тихие сильные ходы,
  перелом позиции и комбинации из нескольких ходов.
- Выбери РОВНО ОДИН главный момент всей партии — самый сильный, редкий и зрелищный.
- Сравнивай кандидатов между собой и выбери кульминацию партии, а не набор хайлайтов.
- Предпочитай богатый контекст: перелом оценки, точная защита, комбинация, жертва,
  выигрыш материала, матовая атака или единственный точный ход.
- Не выбирай просто ранний точный ход или рутинное взятие.
- Качество важнее количества. Не выдумывай варианты, которых нет в данных.
- Не пиши объяснений. Верни строго JSON с одним ID: {"selected_ids":[12]}.
"""
    user_payload = {
        "max_picks": max_picks,
        "candidates": [
            {
                "id": i, "move_number": r["move_number"], "move": r["san"],
                "side": r["side"], "stockfish_label": r["classification"],
                "stockfish_loss_pawns": round(r["loss"], 2),
                "played_position_eval_for_mover": round(r["after"], 2),
                "best_move": r.get("best_san", ""),
                "is_stockfish_top_choice": r["is_best_move"],
                "future_material_gain": round(r.get("future_material_gain", 0.0), 1),
                "is_tactical_best": r.get("is_tactical_best", False),
                "check": r["is_check"], "capture": r["is_capture"],
                "promotion": r.get("promotion", False),
                "material_balance_before": r.get("material_before", 0),
                "material_balance_after": r.get("material_after", 0),
                "previous_moves": r.get("context_before", []),
                "following_moves": r.get("context_after", []),
                "fen_before": r.get("fen_before", ""), "fen_after": r["fen"]
            } for i, r in enumerate(candidates)
        ]
    }
    try:
        response = requests.post(
            "https://apimira.com/v1/chat/completions",
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
            json={"model": model, "temperature": 0, "max_tokens": 400,
                  "messages": [{"role": "system", "content": system_prompt},
                               {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)}]},
            timeout=60
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"].strip()
        match = __import__("re").search(r"\{[\s\S]*\}", content)
        if not match:
            raise ValueError("ApiMira returned no JSON selection")
        ids = json.loads(match.group(0)).get("selected_ids", [])
        by_id = {i: candidate for i, candidate in enumerate(candidates)}
        selected = []
        for candidate_id in ids:
            if isinstance(candidate_id, int) and candidate_id in by_id and by_id[candidate_id] not in selected:
                selected.append(by_id[candidate_id])
            if len(selected) >= max_picks:
                break
        if not selected:
            raise ValueError("ApiMira returned an empty or invalid selection")
        log.info("ApiMira selected %d contextual moments from %d candidates using %s",
                 len(selected), len(candidates), model)
        return selected
    except Exception as exc:
        log.warning("ApiMira moment selection failed; Stockfish-only fallback: %s", exc)
        return None


def material_balance(board, color):
    values = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3,
              chess.ROOK: 5, chess.QUEEN: 9}
    return sum(values.get(piece.piece_type, 0) * (1 if piece.color == color else -1)
               for piece in board.piece_map().values())


def choose_moments(game, engine, player_color=chess.WHITE):
    board = game.board()
    records = []
    nodes = list(game.mainline())
    for ply, node in enumerate(nodes, start=1):
        move = node.move
        mover = board.turn
        board_before = board.copy()
        fen_before = board_before.fen()
        san = board.san(move)
        material_before = material_balance(board_before, mover)
        before_info = engine.analyse(board_before, chess.engine.Limit(depth=16))
        best_eval = score_for_color(before_info, mover)
        best_move = before_info.get("pv", [None])[0]
        best_san = board_before.san(best_move) if best_move else ""

        # Compare two resulting positions from the mover's perspective:
        # Stockfish's top move versus the move that was actually played.
        best_after_eval = -1000.0
        if best_move is not None:
            best_board = board_before.copy()
            best_board.push(best_move)
            best_after_info = engine.analyse(best_board, chess.engine.Limit(depth=16))
            best_after_eval = score_for_color(best_after_info, mover)

        board.push(move)
        after_info = engine.analyse(board, chess.engine.Limit(depth=16))
        played_eval = score_for_color(after_info, mover)
        material_after = material_balance(board, mover)
        loss = max(0.0, best_after_eval - played_eval) if best_move is not None else 0.0
        improvement = played_eval - best_after_eval
        is_best_move = move == best_move
        chess_brilliant = chess.pgn.NAG_BRILLIANT_MOVE in node.nags or "!!" in node.comment
        label, symbol, quality = classify_move(loss, chess_brilliant)
        if chess_brilliant:
            label, symbol, quality = "Блестящий (PGN)", "!!", "brilliant"
        records.append({
            "ply": ply, "move_number": (ply + 1) // 2, "san": san,
            "side": "White" if mover == chess.WHITE else "Black",
            "before": best_eval, "after": played_eval,
            "swing": abs(played_eval - best_eval), "improvement": improvement,
            "loss": loss, "classification": label, "symbol": symbol,
            "quality": quality, "fen": board.fen(), "fen_before": fen_before,
            "move": move.uci(), "best_san": best_san,
            "is_check": board.is_check(), "is_capture": board_before.is_capture(move),
            "promotion": move.promotion is not None,
            "material_before": material_before, "material_after": material_after,
            "player_move": mover == player_color, "is_brilliant": chess_brilliant,
            "is_best_move": is_best_move,
        })

    # Detect a tactical combination across the next two plies. This prevents
    # every routine Stockfish top move from being mislabeled as !!, while
    # recognizing the 12.Nd6+ deflection that wins the queen after ...cxd6 Bxb5.
    for i, record in enumerate(records):
        future_gain = 0.0
        if i + 2 < len(records) and records[i + 2]["side"] == record["side"]:
            future_gain = records[i + 2]["material_after"] - record["material_before"]
        record["future_material_gain"] = future_gain

        # Detect a genuine engine-approved sacrifice: the move is Stockfish's
        # top choice, gives up meaningful material after the opponent replies,
        # yet keeps a sound evaluation or wins the material back tactically.
        sacrifice_loss = 0.0
        eval_after_reply = None
        if i + 1 < len(records) and records[i + 1]["side"] != record["side"]:
            opponent_reply = records[i + 1]
            mover_material_after_reply = -opponent_reply["material_after"]
            sacrifice_loss = record["material_before"] - mover_material_after_reply
            eval_after_reply = -opponent_reply["after"]
        record["sacrifice_loss"] = sacrifice_loss
        record["eval_after_reply"] = eval_after_reply
        record["is_brilliant_sacrifice"] = bool(
            record["is_best_move"] and record["loss"] <= 0.18 and
            sacrifice_loss >= 2.5 and (
                (eval_after_reply is not None and eval_after_reply >= 0.25) or
                future_gain >= 2.5
            )
        )
        record["is_tactical_best"] = bool(
            record["is_best_move"] and future_gain >= 3.0 and
            (record["is_check"] or record["is_capture"] or record.get("promotion", False))
        )
        record["is_brilliant"] = bool(
            record["is_brilliant"] or record["is_tactical_best"] or
            record["is_brilliant_sacrifice"]
        )
        if record["is_brilliant"]:
            record["classification"], record["symbol"], record["quality"] = "Блестящий", "!!", "brilliant"
            record["is_brilliant"] = True

    for i, record in enumerate(records):
        record["context_before"] = [
            "{}{}{}".format(records[j]["move_number"], ". " if records[j]["side"] == "White" else "... ",
                            records[j]["san"])
            for j in range(max(0, i - 6), i)
        ]
        record["context_after"] = [
            "{}{}{}".format(records[j]["move_number"], ". " if records[j]["side"] == "White" else "... ",
                            records[j]["san"])
            for j in range(i + 1, min(len(records), i + 5))
        ]

    player_records = [r for r in records if r["player_move"]]
    candidates = [
        r for r in player_records
        if r["is_brilliant"] or r["loss"] <= 0.35 or r["is_check"] or
           r["is_capture"] or r["is_best_move"]
    ]
    # ApiMira must compare every eligible candidate, including verified
    # tactical combinations, so the contextual editor remains the single
    # source of the hero-moment selection.
    selected = apimira_select_moments(candidates, max_picks=1) if candidates else None
    if selected is None:
        fallback = [
            r for r in candidates
            if r["is_brilliant"] or (
                r["loss"] <= 0.03 and
                (r["is_check"] or r["is_capture"] or r["is_best_move"] or r["ply"] > 16)
            )
        ]
        selected = []
        for item in sorted(fallback, key=lambda r: (r["is_brilliant"], r["is_best_move"], -r["loss"]), reverse=True):
            if item["is_brilliant"] or all(abs(item["ply"] - other["ply"]) > 3 for other in selected):
                selected.append(item)
        selected = selected[:1]

    # Keep every objectively verified brilliant move. ApiMira may choose a
    # suggested hero for automatic workflows, but must not hide other brilliant moves.
    selected_ids = {id(x) for x in selected[:1]}
    selected = [r for r in player_records if id(r) in selected_ids]
    for record in records:
        if record.get("is_brilliant"):
            record["classification"], record["symbol"], record["quality"] = "Блестящий", "!!", "brilliant"
    log.info("Stockfish analysed %d plies; selected %d contextual player moments",
             len(records), len(selected))
    return selected, records


def font(size, bold=False):
    path="/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    return ImageFont.truetype(path,size)

QUALITY_STYLES = {
    "brilliant": ("#ffffff", "#13a6d8", "!!"),
    "theory": ("#ffffff", "#8267d8", "▤"),
    "best": ("#ffffff", "#22a65a", "!!"),
    "excellent": ("#ffffff", "#22a65a", "!"),
    "good": ("#ffffff", "#3297dc", "★"),
    "inaccuracy": ("#30220a", "#f2c230", "?!"),
    "mistake": ("#ffffff", "#ed8b32", "?"),
    "blunder": ("#ffffff", "#d94a55", "??"),
}


def title_frame(title, subtitle, number):
    canvas = Image.new("RGB", (720, 720), "#10151d")
    draw = ImageDraw.Draw(canvas)
    # A compact square title card that matches the full-board visual language.
    for x in range(0, 720, 90):
        for y in range(0, 720, 90):
            fill = "#151d27" if (x // 90 + y // 90) % 2 == 0 else "#19232e"
            draw.rectangle((x, y, x + 89, y + 89), fill=fill)
    overlay = Image.new("RGBA", (720, 720), (7, 12, 19, 205))
    canvas = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((54, 54, 666, 666), radius=34, fill="#111a26", outline="#34475b", width=2)
    draw.text((92, 100), "CHESS HIGHLIGHTS", font=font(23, True), fill="#a7f36b")
    draw.rounded_rectangle((92, 170, 628, 224), radius=17, fill="#1d2b3a")
    draw.text((116, 185), f"КЛЮЧЕВОЙ МОМЕНТ  {number}", font=font(18, True), fill="#c6d5e5")
    title_font = font(43, True)
    draw.multiline_text((92, 285), title, font=title_font, fill="#f5f7fb", spacing=12)
    draw.multiline_text((92, 405), subtitle, font=font(22), fill="#b9c7d6", spacing=12)
    draw.line((92, 570, 628, 570), fill="#344457", width=2)
    draw.text((92, 594), "ЛУЧШИЕ ХОДЫ ПАРТИИ", font=font(18, True), fill="#a7f36b")
    return canvas


def board_frame(fen, move_uci, ply, total, san, quality, episode, episode_total, key_move, effect_strength=0.0, threat_squares=None):
    board = chess.Board(fen)
    move = chess.Move.from_uci(move_uci)
    # The board is edge-to-edge and square, like the supplied reference clips.
    svg = chess.svg.board(
        board, size=720, coordinates=False,
        colors={"square light": "#e9edf2", "square dark": "#687789",
                "margin": "#10151d"}
    )
    png = cairosvg.svg2png(bytestring=svg.encode(), output_width=720, output_height=720)
    canvas = Image.open(io.BytesIO(png)).convert("RGBA")

    label, symbol, quality_name = quality
    fg, bg, icon = QUALITY_STYLES.get(quality_name, ("#dce5ef", "#263342", "•"))
    source_file, source_rank = chess.square_file(move.from_square), chess.square_rank(move.from_square)
    target_file, target_rank = chess.square_file(move.to_square), chess.square_rank(move.to_square)
    source_center = (int((source_file + 0.5) * 90), int((7 - source_rank + 0.5) * 90))
    target_center = (int((target_file + 0.5) * 90), int((7 - target_rank + 0.5) * 90))

    if key_move:
        # Highlight the move with a calm teal/gold path and a soft destination halo.
        tint = Image.new("RGBA", (720, 720), (0, 0, 0, 0))
        td = ImageDraw.Draw(tint)
        td.rectangle((target_file * 90, (7-target_rank) * 90,
                      (target_file+1) * 90, (8-target_rank) * 90),
                     fill=(35, 205, 132, int(65 + 80 * effect_strength)))
        canvas = Image.alpha_composite(canvas, tint)

        glow = Image.new("RGBA", (720, 720), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        cx, cy = target_center
        radius = int(30 + 13 * effect_strength)
        alpha = int(95 + 105 * effect_strength)
        gd.line((source_center, target_center), fill=(71, 220, 190, int(100 + 100 * effect_strength)),
                width=int(5 + 5 * effect_strength))
        for ring in range(3):
            rr = radius + ring * 14
            gd.ellipse((cx-rr, cy-rr, cx+rr, cy+rr),
                       outline=(66, 220, 178, max(24, alpha - ring*30)),
                       width=max(2, int(3 * effect_strength)))
        canvas = Image.alpha_composite(canvas, glow)

        # During the climax, pulse a clear ring around enemy pieces that are now attacked.
        if threat_squares:
            threat_layer = Image.new("RGBA", (720, 720), (0, 0, 0, 0))
            threat_draw = ImageDraw.Draw(threat_layer)
            pulse = int(5 * effect_strength)
            for square in threat_squares:
                sx = int((chess.square_file(square) + 0.5) * 90)
                sy = int((7 - chess.square_rank(square) + 0.5) * 90)
                rr = 27 + pulse
                threat_draw.ellipse((sx-rr, sy-rr, sx+rr, sy+rr),
                                    outline=(255, 75, 105, int(145 + 90 * effect_strength)),
                                    width=4 + int(2 * effect_strength))
                threat_draw.ellipse((sx-rr-7, sy-rr-7, sx+rr+7, sy+rr+7),
                                    outline=(255, 210, 220, int(65 + 80 * effect_strength)),
                                    width=2)
            canvas = Image.alpha_composite(canvas, threat_layer)

    draw = ImageDraw.Draw(canvas)
    # A compact evaluation marker sits beside the moved piece, not in a footer.
    cx, cy = target_center
    badge_x = min(690, max(30, cx + 28))
    badge_y = min(690, max(30, cy - 29))
    badge_radius = 25 if len(icon) <= 1 else 28
    if key_move:
        halo = int(7 + 7 * effect_strength)
        draw.ellipse((badge_x-badge_radius-halo, badge_y-badge_radius-halo,
                      badge_x+badge_radius+halo, badge_y+badge_radius+halo),
                     fill=(255, 255, 255, int(30 + 45 * effect_strength)))
    draw.ellipse((badge_x-badge_radius, badge_y-badge_radius,
                  badge_x+badge_radius, badge_y+badge_radius),
                 fill=bg, outline=fg, width=4 if key_move else 3)
    badge_font = font(25 if len(icon) <= 1 else 18, True)
    box = draw.textbbox((0, 0), icon, font=badge_font)
    draw.text((badge_x-(box[2]-box[0])/2, badge_y-(box[3]-box[1])/2-2),
              icon, font=badge_font, fill=fg)

    if key_move and effect_strength > 0.25:
        # A few restrained sparkles make the best move visually distinct.
        for dx, dy, size in [(-48,-34,5),(47,-43,4),(-42,45,4),(43,42,5)]:
            sx, sy = cx + dx, cy + dy
            draw.line((sx-size, sy, sx+size, sy), fill="#fff1a8", width=2)
            draw.line((sx, sy-size, sx, sy+size), fill="#fff1a8", width=2)

    # No app chrome, labels, counters, or side panels: the board fills the square frame.
    return canvas.convert("RGB")


def animated_move_frames(board_before, move, board_after, steps=8):
    """Render a piece travelling smoothly across a clean, edge-to-edge board."""
    colors = {"square light": "#e9edf2", "square dark": "#687789", "margin": "#10151d"}
    svg = chess.svg.board(board_before, size=720, coordinates=False, colors=colors)
    base = Image.open(io.BytesIO(cairosvg.svg2png(bytestring=svg.encode(), output_width=720, output_height=720))).convert("RGBA")
    moving_piece = board_before.piece_at(move.from_square)
    if moving_piece is None:
        final_svg = chess.svg.board(board_after, size=720, coordinates=False, lastmove=move, colors=colors)
        final = Image.open(io.BytesIO(cairosvg.svg2png(bytestring=final_svg.encode(), output_width=720, output_height=720))).convert("RGB")
        return [final] * steps
    ff, fr = chess.square_file(move.from_square), chess.square_rank(move.from_square)
    tf, tr = chess.square_file(move.to_square), chess.square_rank(move.to_square)
    start_xy, end_xy = ((ff + .5) * 90, (7-fr + .5) * 90), ((tf + .5) * 90, (7-tr + .5) * 90)
    mask = Image.new("RGBA", (720, 720), (0, 0, 0, 0))
    md = ImageDraw.Draw(mask)
    squares = [move.from_square, move.to_square]
    if board_before.is_en_passant(move):
        squares.append(chess.square(tf, fr))
    for sq in squares:
        file_, rank_ = chess.square_file(sq), chess.square_rank(sq)
        fill = "#e9edf2" if (file_ + rank_) % 2 else "#687789"
        md.rectangle((file_*90, (7-rank_)*90, (file_+1)*90, (8-rank_)*90), fill=fill)
    base = Image.alpha_composite(base, mask)
    piece_svg = chess.svg.piece(moving_piece, size=90)
    piece_png = Image.open(io.BytesIO(cairosvg.svg2png(bytestring=piece_svg.encode(), output_width=90, output_height=90))).convert("RGBA")
    frames = []
    for i in range(steps):
        t = (i+1)/steps
        eased = t*t*(3-2*t)
        x = start_xy[0] + (end_xy[0]-start_xy[0])*eased
        y = start_xy[1] + (end_xy[1]-start_xy[1])*eased
        frame = base.copy()
        # The destination tint fades smoothly as the moving piece arrives.
        cue_alpha = int(72 * max(0.0, 1.0 - eased))
        if cue_alpha:
            cue_layer = Image.new("RGBA", (720, 720), (0, 0, 0, 0))
            cue_draw = ImageDraw.Draw(cue_layer)
            cue_draw.rectangle((tf*90, (7-tr)*90, (tf+1)*90, (8-tr)*90), fill=(35, 205, 132, cue_alpha))
            frame = Image.alpha_composite(frame, cue_layer)
        frame.alpha_composite(piece_png, (int(x-45), int(y-45)))
        frames.append(frame.convert("RGB"))
    return frames


def cinematic_impact_frames(frame):
    """Flip the whole board, flash, and burst particles at the climax."""
    import math
    frames = []
    base = frame.convert("RGBA")
    cx = cy = 360
    particles = [(i * 137.508 % 360, 90 + (i * 47) % 250, 3 + i % 5) for i in range(34)]
    for i in range(20):
        t = i / 19
        angle = 360 * (1 - t) + 8 * (1 - t) ** 2
        zoom = 1.0 + 0.16 * math.sin(t * math.pi)
        w = int(720 * zoom)
        spun = base.resize((w, w), Image.Resampling.BICUBIC).rotate(angle, resample=Image.Resampling.BICUBIC)
        left = (w - 720) // 2
        spun = spun.crop((left, left, left + 720, left + 720))
        overlay = Image.new("RGBA", (720, 720), (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)
        ray_alpha = int(150 * (1 - t) + 20)
        ray_outer = int(120 + 420 * t)
        for j in range(28):
            a = j * 2 * math.pi / 28
            d.line((cx, cy, cx + math.cos(a) * ray_outer, cy + math.sin(a) * ray_outer), fill=(90, 225, 255, ray_alpha), width=2 + j % 3)
        radius = int(25 + 390 * t)
        ring_alpha = int(210 * (1 - t) ** 1.3)
        d.ellipse((cx-radius, cy-radius, cx+radius, cy+radius), outline=(130, 245, 255, ring_alpha), width=max(2, int(10 * (1-t))))
        for a_deg, distance, size in particles:
            a = a_deg * math.pi / 180
            travel = distance * t
            px, py = cx + math.cos(a) * travel, cy + math.sin(a) * travel
            alpha = int(255 * (1 - t))
            if alpha > 0:
                d.ellipse((px-size, py-size, px+size, py+size), fill=(150, 240, 255, alpha))
        combined = Image.alpha_composite(spun, overlay)
        if i in (2, 3):
            combined = Image.alpha_composite(combined, Image.new("RGBA", (720, 720), (225, 250, 255, 105 if i == 2 else 55)))
        shake = int((1 - t) * 10) if i < 12 else 0
        if shake:
            shifted = Image.new("RGBA", (720, 720), "#10151d")
            shifted.alpha_composite(combined, (shake if i % 2 else -shake, -shake if i % 3 else shake))
            combined = shifted
        frames.append(combined.convert("RGB"))
    return frames



def detect_music_beats(audio_path):
    """Detect musical beats with spectral flux, adaptive peak picking and tempo-grid tracking."""
    import numpy as np

    probe = subprocess.run([
        "ffmpeg", "-v", "error", "-i", audio_path,
        "-f", "f32le", "-ac", "1", "-ar", "22050", "pipe:1"
    ], check=True, capture_output=True)
    samples = np.frombuffer(probe.stdout, dtype="<f4").astype(np.float32, copy=False)
    if samples.size < 22050:
        return []

    # Remove DC and normalize quiet tracks without amplifying digital silence.
    samples = samples - float(np.mean(samples))
    peak = float(np.max(np.abs(samples)))
    if peak < 1e-5:
        return []
    samples = samples / peak

    # Short-time FFT gives much more precise transient timing than 100 ms RMS blocks.
    rate, frame_size, hop = 22050, 2048, 256
    if samples.size < frame_size:
        return []
    # Process the complete song in small FFT batches. This avoids allocating a
    # multi-minute frames x FFT matrix while preserving one global spectral profile.
    frame_count = 1 + (samples.size - frame_size) // hop
    chunk_frames = max(1, int(20 * rate / hop))
    window = np.hanning(frame_size).astype(np.float32)
    spectrum_sum = np.zeros(frame_size // 2 + 1, dtype=np.float64)
    for start_frame in range(0, frame_count, chunk_frames):
        end_frame = min(frame_count, start_frame + chunk_frames)
        sample_start = start_frame * hop
        sample_end = (end_frame - 1) * hop + frame_size
        frames = np.lib.stride_tricks.sliding_window_view(
            samples[sample_start:sample_end], frame_size
        )[::hop][:end_frame - start_frame]
        spectrum = np.abs(np.fft.rfft(frames * window, axis=1)).astype(np.float32)
        spectrum_sum += np.sum(spectrum, axis=0, dtype=np.float64)
    average = (spectrum_sum / max(1, frame_count)).astype(np.float32) + 1e-5
    whitening = np.power(average, 0.65)
    flux = np.zeros(frame_count, dtype=np.float32)
    for start_frame in range(0, frame_count, chunk_frames):
        end_frame = min(frame_count, start_frame + chunk_frames)
        context_start = max(0, start_frame - 1)
        sample_start = context_start * hop
        sample_end = (end_frame - 1) * hop + frame_size
        frames = np.lib.stride_tricks.sliding_window_view(
            samples[sample_start:sample_end], frame_size
        )[::hop][:end_frame - context_start]
        spectrum = np.abs(np.fft.rfft(frames * window, axis=1)).astype(np.float32)
        whitened = spectrum / whitening
        differences = np.maximum(0.0, np.diff(whitened, axis=0)).sum(axis=1)
        flux[start_frame:end_frame] = differences
    if flux.size < 20 or float(np.max(flux)) <= 1e-8:
        return []
    # Smooth only a little: keep sharp attacks while suppressing isolated noise.
    flux = np.convolve(flux, np.asarray([0.2, 0.6, 0.2], dtype=np.float32), mode="same")
    times = np.arange(flux.size, dtype=np.float32) * hop / rate

    # Local adaptive threshold: a quiet section should not inherit the threshold
    # from a much louder chorus elsewhere in the song.
    radius = max(1, int(0.75 * rate / hop))
    peaks = []
    for i in range(2, flux.size - 2):
        left = max(0, i - radius)
        right = min(flux.size, i + radius + 1)
        local = flux[left:right]
        median = float(np.median(local))
        mad = float(np.median(np.abs(local - median))) + 1e-8
        threshold = median + max(0.18 * float(np.max(local)), 1.15 * mad)
        if flux[i] >= threshold and flux[i] >= flux[i-1] and flux[i] > flux[i+1]:
            peaks.append((i, float(flux[i])))

    # Estimate the dominant beat period from onset-envelope autocorrelation.
    # Restrict to plausible musical tempos (60–190 BPM).
    envelope = flux - float(np.median(flux))
    envelope = np.maximum(envelope, 0.0)
    envelope = envelope / (float(np.max(envelope)) + 1e-8)
    min_lag = max(1, int(0.315 * rate / hop))
    max_lag = min(envelope.size // 2, int(1.0 * rate / hop))
    best_lag, best_score = 0, -1.0
    for lag in range(min_lag, max_lag + 1):
        a, b = envelope[:-lag], envelope[lag:]
        score = float(np.dot(a, b)) / max(1, a.size)
        # Mild preference for a stable, moderate beat rather than octave errors.
        if score > best_score:
            best_lag, best_score = lag, score

    selected = []
    if best_lag and best_score > 0.00005:
        period = best_lag * hop / rate
        # Find the strongest phase in one beat period, then snap grid points to
        # the nearest measured onset within ±90 ms.
        phase_scores = []
        phase_steps = max(1, min(best_lag, 40))
        for phase in range(phase_steps):
            indices = np.arange(phase, envelope.size, best_lag)
            phase_scores.append(float(np.sum(envelope[indices])) if indices.size else 0.0)
        phase = int(np.argmax(phase_scores)) * best_lag / phase_steps
        grid_times = np.arange(float(times[0]) + phase * hop / rate,
                               float(times[-1]), period, dtype=np.float32)
        for grid_time in grid_times:
            center = int(round(float(grid_time) * rate / hop))
            lo = max(1, center - int(0.09 * rate / hop))
            hi = min(flux.size - 1, center + int(0.09 * rate / hop) + 1)
            if hi <= lo:
                continue
            peak_idx = lo + int(np.argmax(flux[lo:hi]))
            strength = float(flux[peak_idx])
            # A beat can be quieter than the strongest transient; keep the grid
            # but score it against local energy so soft beats remain selectable.
            local_max = float(np.max(flux[max(0, peak_idx-radius):min(flux.size, peak_idx+radius+1)]))
            if strength >= max(float(np.median(flux)) * 1.25, local_max * 0.10):
                selected.append((float(times[peak_idx]), strength))

    # If tempo tracking is uncertain, fall back to onset peaks with a 260 ms
    # refractory interval. This still catches syncopation and half-time accents.
    if len(selected) < 5:
        selected = []
        min_separation = int(0.26 * rate / hop)
        for idx, strength in sorted(peaks, key=lambda item: item[1], reverse=True):
            if all(abs(idx - old_idx) >= min_separation for old_idx, _ in selected):
                selected.append((float(times[idx]), strength))
        selected.sort(key=lambda item: item[0])

    if not selected:
        return []
    # Collapse near-duplicate grid/onset hits and retain enough candidates for
    # the planner to choose softer subdivisions or stronger accents by move type.
    collapsed = []
    for beat_time, strength in sorted(selected, key=lambda item: item[0]):
        if collapsed and beat_time - collapsed[-1][0] < 0.22:
            if strength > collapsed[-1][1]:
                collapsed[-1] = (beat_time, strength)
        else:
            collapsed.append((beat_time, strength))
    strongest = max((item[1] for item in collapsed), default=1.0) or 1.0
    result = [{"time": round(t, 3), "strength": round(min(1.0, s / strongest), 3)}
              for t, s in collapsed[:10000]]
    log.info("Detected %d beat candidates; estimated tempo %.1f BPM",
             len(result), 60.0 / (best_lag * hop / rate) if best_lag else 0.0)
    return result

def transcribe_music_words(audio_path):
    """Transcribe song vocals through Groq Whisper and return word-level timestamps."""
    api_key = os.getenv("GROQ_API_KEY") or os.getenv("XAI_API_KEY")
    if not api_key:
        log.info("Groq API key is not configured; skipping lyric transcription")
        return []
    prepared = os.path.join(os.path.dirname(audio_path), "groq_transcription.mp3")
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-i", audio_path, "-vn",
        "-ac", "1", "-ar", "16000", "-b:a", "64k", prepared
    ], check=True, capture_output=True)
    if os.path.getsize(prepared) > 25 * 1024 * 1024:
        raise ValueError("Prepared audio exceeds Groq's 25 MB transcription limit")
    with open(prepared, "rb") as audio_file:
        response = requests.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": "Bearer " + api_key},
            files={"file": ("music.mp3", audio_file, "audio/mpeg")},
            data=[
                ("model", os.getenv("GROQ_STT_MODEL", "whisper-large-v3")),
                ("response_format", "verbose_json"),
                ("timestamp_granularities[]", "word"),
                ("timestamp_granularities[]", "segment"),
                ("temperature", "0")
            ],
            timeout=180
        )
    response.raise_for_status()
    payload = response.json()
    words = []
    for item in payload.get("words", []):
        word = str(item.get("word", "")).strip()
        if word and isinstance(item.get("start"), (int, float)):
            words.append({
                "word": word,
                "start": round(float(item["start"]), 2),
                "end": round(float(item.get("end", item["start"])), 2)
            })
    if not words:
        for segment in payload.get("segments", []):
            phrase = str(segment.get("text", "")).strip()
            if phrase:
                words.append({
                    "word": phrase,
                    "start": round(float(segment.get("start", 0)), 2),
                    "end": round(float(segment.get("end", segment.get("start", 0))), 2)
                })
    log.info("Groq Whisper transcribed %d timestamped lyric tokens", len(words))
    return words



def detect_music_highlights(audio_path, beats, lyrics=None):
    """Rank short song sections by musical energy, beat accents and vocal activity."""
    import numpy as np

    probe = subprocess.run([
        "ffmpeg", "-v", "error", "-i", audio_path,
        "-f", "f32le", "-ac", "1", "-ar", "11025", "pipe:1"
    ], check=True, capture_output=True)
    samples = np.frombuffer(probe.stdout, dtype="<f4")
    if samples.size < 11025 * 5:
        return []

    # Five-second windows with a half-second stride capture drops, choruses
    # and builds without overfitting to a single loud transient.
    rate, window, hop = 11025, 5 * 11025, 5512
    rms = []
    for start in range(0, max(1, samples.size - window + 1), hop):
        chunk = samples[start:start + window]
        if chunk.size < window:
            break
        rms.append(float(np.sqrt(np.mean(chunk * chunk) + 1e-12)))
    if not rms:
        return []
    rms = np.asarray(rms, dtype=np.float32)
    energy_scale = float(np.percentile(rms, 90)) or 1.0
    energy = np.clip(rms / energy_scale, 0.0, 1.5) / 1.5

    lyrics = lyrics or []
    candidates = []
    for index, value in enumerate(energy):
        start = index * hop / rate
        end = start + 5.0
        local_beats = [b for b in beats if start <= b["time"] < end]
        strengths = [float(b.get("strength", 0.0)) for b in local_beats]
        local_tokens = [
            item for item in lyrics
            if start <= float(item.get("start", -1)) < end
            and str(item.get("word", "")).strip()
        ]
        lyric_words = [str(item.get("word", "")).strip() for item in local_tokens]
        # Build real vocal phrases from Whisper timestamps. A phrase boundary is
        # a clear pause or punctuation; this is more useful than raw word count.
        phrases = []
        current = []
        for token in local_tokens:
            token_text = str(token.get("word", "")).strip()
            token_start = float(token.get("start", 0.0))
            token_end = float(token.get("end", token_start))
            previous_end = float(current[-1].get("end", 0.0)) if current else token_start
            if current and (token_start - previous_end > 0.48 or
                            any(mark in str(current[-1].get("word", "")) for mark in ".!?")):
                phrases.append(current)
                current = []
            current.append(token)
        if current:
            phrases.append(current)
        phrase_events = []
        for phrase in phrases:
            phrase_text = " ".join(str(token.get("word", "")).strip() for token in phrase)
            phrase_start = float(phrase[0].get("start", start))
            phrase_end = float(phrase[-1].get("end", phrase_start))
            phrase_duration = max(0.12, phrase_end - phrase_start)
            phrase_events.append({
                "start": round(phrase_start, 2), "end": round(phrase_end, 2),
                "text": phrase_text[:120], "words": len(phrase),
                "weight": round(min(1.0, 0.35 + len(phrase) / 9.0 + min(0.25, phrase_duration / 12.0)), 3)
            })
        beat_mean = float(np.mean(strengths)) if strengths else 0.0
        beat_peak = max(strengths, default=0.0)
        beat_density = min(1.0, len(local_beats) / 10.0)
        vocal_density = min(1.0, len(lyric_words) / 18.0)
        phrase_score = min(1.0, sum(float(p["weight"]) for p in phrase_events) / 2.2)
        phrase_beat_fit = 0.0
        if phrase_events and local_beats:
            phrase_beat_fit = max(
                float(p["weight"]) * max(
                    (float(b.get("strength", 0.0)) *
                     max(0.0, 1.0 - min(abs(float(b["time"]) - edge)
                                        for edge in (float(p["start"]), float(p["end"]))) / 0.65)
                     for b in local_beats), default=0.0)
                for p in phrase_events
            )
        # Vocals and phrase structure now outweigh raw loudness. A loud
        # instrumental transient alone should not win the hero section.
        score = (
            0.20 * float(value) +
            0.18 * beat_mean +
            0.10 * beat_peak +
            0.07 * beat_density +
            0.15 * vocal_density +
            0.17 * phrase_score +
            0.13 * phrase_beat_fit
        )
        candidates.append({
            "start": round(start, 2),
            "end": round(end, 2),
            "score": round(score, 3),
            "energy": round(float(value), 3),
            "beat_mean": round(beat_mean, 3),
            "beat_peak": round(beat_peak, 3),
            "beat_count": len(local_beats),
            "vocal_density": round(vocal_density, 3),
            "phrase_score": round(phrase_score, 3),
            "phrase_beat_fit": round(phrase_beat_fit, 3),
            "lyrics": " ".join(lyric_words)[:220],
            "lyric_phrases": phrase_events[:8]
        })

    chosen = []
    for item in sorted(candidates, key=lambda x: x["score"], reverse=True):
        if all(abs(item["start"] - other["start"]) >= 5.0 for other in chosen):
            chosen.append(item)
        if len(chosen) >= 12:
            break
    # Keep the globally strongest sections in score order. The planner must
    # compare the whole song, not only early timestamps.
    chosen.sort(key=lambda x: x["score"], reverse=True)
    log.info("Ranked %d distinct musical highlight sections across the full song", len(chosen))
    return chosen

def groq_music_timing_plan(beats, records, hero_ply, last_ply, lyrics=None, music_sections=None):
    """Ask Groq to align chess events with measured beats and timestamped song lyrics."""
    api_key = os.getenv("GROQ_API_KEY") or os.getenv("XAI_API_KEY")
    if not api_key or len(beats) < max(4, last_ply // 2):
        return None
    model = os.getenv("GROQ_PLANNER_MODEL", "llama-3.3-70b-versatile")
    moves = [{
        "ply": r["ply"], "move": r["san"], "side": r["side"],
        "quality": r["classification"], "symbol": r["symbol"],
        "is_check": r["is_check"], "is_capture": r["is_capture"],
        "is_best": r["is_brilliant"] or r["quality"] == "best",
        "is_hero": r["ply"] == hero_ply,
    } for r in records if r["ply"] <= last_ply]
    top_sections = sorted(music_sections or [], key=lambda x: x.get("score", 0), reverse=True)[:12]
    relevant_lyrics = []
    for section in top_sections:
        section_start = max(0.0, float(section.get("start", 0)) - 2.0)
        section_end = float(section.get("end", section_start)) + 2.0
        relevant_lyrics.extend(
            item for item in (lyrics or [])
            if section_start <= float(item.get("start", -1)) <= section_end
        )
    lyric_seen, lyric_context = set(), []
    for item in sorted(relevant_lyrics, key=lambda x: x.get("start", 0)):
        key = (item.get("start"), item.get("word"))
        if key not in lyric_seen:
            lyric_seen.add(key)
            lyric_context.append(item)

    # Send the planner beats around each globally ranked climax candidate and
    # enough preceding audio for the chess lead-in, retaining original indices.
    lead_in_seconds = min(120.0, max(0.0, (hero_ply - 1) * 1.65))
    planner_beat_indices = {
        i for i, beat in enumerate(beats)
        if any(
            float(section.get("start", 0)) - lead_in_seconds <= beat["time"]
            <= float(section.get("end", 0)) + 8.0
            for section in top_sections
        )
    }
    planner_beats = [
        {"beat_index": i, **beats[i]} for i in sorted(planner_beat_indices)
    ]

    prompt = {
        "task": "Analyze the ENTIRE song from beginning to end, choose its single strongest musical climax using beat intensity, builds/drops and timestamped lyrics, then build the chess edit around that exact timestamp.",
        "constraints": [
            "Return one beat_index for every ply, in strictly increasing order.",
            "Every move, including the hero move, must land on a nearby beat. Keep ordinary consecutive move starts between 0.95 and 1.65 seconds apart so the animation and 0.42-second badge hold finish before the next move; never create a dramatic empty pause before the hero.",
            "Do not add a special pause before the hero move: place it within 0.95–1.65 seconds after the previous move. Leave at least 4.7 seconds after the hero starts for its full animation, impact and badge hold.",
            "The ranked music_sections cover the COMPLETE uploaded song. Compare sections across the entire duration and select exactly one best climax/drop/chorus. Do not default to the first loud section or an early beat.",
            "The hero moment is primarily a VOCAL/LYRIC moment, not merely the loudest instrumental beat. Give timestamped words, phrase starts, phrase endings and meaningful vocal emphasis at least equal importance to beat strength.",
            "Choose the best full-song section using its lyric_phrases, phrase_beat_fit and vocal_density. Prefer a memorable, emotionally emphatic or clearly articulated sung phrase whose timing reinforces the chess tactic; a loud instrumental-only section must lose to a strong vocal phrase when the latter has good rhythmic support.",
            "Place the hero move on a measured beat tightly aligned with the start, stressed word or ending of the chosen lyric phrase (ideally within 0.00–0.30 seconds of the vocal accent). Do not place it on an unrelated beat just because that beat has a higher raw strength.",
            "Use exact timestamped lyric words and phrase boundaries as timing anchors. Compare vocal phrases across the ENTIRE song, not only its opening. Never invent lyrics or infer words that Whisper did not return.",
            "Schedule all moves before the hero backwards from the chosen climax timestamp, using earlier beats as a rhythmic build-up. Ordinary moves use lighter beats; captures and checks use stronger accents. The first move must occur before the hero so the audio excerpt contains the lead-in.",
            "For ordinary moves, use lighter rhythmic beats; for captures/checks use stronger accents. Reserve the strongest beat that is also well aligned to a standout vocal phrase for the hero move.",
            "The hero's lyric phrase alignment takes priority over a small difference in beat strength. Prefer an on-beat stressed word or phrase boundary over a louder beat that falls between sung words.",
            "Do not force every move onto a lyric; prioritize beat alignment and natural visual pacing.",
            "Do not invent timestamps, beats or chess moves.",
            "Return JSON only: {\"moves\":[{\"ply\":1,\"beat_index\":0,\"lyric\":\"optional exact lyric phrase\"}]}"
        ],
        "hero_ply": hero_ply,
        "moves": moves,
        "beats": planner_beats,
        "timestamped_lyrics": lyric_context[:700],
        "music_sections": top_sections
    }
    try:
        response = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": "You are a precise music-video timing editor. Return valid JSON only and follow every timing constraint."},
                    {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)}
                ],
                "temperature": 0.1,
                "max_tokens": 3000,
                "response_format": {"type": "json_object"}
            },
            timeout=90
        )
        response.raise_for_status()
        raw = response.json()["choices"][0]["message"]["content"]
        planned = json.loads(raw).get("moves", [])
        beat_by_ply = {}
        for item in planned:
            ply, beat_index = item.get("ply"), item.get("beat_index")
            if isinstance(ply, int) and isinstance(beat_index, int) and 0 <= beat_index < len(beats):
                beat_by_ply[ply] = beat_index
        expected = list(range(1, last_ply + 1))
        if any(p not in beat_by_ply for p in expected):
            raise ValueError("Groq timing plan is incomplete")
        times = [beats[beat_by_ply[p]]["time"] for p in expected]
        if any((b - a < 0.95 or b - a > (5.2 if expected[i] == hero_ply else 1.65)) for i, (a, b) in enumerate(zip(times, times[1:]))):
            raise ValueError("Groq timing plan does not leave enough animation time between moves")
        plan = {ply: beats[beat_by_ply[ply]]["time"] for ply in expected}
        log.info("Groq aligned %d chess moves with beat events and %d lyric tokens using %s",
                 len(plan), len(lyrics or []), model)
        return plan
    except Exception as exc:
        log.warning("Groq timing plan unavailable; using beat-based fallback: %s", exc)
        return None

def build_music_timing_plan(audio_path, game, moments, records):
    hero_ply = moments[0]["ply"]
    last_ply = min(len(list(game.mainline_moves())), hero_ply + 4)
    beats = detect_music_beats(audio_path)
    try:
        lyrics = transcribe_music_words(audio_path)
    except Exception as exc:
        log.warning("Groq lyric transcription unavailable; continuing with beat-only sync: %s", exc)
        lyrics = []
    if len(beats) < last_ply:
        log.warning("Not enough detected beat events (%d) for %d moves; retaining natural animation timing",
                    len(beats), last_ply)
        return None, 0.0
    music_sections = detect_music_highlights(audio_path, beats, lyrics)
    plan = groq_music_timing_plan(beats, records, hero_ply, last_ply, lyrics=lyrics, music_sections=music_sections)
    if plan:
        # Trim the track to the first move's selected beat; keep all planned
        # move timestamps relative to this exact audio excerpt.
        audio_start = float(plan[1])
        return {ply: max(0.0, timestamp - audio_start) for ply, timestamp in plan.items()}, audio_start
    # Fallback still anchors the hero to the strongest beat inside the best
    # section found across the complete song, then builds earlier moves backwards.
    if not music_sections:
        log.warning("No full-song climax sections were available for fallback timing")
        return None, 0.0
    best_section = max(music_sections, key=lambda item: item.get("score", 0.0))
    section_start = float(best_section.get("start", 0.0))
    section_end = float(best_section.get("end", section_start + 5.0))
    hero_candidates = [
        i for i, beat in enumerate(beats)
        if section_start <= beat["time"] < section_end
    ]
    if not hero_candidates:
        midpoint = (section_start + section_end) / 2.0
        hero_candidates = [min(range(len(beats)), key=lambda i: abs(beats[i]["time"] - midpoint))]
    # Score the hero beat by both transient strength and alignment with an
    # actual sung phrase. Vocal alignment wins over a modest raw-beat advantage.
    phrase_events = best_section.get("lyric_phrases", [])
    def hero_beat_score(index):
        beat = beats[index]
        strength = float(beat.get("strength", 0.0))
        if not phrase_events:
            return strength
        vocal_fit = 0.0
        for phrase in phrase_events:
            phrase_start = float(phrase.get("start", 0.0))
            phrase_end = float(phrase.get("end", phrase_start))
            distance = min(abs(float(beat["time"]) - phrase_start),
                           abs(float(beat["time"]) - phrase_end))
            # Also reward a beat landing on a timestamped word inside a phrase.
            if distance <= 0.38:
                vocal_fit = max(vocal_fit, float(phrase.get("weight", 0.5)) *
                                (1.0 - distance / 0.38))
        return 0.38 * strength + 0.62 * vocal_fit
    hero_index = max(hero_candidates, key=hero_beat_score)
    chosen_by_ply = {hero_ply: hero_index}

    cursor_index = hero_index
    cursor_time = beats[hero_index]["time"]
    for ply in range(hero_ply - 1, 0, -1):
        window = [
            i for i in range(cursor_index)
            if cursor_time - 1.65 <= beats[i]["time"] <= cursor_time - 0.95
        ]
        if window:
            index = max(window, key=lambda i: beats[i]["strength"])
        else:
            earlier = [i for i in range(cursor_index) if beats[i]["time"] <= cursor_time - 0.95]
            if not earlier:
                return None, 0.0
            index = earlier[-1]
        chosen_by_ply[ply] = index
        cursor_index = index
        cursor_time = beats[index]["time"]

    cursor_index = hero_index
    cursor_time = beats[hero_index]["time"]
    for ply in range(hero_ply + 1, last_ply + 1):
        gap = 4.7 if ply == hero_ply + 1 else 0.95
        eligible = [
            i for i, beat in enumerate(beats)
            if i > cursor_index and beat["time"] >= cursor_time + gap
        ]
        if not eligible:
            return None, 0.0
        index = eligible[0]
        chosen_by_ply[ply] = index
        cursor_index = index
        cursor_time = beats[index]["time"]

    absolute_plan = {ply: beats[index]["time"] for ply, index in chosen_by_ply.items()}
    audio_start = float(absolute_plan[1])
    return {ply: max(0.0, timestamp - audio_start) for ply, timestamp in absolute_plan.items()}, audio_start

def render_video(game, moments, records, workdir, job_id, timing_plan=None):
    moves = list(game.mainline_moves())
    if not moments:
        raise ValueError("Не удалось найти главный момент для создания видео.")

    hero = moments[0]
    hero_ply = hero["ply"]
    record_by_ply = {r["ply"]: r for r in records}
    frame_dir = os.path.join(workdir, "frames")
    os.makedirs(frame_dir, exist_ok=True)
    idx = 0

    def save_frame(frame, repeats=1):
        nonlocal idx
        for _ in range(repeats):
            frame.save(os.path.join(frame_dir, f"{idx:05d}.png"))
            idx += 1

    board = game.board()
    total = len(moves)
    # Keep the complete lead-in from the initial position, the single climax,
    # and only a short continuation (two moves) so the video stays focused.
    last_ply = min(total, hero_ply + 4)
    opening_svg = chess.svg.board(
        board, size=720, coordinates=False,
        colors={"square light": "#e9edf2", "square dark": "#687789", "margin": "#10151d"}
    )
    opening = Image.open(io.BytesIO(cairosvg.svg2png(
        bytestring=opening_svg.encode(), output_width=720, output_height=720
    ))).convert("RGB")
    save_frame(opening, 4)

    for ply, move in enumerate(moves[:last_ply], start=1):
        before = board.copy()
        if timing_plan and ply in timing_plan:
            target_frame = max(0, int(round(float(timing_plan[ply]) * 12)))
            if idx < target_frame:
                hold_svg = chess.svg.board(before, size=720, coordinates=False,
                    colors={"square light": "#e9edf2", "square dark": "#687789", "margin": "#10151d"})
                hold_frame = Image.open(io.BytesIO(cairosvg.svg2png(
                    bytestring=hold_svg.encode(), output_width=720, output_height=720
                ))).convert("RGB")
                save_frame(hold_frame, target_frame - idx)
        san = board.san(move)
        board.push(move)
        after = board.copy()
        record = record_by_ply[ply]
        quality = (record["classification"], record["symbol"], record["quality"])
        is_hero = ply == hero_ply
        is_combo_payoff = (ply == hero_ply + 2 and before.piece_at(move.to_square) is not None
                           and before.piece_at(move.to_square).piece_type == chess.QUEEN
                           and before.piece_at(move.to_square).color != before.turn)

        # Faster lead-in; reserve the slower, more expressive animation for the climax.
        steps = 26 if is_hero else 5
        # A brief, understated cue shows only the destination square.
        tf, tr = chess.square_file(move.to_square), chess.square_rank(move.to_square)
        preview_svg = chess.svg.board(before, size=720, coordinates=False,
            colors={"square light": "#e9edf2", "square dark": "#687789", "margin": "#10151d"})
        preview = Image.open(io.BytesIO(cairosvg.svg2png(bytestring=preview_svg.encode(), output_width=720, output_height=720))).convert("RGBA")
        cue_layer = Image.new("RGBA", (720, 720), (0, 0, 0, 0))
        cue_draw = ImageDraw.Draw(cue_layer)
        cue_draw.rectangle((tf*90, (7-tr)*90, (tf+1)*90, (8-tr)*90), fill=(35, 205, 132, 72))
        preview = Image.alpha_composite(preview, cue_layer)
        save_frame(preview.convert("RGB"), 1)
        for frame in animated_move_frames(before, move, after, steps=steps):
            save_frame(frame)

        # After every move, show the move's quality symbol. On the climax,
        # identify only the queen involved in the tactic and the checked king.
        if is_combo_payoff:
            # The combination's payoff gets its own impact: the queen is captured.
            payoff_frame = board_frame(after.fen(), move.uci(), ply, total, san, quality,
                                        1, 1, True, 1.0, threat_squares=None)
            save_frame(payoff_frame, 3)
            for impact_frame in cinematic_impact_frames(payoff_frame):
                save_frame(impact_frame)
            save_frame(payoff_frame, 5)  # extra ~0.42 s with the quality badge visible
        elif is_hero:
            mover = before.turn
            threat_squares = [
                sq for sq, piece in after.piece_map().items()
                if piece.color != mover
                and piece.piece_type in (chess.QUEEN, chess.KING)
                and after.attackers(mover, sq)
            ]
            # A full-screen cinematic impact replaces the slow square cue.
            hero_frame = board_frame(after.fen(), move.uci(), ply, total, san, quality,
                                     1, 1, True, 1.0, threat_squares=threat_squares)
            save_frame(hero_frame, 3)
            for impact_frame in cinematic_impact_frames(hero_frame):
                save_frame(impact_frame)
            save_frame(hero_frame, 5)  # extra ~0.42 s with the quality badge visible
        else:
            frame = board_frame(
                after.fen(), move.uci(), ply, total, san, quality,
                1, 1, False
            )
            # A slightly longer pause on captures, checks and promotions
            # makes the notation/quality badge readable without slowing
            # every quiet move excessively.
            # Keep the final board and its move-quality badge visible for ~0.42 s.
            save_frame(frame, 5)

    # Hold the last shown position briefly after the short post-highlight context.
    if last_ply:
        final_record = record_by_ply[last_ply]
        save_frame(board_frame(            board.fen(), moves[last_ply-1].uci(), last_ply, total, "",
            (final_record["classification"], final_record["symbol"], final_record["quality"]),
            1, 1, False
        ), 8)

    output = os.path.join(workdir, "highlight.mp4")
    subprocess.run([
        "ffmpeg", "-y", "-framerate", "12", "-i", os.path.join(frame_dir, "%05d.png"),
        "-vf", "fps=30,format=yuv420p", "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "19", "-movflags", "+faststart", output
    ], check=True, capture_output=True)
    log.info(
        "Rendered focused board-only animation from initial position; climax at ply %s (%s), stopped at ply %s",
        hero_ply, hero["san"], last_ply
    )
    return output

def upload_video(path, key):
    required=["HF_S3_ACCESS_KEY","HF_S3_SECRET_KEY"]
    missing=[k for k in required if not os.getenv(k)]
    if missing: raise RuntimeError("Не настроены переменные Hugging Face S3: "+", ".join(missing))
    client=boto3.client("s3",endpoint_url="https://oriant765001.s3.hf.co",aws_access_key_id=os.environ["HF_S3_ACCESS_KEY"],aws_secret_access_key=os.environ["HF_S3_SECRET_KEY"],region_name="us-east-1",config=Config(s3={"addressing_style":"path"}))
    client.upload_file(path,"chess-highlights",key,ExtraArgs={"ContentType":"video/mp4"})
    return client.generate_presigned_url("get_object",Params={"Bucket":"chess-highlights","Key":key},ExpiresIn=604800)

def download_music_blob(url, path):
    """Download a user-uploaded audio blob with a strict size cap."""
    from urllib.parse import urlparse
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".public.blob.vercel-storage.com"):
        raise ValueError("Недопустимый адрес музыкального файла.")
    response = requests.get(url, stream=True, timeout=(15, 90))
    response.raise_for_status()
    total = 0
    with open(path, "wb") as target:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > 20 * 1024 * 1024:
                raise ValueError("Музыкальный файл превышает лимит 20 МБ.")
            target.write(chunk)
    if total == 0:
        raise ValueError("Загруженный музыкальный файл пуст.")


def delete_music_blob(url):
    """Remove temporary public audio after processing."""
    token = os.getenv("BLOB_READ_WRITE_TOKEN")
    if not token or not url:
        return
    try:
        response = requests.delete(
            "https://blob.vercel-storage.com/",
            params={"urls": json.dumps([url])},
            headers={"Authorization": "Bearer " + token},
            timeout=30
        )
        response.raise_for_status()
        log.info("Deleted temporary audio blob after processing")
    except Exception as exc:
        log.warning("Could not delete temporary audio blob: %s", exc)


def add_music_track(video_path, audio_path, workdir, start_override=None):
    """Select the loudest continuous excerpt that fits the highlight, then mux it."""
    import array
    probe = subprocess.run(["ffmpeg", "-v", "error", "-i", audio_path, "-f", "f32le", "-ac", "1", "-ar", "11025", "pipe:1"], check=True, capture_output=True)
    samples = array.array("f")
    samples.frombytes(probe.stdout)
    if not samples:
        raise ValueError("Не удалось прочитать музыкальный файл.")
    duration_result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", video_path], check=True, capture_output=True, text=True)
    video_duration = float(duration_result.stdout.strip())
    sample_rate = 11025
    track_duration = len(samples) / sample_rate
    start = max(0.0, min(float(start_override), max(0.0, track_duration - 0.1))) if start_override is not None else 0.0
    if start_override is None and track_duration > video_duration:
        block_size = sample_rate // 2
        block_energy = []
        for offset in range(0, len(samples), block_size):
            block = samples[offset:offset + block_size]
            block_energy.append(sum(float(v) * float(v) for v in block) / max(1, len(block)))
        window_blocks = max(1, int(video_duration / 0.5))
        rolling = sum(block_energy[:window_blocks])
        best_energy, best_start = rolling, 0
        for block_index in range(1, max(1, len(block_energy) - window_blocks + 1)):
            rolling += block_energy[block_index + window_blocks - 1] - block_energy[block_index - 1]
            if rolling > best_energy:
                best_energy, best_start = rolling, block_index * block_size
        start = best_start / sample_rate
    output = os.path.join(workdir, "highlight_with_music.mp4")
    fade_out = max(0.0, video_duration - 1.2)
    subprocess.run(["ffmpeg", "-y", "-stream_loop", "-1", "-ss", f"{start:.3f}", "-i", audio_path, "-i", video_path,
        "-map", "1:v:0", "-map", "0:a:0", "-t", f"{video_duration:.3f}",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-af", f"afade=t=in:st=0:d=0.8,afade=t=out:st={fade_out:.3f}:d=1.2",
        "-shortest", "-movflags", "+faststart", output], check=True, capture_output=True)
    return output


def process(job):
    job_id = str(job["id"])
    update_job(job_id, status="processing", progress=5, progress_message="Загружаем партию")
    game = read_game(job)
    update_job(job_id, progress=15, progress_message="Анализируем каждый ход Stockfish")
    github_login = None
    if job.get("user_id"):
        try:
            with db() as conn, conn.cursor() as cur:
                cur.execute("SELECT github_login FROM chess_highlights.auth_sessions WHERE user_id=%s ORDER BY last_seen_at DESC LIMIT 1", (job["user_id"],))
                user_row = cur.fetchone()
                github_login = user_row["github_login"] if user_row else None
        except Exception as exc:
            log.warning("Could not resolve signed-in player from PGN headers: %s", exc)
    player_color = choose_player_color(game, github_login)
    log.info("Highlight side: %s (PGN White=%s, Black=%s)",
             "White" if player_color == chess.WHITE else "Black",
             game.headers.get("White", "?"), game.headers.get("Black", "?"))
    with chess.engine.SimpleEngine.popen_uci(ENGINE_PATH) as engine:
        moments, records = choose_moments(game, engine, player_color)

    selected_ply = job.get("selected_ply")
    if selected_ply is None:
        # First pass: expose all strong moves to the user before rendering.
        # The selection list is intentionally strict: show only moves that
        # Stockfish/PGN evidence identifies as genuinely brilliant.
        candidates = [
            record for record in records
            if record["player_move"] and record.get("is_brilliant")
        ]
        candidates.sort(key=lambda record: record["ply"])
        if not candidates:
            if job.get("music_url"):
                delete_music_blob(job["music_url"])
            raise ValueError("В этой партии не найдено подтверждённых блестящих ходов. Попробуй другую партию.")
        with db() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM chess_highlights.highlights WHERE job_id=%s", (job_id,))
            for move in candidates:
                cur.execute(
                    "INSERT INTO chess_highlights.highlights(job_id,ply,san,evaluation_before,evaluation_after,swing,label) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (job_id, move["ply"], move["san"], move["before"], move["after"],
                     move["swing"], move["classification"])
                )
        update_job(
            job_id, status="awaiting_selection", progress=100,
            progress_message="Анализ завершён. Выбери главный ход в разделе «Лучшие ходы».",
            error_message=None
        )
        log.info("Job %s analyzed: %d candidate moves are waiting for user selection",
                 job_id, len(candidates))
        return

    hero = next(
        (record for record in records
         if record["ply"] == int(selected_ply) and record["player_move"]),
        None
    )
    if hero is None:
        raise ValueError("Выбранный ход больше не найден в анализе партии.")
    moments = [hero]
    update_job(job_id, progress=60, progress_message="Монтируем выбранный лучший ход")

    with tempfile.TemporaryDirectory() as workdir:
        music_data = job.get("music_base64")
        music_url = job.get("music_url")
        timing_plan = None
        music_start = 0.0
        audio_path = None
        if music_data or music_url:
            update_job(job_id, progress=68, progress_message="Анализируем биты и музыкальные акценты")
            audio_path = os.path.join(workdir, "uploaded_music")
            try:
                if music_url:
                    download_music_blob(music_url, audio_path)
                else:
                    with open(audio_path, "wb") as audio_file:
                        audio_file.write(__import__("base64").b64decode(music_data))
                timing_plan, music_start = build_music_timing_plan(audio_path, game, moments, records)
            except Exception as exc:
                log.warning("Music timing analysis failed; rendering with natural timing: %s", exc)
                timing_plan = None
                music_start = 0.0
        video = render_video(game, moments, records, workdir, job_id, timing_plan=timing_plan)
        if audio_path:
            update_job(job_id, progress=76, progress_message="Синхронизируем видео с музыкой")
            try:
                video = add_music_track(video, audio_path, workdir, start_override=music_start)
            finally:
                if music_url:
                    delete_music_blob(music_url)
        update_job(job_id, progress=80, progress_message="Загружаем готовое видео в хранилище")
        key = f"jobs/{job_id}/highlight.mp4"
        url = upload_video(video, key)
    update_job(job_id, progress=90, progress_message="Сохраняем результат")
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE chess_highlights.jobs SET status='completed',progress=100,progress_message='Хайлайт готов',result_bucket_path=%s,result_url=%s,music_base64=NULL,music_url=NULL,completed_at=now(),updated_at=now() WHERE id=%s",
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
                update_job(str(job["id"]),status="failed",error_message=str(exc)[:1000],progress_message="Ошибка обработки",music_base64=None,music_url=None)
                # Keep the uploaded music while the user is still choosing a
                # climax. It is consumed only after a selected move is rendered.
                if job.get("music_url") and job.get("selected_ply") is not None:
                    delete_music_blob(job["music_url"])
        except Exception:
            log.exception("Worker loop error")
            time.sleep(5)

if __name__=="__main__": main()