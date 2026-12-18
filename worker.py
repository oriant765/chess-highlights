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

def fetch_chesscom(url):
    response=requests.get(url, headers={"User-Agent":"Mozilla/5.0 ChessHighlights/1.0"}, timeout=30)
    response.raise_for_status()
    html=response.text
    import re, html as htmlmod, json
    candidates=re.findall(r'"pgn"\s*:\s*"((?:\\\\.|[^"\\\\])*)"', html)
    for raw in candidates:
        try:
            decoded=json.loads('"' + raw + '" ')
            if decoded and "1." in decoded: return decoded
        except Exception: pass
    candidates=re.findall(r'data-pgn=["\']([^"\']+)["\']',html)
    for raw in candidates:
        decoded=htmlmod.unescape(raw)
        if "1." in decoded: return decoded
    raise ValueError("Не удалось получить PGN с этой страницы Chess.com. Проверь, что партия публичная и завершённая.")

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

def choose_moments(game, engine):
    board=game.board(); records=[]; ply=0; before=eval_cp(engine,board)
    for move in game.mainline_moves():
        ply+=1; san=board.san(move); board.push(move); after=eval_cp(engine,board)
        swing=abs(after-before)
        records.append({"ply":ply,"san":san,"before":before,"after":after,"swing":swing,"fen":board.fen(),"move":move.uci()})
        before=after
    candidates=[r for r in records if r["swing"]>=1.0]
    if len(candidates)<3: candidates=sorted(records,key=lambda r:r["swing"],reverse=True)[:3]
    candidates=sorted(candidates,key=lambda r:r["swing"],reverse=True)[:5]
    return sorted(candidates,key=lambda r:r["ply"]), records

def font(size, bold=False):
    path="/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    return ImageFont.truetype(path,size)

def board_frame(fen, move_uci, ply, total, title):
    board=chess.Board(fen); move=chess.Move.from_uci(move_uci)
    svg=chess.svg.board(board, size=660, coordinates=False, lastmove=move, colors={"square light":"#e7e5df","square dark":"#66707d","margin":"#111722","coord":"#d6dbe2"})
    png=cairosvg.svg2png(bytestring=svg.encode(),output_width=660,output_height=660)
    board_img=Image.open(io.BytesIO(png)).convert("RGB")
    canvas=Image.new("RGB",(720,1280),"#0d1118"); draw=ImageDraw.Draw(canvas)
    draw.text((40,72),"CHESS HIGHLIGHTS",font=font(22,True),fill="#a7f36b")
    draw.text((40,120),title[:34],font=font(30,True),fill="#f4f6fb")
    canvas.paste(board_img,(30,260))
    draw.text((40,1000),f"ХОД {ply}  ·  {total}",font=font(24,True),fill="#a7f36b")
    draw.text((40,1055),"Ключевой момент партии",font=font(21),fill="#c8d0dc")
    draw.rounded_rectangle((40,1140,680,1198),radius=15,fill="#1b2531",outline="#364352",width=2)
    draw.text((62,1155),"♟  Анализ Stockfish",font=font(19,True),fill="#e8edf5")
    return canvas

def render_video(game, moments, workdir, job_id):
    moves=list(game.mainline_moves()); board=game.board(); snapshots=[]
    for move in moves:
        san=board.san(move); board.push(move); snapshots.append((board.copy(),move,san))
    frame_dir=os.path.join(workdir,"frames"); os.makedirs(frame_dir,exist_ok=True)
    idx=0; total=len(moves)
    for moment in moments:
        lo=max(0,moment["ply"]-4); hi=min(total,moment["ply"]+2)
        for i in range(lo,hi):
            b,m,san=snapshots[i]
            title=f"{moment['san']}  ·  {moment['swing']:+.1f}"
            frame=board_frame(b.fen(),m.uci(),i+1,total,title)
            frame.save(os.path.join(frame_dir,f"{idx:05d}.png")); idx+=1
    if idx==0: raise ValueError("В партии недостаточно ходов для создания видео.")
    output=os.path.join(workdir,"highlight.mp4")
    subprocess.run(["ffmpeg","-y","-framerate","2","-i",os.path.join(frame_dir,"%05d.png"),"-vf","fps=30,format=yuv420p","-c:v","libx264","-preset","veryfast","-crf","22","-movflags","+faststart",output],check=True,capture_output=True)
    return output

def upload_video(path, key):
    required=["HF_S3_ACCESS_KEY","HF_S3_SECRET_KEY"]
    missing=[k for k in required if not os.getenv(k)]
    if missing: raise RuntimeError("Не настроены переменные Hugging Face S3: "+", ".join(missing))
    client=boto3.client("s3",endpoint_url="https://oriant765001.s3.hf.co",aws_access_key_id=os.environ["HF_S3_ACCESS_KEY"],aws_secret_access_key=os.environ["HF_S3_SECRET_KEY"],region_name="us-east-1",config=Config(s3={"addressing_style":"path"}))
    client.upload_file(path,"chess-highlights",key,ExtraArgs={"ContentType":"video/mp4"})
    return client.generate_presigned_url("get_object",Params={"Bucket":"chess-highlights","Key":key},ExpiresIn=604800)

def process(job):
    job_id=str(job["id"]); update_job(job_id,status="processing",progress=5,progress_message="Загружаем партию")
    game=read_game(job); update_job(job_id,progress=15,progress_message="Анализируем ходы Stockfish")
    with chess.engine.SimpleEngine.popen_uci(ENGINE_PATH) as engine:
        moments,records=choose_moments(game,engine)
    update_job(job_id,progress=60,progress_message="Создаём видео хайлайтов")
    with tempfile.TemporaryDirectory() as workdir:
        video=render_video(game,moments,workdir,job_id)
        update_job(job_id,progress=80,progress_message="Загружаем готовое видео в хранилище")
        key=f"jobs/{job_id}/highlight.mp4"; url=upload_video(video,key)
    update_job(job_id,progress=90,progress_message="Сохраняем найденные лучшие моменты")
    with db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM chess_highlights.highlights WHERE job_id=%s",(job_id,))
        for m in moments:
            cur.execute("INSERT INTO chess_highlights.highlights(job_id,ply,san,evaluation_before,evaluation_after,swing,label) VALUES (%s,%s,%s,%s,%s,%s,%s)",(job_id,m["ply"],m["san"],m["before"],m["after"],m["swing"],"Тактический поворот" if m["swing"]>=2 else "Ключевой ход"))
        cur.execute("UPDATE chess_highlights.jobs SET status='completed',progress=100,progress_message='Хайлайт готов',result_bucket_path=%s,result_url=%s,completed_at=now(),updated_at=now() WHERE id=%s",(key,url,job_id))

def claim_job():
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM chess_highlights.jobs WHERE status='queued' ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED")
        job=cur.fetchone()
        if not job: return None
        cur.execute("UPDATE chess_highlights.jobs SET status='processing',started_at=now(),updated_at=now() WHERE id=%s",(job["id"],))
        return job

def main():
    log.info("Chess Highlights worker started")
    while True:
        try:
            job=claim_job()
            if not job: time.sleep(4); continue
            try: process(job)
            except Exception as exc:
                log.exception("Job %s failed",job["id"])
                update_job(str(job["id"]),status="failed",error_message=str(exc)[:1000],progress_message="Ошибка обработки")
        except Exception: log.exception("Worker loop error"); time.sleep(5)

if __name__=="__main__": main()