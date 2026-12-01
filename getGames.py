import requests
import time
from dotenv import load_dotenv
import os
import sqlite3

load_dotenv()

username = os.getenv("CHESS_USERNAME")
email = os.getenv("EMAIL")

url =  f"https://api.chess.com/pub/player/{username}/games/archives"


headers = {
    "User-Agent": f"my-chess-tool/1.0 (username: {username}; contact: {email})"
}

response = requests.get(url, headers=headers)
response.raise_for_status()
archive = response.json()["archives"]


conn = sqlite3.connect("chess.db")
conn.execute("""
    CREATE TABLE IF NOT EXISTS games (
        uuid        TEXT PRIMARY KEY,
        url         TEXT,
        end_time    INTEGER,
        time_class  TEXT,
        time_control TEXT,
        my_color    TEXT,
        my_rating   INTEGER,
        result      TEXT,
        pgn         TEXT
    )
""")

for archiveURL in archive[-3:]:
    res = requests.get(archiveURL, headers=headers)
    res.raise_for_status()
    games = res.json()["games"]
    for g in games:
        if g.get("rules") != "chess":      # skip variants like chess960
            continue
        if g["white"]["username"].lower() == username:
            color, me = "white", g["white"]
        else:
            color, me = "black", g["black"]

        conn.execute(
            "INSERT OR IGNORE INTO games VALUES (?,?,?,?,?,?,?,?,?)",
            (g["uuid"], g["url"], g["end_time"], g["time_class"],
                g["time_control"], color, me["rating"], me["result"], g["pgn"]),
        )
        conn.commit()
        print(f"Stored {len(games)} games from {url}")


conn.close()
 