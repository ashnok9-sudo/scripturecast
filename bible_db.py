"""Offline SQLite + FTS5 Bible database engine for ScriptureCast."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

APP_ROOT = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
BUNDLED_DB = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "data" / "bibles.db"
DATA_DIR = APP_ROOT / "data"
DB_PATH = DATA_DIR / "bibles.db"

# Public-domain Bible JSON sources (thiagobodruk/bible format: list of {name, chapters: [[v1, v2...]]})
TRANSLATION_SOURCES = {
    "KJV": "https://raw.githubusercontent.com/thiagobodruk/bible/master/json/en_kjv.json",
    "BBE": "https://raw.githubusercontent.com/thiagobodruk/bible/master/json/en_bbe.json",
}

BOOK_ALIASES = {
    "psalms": "Psalms",
    "psalm": "Psalms",
    "revelations": "Revelation",
    "revelation": "Revelation",
    "song of songs": "Song of Solomon",
    "song of solomon": "Song of Solomon",
    "1st samuel": "1 Samuel",
    "first samuel": "1 Samuel",
    "2nd samuel": "2 Samuel",
    "second samuel": "2 Samuel",
    "1st kings": "1 Kings",
    "first kings": "1 Kings",
    "2nd kings": "2 Kings",
    "second kings": "2 Kings",
    "1st chronicles": "1 Chronicles",
    "first chronicles": "1 Chronicles",
    "2nd chronicles": "2 Chronicles",
    "second chronicles": "2 Chronicles",
    "1st corinthians": "1 Corinthians",
    "first corinthians": "1 Corinthians",
    "2nd corinthians": "2 Corinthians",
    "second corinthians": "2 Corinthians",
    "1st thessalonians": "1 Thessalonians",
    "first thessalonians": "1 Thessalonians",
    "2nd thessalonians": "2 Thessalonians",
    "second thessalonians": "2 Thessalonians",
    "1st timothy": "1 Timothy",
    "first timothy": "1 Timothy",
    "2nd timothy": "2 Timothy",
    "second timothy": "2 Timothy",
    "1st peter": "1 Peter",
    "first peter": "1 Peter",
    "2nd peter": "2 Peter",
    "second peter": "2 Peter",
    "1st john": "1 John",
    "first john": "1 John",
    "2nd john": "2 John",
    "second john": "2 John",
    "3rd john": "3 John",
    "third john": "3 John",
}

CANONICAL_BOOKS = [
    "Genesis", "Exodus", "Leviticus", "Numbers", "Deuteronomy", "Joshua", "Judges", "Ruth",
    "1 Samuel", "2 Samuel", "1 Kings", "2 Kings", "1 Chronicles", "2 Chronicles", "Ezra",
    "Nehemiah", "Esther", "Job", "Psalms", "Proverbs", "Ecclesiastes", "Song of Solomon",
    "Isaiah", "Jeremiah", "Lamentations", "Ezekiel", "Daniel", "Hosea", "Joel", "Amos",
    "Obadiah", "Jonah", "Micah", "Nahum", "Habakkuk", "Zephaniah", "Haggai", "Zechariah",
    "Malachi", "Matthew", "Mark", "Luke", "John", "Acts", "Romans", "1 Corinthians",
    "2 Corinthians", "Galatians", "Ephesians", "Philippians", "Colossians",
    "1 Thessalonians", "2 Thessalonians", "1 Timothy", "2 Timothy", "Titus", "Philemon",
    "Hebrews", "James", "1 Peter", "2 Peter", "1 John", "2 John", "3 John", "Jude",
    "Revelation",
]

SAMPLE_VERSES = [
    ("KJV", "Genesis", 1, 1, "In the beginning God created the heaven and the earth."),
    ("KJV", "Psalms", 23, 1, "The LORD is my shepherd; I shall not want."),
    ("KJV", "John", 3, 16, "For God so loved the world, that he gave his only begotten Son, that whosoever believeth in him should not perish, but have everlasting life."),
    ("KJV", "John", 3, 17, "For God sent not his Son into the world to condemn the world; but that the world through him might be saved."),
    ("KJV", "Romans", 8, 28, "And we know that all things work together for good to them that love God, to them who are the called according to his purpose."),
    ("KJV", "Philippians", 4, 13, "I can do all things through Christ which strengtheneth me."),
]


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not DB_PATH.exists() and BUNDLED_DB.exists() and BUNDLED_DB != DB_PATH:
        shutil.copy2(BUNDLED_DB, DB_PATH)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(download_if_empty: bool = True) -> None:
    """Create tables and import KJV/BBE if the database is empty."""
    conn = _connect()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS verses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                translation TEXT NOT NULL,
                book TEXT NOT NULL,
                chapter INTEGER NOT NULL,
                verse INTEGER NOT NULL,
                text TEXT NOT NULL,
                UNIQUE(translation, book, chapter, verse)
            );
            CREATE INDEX IF NOT EXISTS idx_lookup
                ON verses(translation, book, chapter, verse);
            CREATE VIRTUAL TABLE IF NOT EXISTS verses_fts
                USING fts5(translation, book, chapter, verse, text, content='verses', content_rowid='id');
            """
        )
        conn.commit()

        count = conn.execute("SELECT COUNT(*) FROM verses").fetchone()[0]
        if count == 0 and download_if_empty:
            imported_any = False
            for code, url in TRANSLATION_SOURCES.items():
                try:
                    imported_any = import_from_url(conn, code, url) or imported_any
                except Exception as exc:
                    print(f"[BibleDB] Could not download {code} ({exc}).")
            if not imported_any:
                print("[BibleDB] Seeding built-in sample verses for offline fallback.")
                seed_samples(conn)
    finally:
        conn.close()


def seed_samples(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO verses(translation, book, chapter, verse, text) VALUES (?, ?, ?, ?, ?)",
        SAMPLE_VERSES,
    )
    conn.execute("INSERT INTO verses_fts(verses_fts) VALUES('rebuild')")
    conn.commit()


def import_from_url(conn: sqlite3.Connection, translation: str, url: str) -> bool:
    print(f"[BibleDB] Downloading {translation} Bible...")
    resp = requests.get(url, timeout=20)
    resp.raise_for_status()
    # Strip UTF-8 BOM if present
    raw_text = resp.content.decode("utf-8-sig")
    books_data = json.loads(raw_text)

    rows: List[Tuple[str, str, int, int, str]] = []
    for book_obj in books_data:
        book_name = book_obj.get("name", "").strip()
        if book_name.lower() == "psalm":
            book_name = "Psalms"
        for ch_idx, verses_list in enumerate(book_obj.get("chapters", []), start=1):
            for v_idx, v_text in enumerate(verses_list, start=1):
                rows.append((translation, book_name, ch_idx, v_idx, str(v_text).strip()))

    conn.executemany(
        "INSERT OR IGNORE INTO verses(translation, book, chapter, verse, text) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.execute("INSERT INTO verses_fts(verses_fts) VALUES('rebuild')")
    conn.commit()
    print(f"[BibleDB] Imported {len(rows)} verses for {translation}.")
    return True


def normalize_book_name(raw: str) -> Optional[str]:
    cleaned = re.sub(r"\s+", " ", raw.strip().lower())
    if cleaned in BOOK_ALIASES:
        return BOOK_ALIASES[cleaned]
    for book in CANONICAL_BOOKS:
        if book.lower() == cleaned:
            return book
    # Prefix match (e.g., "Gen" -> "Genesis", "1 Cor" -> "1 Corinthians")
    for book in CANONICAL_BOOKS:
        if book.lower().startswith(cleaned) and len(cleaned) >= 3:
            return book
    return None


def parse_reference(query: str) -> Optional[Tuple[str, int, int, int]]:
    """Parse strings like 'John 3:16', 'Genesis 1 1', or '1 Cor 13:4-7'."""
    q = query.strip()
    match = re.match(
        r"^(?P<book>(?:[1-3]\s+|first\s+|second\s+|third\s+|1st\s+|2nd\s+|3rd\s+)?[a-zA-Z\s]+?)\s+"
        r"(?P<chap>\d{1,3})\s*(?:[:.\s]\s*(?P<v1>\d{1,3})(?:\s*[-–]\s*(?P<v2>\d{1,3}))?)?$",
        q,
        re.IGNORECASE,
    )
    if not match:
        return None
    book = normalize_book_name(match.group("book"))
    if not book:
        return None
    chap = int(match.group("chap"))
    v1 = int(match.group("v1") or 1)
    v2 = int(match.group("v2") or v1)
    if v2 < v1:
        v2 = v1
    return book, chap, v1, v2


def list_translations() -> List[str]:
    conn = _connect()
    try:
        rows = conn.execute("SELECT DISTINCT translation FROM verses ORDER BY translation").fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def get_verse_range(
    book: str,
    chapter: int,
    v1: int,
    v2: int,
    translation: str = "KJV",
    secondary_translation: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT verse, text FROM verses
            WHERE translation = ? AND book = ? AND chapter = ? AND verse BETWEEN ? AND ?
            ORDER BY verse
            """,
            (translation, book, chapter, v1, v2),
        ).fetchall()
        if not rows:
            return None

        primary_text = " ".join(r["text"] for r in rows)
        secondary_text = None
        if secondary_translation and secondary_translation != "NONE":
            sec_rows = conn.execute(
                """
                SELECT verse, text FROM verses
                WHERE translation = ? AND book = ? AND chapter = ? AND verse BETWEEN ? AND ?
                ORDER BY verse
                """,
                (secondary_translation, book, chapter, v1, v2),
            ).fetchall()
            if sec_rows:
                secondary_text = " ".join(r["text"] for r in sec_rows)

        ref_label = f"{book} {chapter}:{v1}" if v1 == v2 else f"{book} {chapter}:{v1}-{v2}"
        return {
            "reference": ref_label,
            "book": book,
            "chapter": chapter,
            "verse_start": v1,
            "verse_end": v2,
            "translation": translation,
            "text": primary_text,
            "secondary_translation": secondary_translation if secondary_text else None,
            "secondary_text": secondary_text,
        }
    finally:
        conn.close()


def get_chapter(book: str, chapter: int, translation: str = "KJV") -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT verse, text FROM verses
            WHERE translation = ? AND book = ? AND chapter = ?
            ORDER BY verse
            """,
            (translation, book, chapter),
        ).fetchall()
        return [{"verse": r["verse"], "text": r["text"]} for r in rows]
    finally:
        conn.close()


def search_text(query: str, translation: str = "KJV", limit: int = 10) -> List[Dict[str, Any]]:
    """Full-text keyword/quote search using SQLite FTS5."""
    cleaned = re.sub(r"[^\w\s]", " ", query).strip()
    if len(cleaned) < 3:
        return []
    tokens = [t for t in cleaned.split() if len(t) >= 2]
    if not tokens:
        return []
    fts_query = " AND ".join(f'"{t}"' for t in tokens[:8])

    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT v.book, v.chapter, v.verse, v.text
            FROM verses_fts f
            JOIN verses v ON v.id = f.rowid
            WHERE verses_fts MATCH ? AND v.translation = ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_query, translation, limit),
        ).fetchall()
        return [
            {
                "reference": f"{r['book']} {r['chapter']}:{r['verse']}",
                "book": r["book"],
                "chapter": r["chapter"],
                "verse": r["verse"],
                "text": r["text"],
            }
            for r in rows
        ]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


_STOP_WORDS = {
    "the", "and", "that", "for", "with", "this", "from", "they", "have", "will",
    "what", "when", "where", "which", "who", "whom", "whose", "into", "unto",
    "upon", "said", "says", "say", "shall", "should", "would", "could", "there",
    "their", "them", "then", "than", "these", "those", "your", "ours", "about",
    "because", "been", "being", "were", "are", "was", "not", "but", "you", "all",
    "can", "let", "him", "her", "his", "she", "our", "out", "now", "just", "like",
    "know", "bible", "scripture", "verse", "says", "word", "amen", "hallelujah",
}


def find_best_quote_match(
    spoken_text: str, translation: str = "KJV"
) -> Optional[Tuple[str, int, int, int]]:
    """Find a high-confidence Bible verse match for a spoken quote or paraphrase."""
    words = [
        w for w in re.findall(r"[a-z]{3,}", spoken_text.lower())
        if w not in _STOP_WORDS
    ]
    unique_words = list(dict.fromkeys(words))
    if len(unique_words) < 4:
        return None

    fts_query = " OR ".join(f'"{w}"' for w in unique_words[:12])
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT v.book, v.chapter, v.verse, v.text
            FROM verses_fts f
            JOIN verses v ON v.id = f.rowid
            WHERE verses_fts MATCH ? AND v.translation = ?
            ORDER BY rank
            LIMIT 15
            """,
            (fts_query, translation),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()

    spoken_set = set(unique_words)
    best_match = None
    best_score = 0.0

    for r in rows:
        verse_words = {
            w for w in re.findall(r"[a-z]{3,}", r["text"].lower())
            if w not in _STOP_WORDS
        }
        if not verse_words:
            continue
        overlap = len(spoken_set & verse_words)
        if overlap < 4:
            continue
        spoken_cov = overlap / len(spoken_set)
        verse_cov = overlap / len(verse_words)
        score = max(spoken_cov, (spoken_cov + verse_cov) / 2.0)
        if score >= 0.55 and score > best_score:
            best_score = score
            best_match = (r["book"], int(r["chapter"]), int(r["verse"]), int(r["verse"]))

    return best_match
