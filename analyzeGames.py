from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from io import StringIO
from pathlib import Path

try:
    import chess
    import chess.pgn
    import chess.engine
except ImportError as exc:
    raise SystemExit(
        "python-chess is required. Install it with: "
        f"{sys.executable} -m pip install python-chess"
    ) from exc


DEFAULT_DB = Path(__file__).with_name("chess.db")


def score_cp(score: chess.engine.PovScore, pov: chess.Color) -> int:
    """Return centipawns from pov; represent mate scores at +/-100000."""
    return score.pov(pov).score(mate_score=100_000)


def classify_loss(loss_cp: int) -> str:
    if loss_cp >= 200:
        return "blunder"
    if loss_cp >= 100:
        return "mistake"
    if loss_cp >= 50:
        return "inaccuracy"
    return "good"


def phase(board: chess.Board) -> str:
    material = sum(
        len(board.pieces(piece_type, color)) * value
        for color in chess.COLORS
        for piece_type, value in (
            (chess.QUEEN, 4), (chess.ROOK, 2), (chess.BISHOP, 1), (chess.KNIGHT, 1)
        )
    )
    return "opening" if board.fullmove_number <= 12 else ("endgame" if material <= 6 else "middlegame")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS game_analysis (
            uuid TEXT NOT NULL,
            config_id TEXT NOT NULL,
            engine TEXT NOT NULL,
            depth INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('running', 'complete', 'error')),
            error TEXT,
            analyzed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (uuid, config_id),
            FOREIGN KEY (uuid) REFERENCES games(uuid) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS move_analysis (
            uuid TEXT NOT NULL,
            config_id TEXT NOT NULL,
            ply INTEGER NOT NULL,
            move_number INTEGER NOT NULL,
            color TEXT NOT NULL,
            san TEXT NOT NULL,
            uci TEXT NOT NULL,
            best_move_san TEXT NOT NULL,
            best_move_uci TEXT NOT NULL,
            eval_before_cp INTEGER NOT NULL,
            eval_played_cp INTEGER NOT NULL,
            centipawn_loss INTEGER NOT NULL,
            classification TEXT NOT NULL,
            phase TEXT NOT NULL,
            piece TEXT NOT NULL,
            best_move_is_capture INTEGER NOT NULL,
            best_move_gives_check INTEGER NOT NULL,
            missed_mate INTEGER NOT NULL,
            PRIMARY KEY (uuid, config_id, ply),
            FOREIGN KEY (uuid, config_id) REFERENCES game_analysis(uuid, config_id)
                ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_move_analysis_classification
            ON move_analysis(classification);
        """
    )


def read_pgn(pgn_text: str) -> chess.pgn.Game:
    game = chess.pgn.read_game(StringIO(pgn_text))
    if game is None:
        raise ValueError("No game could be parsed from the stored PGN")
    if game.errors:
        raise ValueError("PGN parse error: " + "; ".join(str(error) for error in game.errors))
    return game


def analyze_game(
    conn: sqlite3.Connection,
    engine: chess.engine.SimpleEngine,
    row: tuple,
    config_id: str,
    engine_name: str,
    depth: int,
    player_color: chess.Color,
) -> None:
    uuid, pgn_text = row
    conn.execute(
        "INSERT OR REPLACE INTO game_analysis(uuid, config_id, engine, depth, status, error) "
        "VALUES (?, ?, ?, ?, 'running', NULL)",
        (uuid, config_id, engine_name, depth),
    )
    conn.execute("DELETE FROM move_analysis WHERE uuid = ? AND config_id = ?", (uuid, config_id))
    conn.commit()

    try:
        game = read_pgn(pgn_text)
        board = game.board()
        for ply, move in enumerate(game.mainline_moves(), start=1):
            if board.turn == player_color:
                mover = board.turn
                san = board.san(move)
                moving_piece = board.piece_at(move.from_square)
                if moving_piece is None:
                    raise ValueError(f"No piece on source square for move {move.uci()}")

                best_info = engine.analyse(board, chess.engine.Limit(depth=depth))
                played_info = engine.analyse(
                    board, chess.engine.Limit(depth=depth), root_moves=[move]
                )
                best_move = best_info.get("pv", [None])[0]
                if best_move is None:
                    raise ValueError(f"Engine returned no principal variation at ply {ply}")

                before_cp = score_cp(best_info["score"], mover)
                played_cp = score_cp(played_info["score"], mover)
                loss_cp = max(0, before_cp - played_cp)
                best_san = board.san(best_move)
                best_is_mate = best_info["score"].pov(mover).mate() is not None

                conn.execute(
                    """INSERT INTO move_analysis VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )""",
                    (
                        uuid, config_id, ply, board.fullmove_number,
                        "white" if mover == chess.WHITE else "black", san, move.uci(),
                        best_san, best_move.uci(), before_cp, played_cp, loss_cp,
                        classify_loss(loss_cp), phase(board), moving_piece.symbol().upper(),
                        int(board.is_capture(best_move)), int(board.gives_check(best_move)),
                        int(best_is_mate and best_move != move),
                    ),
                )
            board.push(move)

        conn.execute(
            "UPDATE game_analysis SET status = 'complete', error = NULL, "
            "analyzed_at = CURRENT_TIMESTAMP WHERE uuid = ? AND config_id = ?",
            (uuid, config_id),
        )
    except Exception as exc:
        conn.execute("DELETE FROM move_analysis WHERE uuid = ? AND config_id = ?", (uuid, config_id))
        conn.execute(
            "UPDATE game_analysis SET status = 'error', error = ?, "
            "analyzed_at = CURRENT_TIMESTAMP WHERE uuid = ? AND config_id = ?",
            (str(exc)[:1000], uuid, config_id),
        )
        print(f"Failed {uuid}: {exc}", file=sys.stderr)
    conn.commit()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite database (default: chess.db)")
    parser.add_argument("--engine", default=os.getenv("STOCKFISH_PATH") or shutil.which("stockfish"),
                        help="Stockfish executable path (or set STOCKFISH_PATH)")
    parser.add_argument("--depth", type=int, default=12, help="Search depth per position (default: 12)")
    parser.add_argument("--limit", type=int, help="Analyze at most this many pending games")
    parser.add_argument("--retry-errors", action="store_true", help="Retry games previously marked as errors")
    args = parser.parse_args()

    if args.depth < 1:
        parser.error("--depth must be at least 1")
    if not args.engine:
        parser.error("Stockfish was not found; pass --engine or set STOCKFISH_PATH")
    if not Path(args.engine).is_file():
        parser.error(f"Stockfish executable does not exist: {args.engine}")

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='games'").fetchone():
            parser.error(f"No games table found in {args.db}")
        ensure_schema(conn)
        with chess.engine.SimpleEngine.popen_uci(args.engine) as engine:
            engine_name = engine.id.get("name", Path(args.engine).name)
            config_json = json.dumps({
                "engine_path": str(Path(args.engine).resolve()),
                "engine_name": engine_name,
                "engine_author": engine.id.get("author", ""),
                "depth": args.depth,
            }, sort_keys=True)
            config_id = hashlib.sha256(config_json.encode()).hexdigest()[:16]
            conditions = "a.uuid IS NULL"
            if args.retry_errors:
                conditions += " OR a.status = 'error'"
            query = (
                "SELECT g.uuid, g.pgn, g.my_color FROM games g "
                "LEFT JOIN game_analysis a ON a.uuid = g.uuid AND a.config_id = ? "
                f"WHERE ({conditions}) ORDER BY g.end_time, g.uuid"
            )
            pending = conn.execute(query, (config_id,)).fetchall()
            if args.limit is not None:
                pending = pending[:max(args.limit, 0)]
            if not pending:
                print("No pending games to analyze.")
                return 0

            for index, (uuid, pgn_text, color) in enumerate(pending, start=1):
                if color not in ("white", "black"):
                    print(f"Skipping {uuid}: invalid my_color {color!r}", file=sys.stderr)
                    continue
                print(f"Analyzing {index}/{len(pending)}: {uuid}")
                analyze_game(conn, engine, (uuid, pgn_text), config_id, engine_name,
                             args.depth, chess.WHITE if color == "white" else chess.BLACK)

        counts = conn.execute(
            "SELECT classification, COUNT(*) FROM move_analysis WHERE config_id = ? "
            "GROUP BY classification ORDER BY classification", (config_id,)
        ).fetchall()
        print("Move classifications:", ", ".join(f"{name}={count}" for name, count in counts) or "none")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
