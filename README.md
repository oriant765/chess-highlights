# Chess Highlights

Create short chess highlight videos from public Chess.com games or PGN input.

## Inputs
- Public Chess.com game links
- PGN text
- `.pgn` and `.txt` files (2 MB maximum)

## Stack
- Next.js on Vercel
- Neon PostgreSQL, schema `chess_highlights`
- Railway worker for Stockfish analysis and MP4 rendering
- Hugging Face Bucket for generated videos

## Development
1. Copy `.env.example` to `.env.local` and set `DATABASE_URL`.
2. Run `npm install`.
3. Run `npm run dev`.

The API route creates jobs in `chess_highlights.jobs`. A Railway worker will consume queued jobs and write highlight metadata and rendered-video object paths.
