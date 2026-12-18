import type { Metadata } from "next";
import "./globals.css";
export const metadata: Metadata = { title: "Chess Highlights — лучшие моменты ваших партий", description: "Создавайте короткие шахматные хайлайты из партий Chess.com и PGN." };
export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) { return <html lang="ru"><body>{children}</body></html>; }
