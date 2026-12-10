#!/usr/bin/env python3
"""Entity Bucket, bucket probabilities and Drug Mentions for social posts, in batches.

    python entity_pipeline.py posts.csv --health-check     # check keys, API, input and output, then exit
    python entity_pipeline.py posts.csv                    # asks which batch to run
    python entity_pipeline.py posts.csv --batch 2          # no menu
    python entity_pipeline.py output/errors_0_5000.csv     # re-run failed posts after fixing them
    python entity_pipeline.py posts.csv --dry-run          # fake answers, no API calls

Input: .csv .tsv .json .jsonl or .xlsx. Output, in output/:
    results_<start>_<end>.csv          classified posts
    errors_<start>_<end>.csv           failed posts, same columns as the input
    errors_<start>_<end>_reasons.csv   why each one failed
Every answer is saved at once; running the same command again continues where it stopped.

Entity Bucket   one Gemini Decisions API call per post (3 yes/no checks, combined in code)
Drug Mentions   text matching, in drug_mentions.py

Needs: pip install pandas openpyxl tqdm tzdata, and a .env file with GEMINI_API_KEY_1=, GEMINI_API_KEY_2= ...
Exit code: 0 all posts done, 1 some failed or missing, 2 bad input or setup.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import http.client
import io
import json
import os
import queue
import random
import re
import shutil
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import pandas as pd
    from tqdm import tqdm

    from drug_mentions import drug_mentions
except ModuleNotFoundError as e:
    sys.exit(f"Error: '{e.name}' is missing. Packages: pip install pandas openpyxl tqdm tzdata. "
             f"Files needed in this folder: drug_mentions.py and Entity_Classification_MS.py")

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "output"

API_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
MODEL = "gemini-decision-1"
MAX_INPUT_CHARS = 100_000       # safety cap only; the model accepts about 262,000 tokens
SINGLE_BATCH_ROWS = 5_000       # files up to this size run whole, without the menu
SAVE_EVERY_ROWS, SAVE_EVERY_SECONDS = 50, 15
MAX_FAILURES_IN_A_ROW = 10
PING_TOKENS = 1_200             # tokens in one health-check request

# =============================================================================
# USE CASE - edit this block for another drug or disease
# =============================================================================
SOURCE = "Twitter/X post"
DRUG = "Ocrevus"
DISEASE, ABBR = "multiple sclerosis", "MS"
DRUG_NAMES = ("Ocrevus, ocrelizumab, Ocrevus Zunovo, Zunovo, OCR (when it clearly means the drug), "
              "a misspelling such as Ocrevis or Ocravus, an ocrelizumab biosimilar, or the letter O "
              "where investors clearly use it for the drug ('O to B switchers', 'B vs O')")
NOT_THE_DRUG = ("only its maker (Roche, Genentech or a stock ticker), its drug class (anti-CD20, B-cell "
                "therapy), a trial name (OPERA), or fenebrutinib")
COMPETITORS = (
    "Kesimpta (ofatumumab), Briumvi (ublituximab), Tysabri (natalizumab, Tyruko), Rituxan (rituximab, "
    "MabThera, Truxima, Ruxience, Riabni), Mavenclad (cladribine), Tecfidera (dimethyl fumarate), "
    "Vumerity (diroximel fumarate), Bafiertam (monomethyl fumarate), Gilenya (fingolimod, Tascenso), "
    "Mayzent (siponimod), Zeposia (ozanimod), Ponvory (ponesimod), Aubagio (teriflunomide), Lemtrada "
    "(alemtuzumab), Copaxone (glatiramer acetate, Glatopa), Avonex, Rebif, Plegridy, Betaseron, "
    "Extavia, interferon beta")
PIPELINE = "tolebrutinib, fenebrutinib, remibrutinib, frexalimab, foralumab, vidofludimus, CAR-T"
SYMPTOM_DRUGS = "dalfampridine, baclofen, cannabis"
OTHER_USES = "cancer, leukaemia, lymphoma, myasthenia gravis, Crohn's disease"
TICKERS = "$TGTX, $NVS, Biogen"
SIGNALS = (f"the words {DISEASE}, {ABBR} meaning the disease, RRMS, PPMS or SPMS meaning a type of it, an "
           f"{ABBR} hashtag, organisation or event, its symptoms, treatment or research, or a person who "
           f"has it")
LOOKALIKES = ("Microsoft (MS Teams, MS Office), Mississippi, a Master of Science, the title Ms., "
              "milliseconds, mass spectrometry, MS Dhoni, MS-13, a school or racetrack called RRMS, SPMS "
              "or PPMS, PPMS lab software, or SPM lipids")

# =============================================================================
# QUESTIONS
# Each asks one thing, is phrased positively, and states what counts as yes and as no. Questions are
# scored independently, so the three answers never influence each other. The five buckets are made
# mutually exclusive in code, by score_buckets().
# =============================================================================
MENTION = ("A brand name, generic name, misspelling, hashtag or cashtag counts, even if it appears only "
           "once, in a long list, or in a stock or earnings post.")


def yes_no(question: str, yes: str, no: str) -> dict:
    return {"type": "noul", "instructions": question,
            "criteria": {"true_description": yes, "false_description": no}}


QUESTIONS = {
    "names_focus_drug": yes_no(
        f"Does this {SOURCE} name the {DISEASE} drug {DRUG}? {MENTION}",
        f"The post contains a name for {DRUG}: {DRUG_NAMES}.",
        f"The post contains no name for {DRUG}. It may mention {NOT_THE_DRUG}."),
    "names_approved_competitor": yes_no(
        f"Does this {SOURCE} name at least one established {DISEASE} ({ABBR}) drug other than {DRUG} "
        f"({DRUG_NAMES})? Established {ABBR} drugs: {COMPETITORS}. {MENTION} A drug named only as the "
        f"comparator in a trial also counts.",
        f"The post names at least one drug from that list, and does not use it only for another "
        f"disease. {DRUG} may be named as well.",
        f"The post names no drug from that list, or uses it only for another disease ({OTHER_USES}). It "
        f"may name {DRUG}, an experimental drug ({PIPELINE}), a symptom treatment ({SYMPTOM_DRUGS}), or "
        f"only a company or ticker ({TICKERS})."),
    "about_disease": yes_no(
        f"Does the text of this {SOURCE} refer to the disease {DISEASE} ({ABBR})? It counts when the post "
        f"says something about the disease, its treatment, or a person living with it, even if that is "
        f"not the main subject. A hashtag such as #{DISEASE.title().replace(' ', '')}, or a short remark such as "
        f"'{ABBR} is terrible', is enough.",
        f"The post refers to {DISEASE}, shown by {SIGNALS}.",
        f"The post has no link to {DISEASE}, uses it only as a joke or comparison, or uses the letters "
        f"for something else: {LOOKALIKES}."),
}
VERSION = hashlib.sha256(json.dumps([MODEL, SOURCE, QUESTIONS], sort_keys=True).encode()).hexdigest()[:12]


BOTH, FOCUS, COMP = f"{DRUG} vs. Competitor", f"{DRUG} Only", "Competitor Only"
GENERAL, NOISE = f"General {ABBR} (No Drug)", "Noise / Others"
BUCKETS = [FOCUS, BOTH, COMP, GENERAL, NOISE]
CHECKS = ["names_focus_drug", "names_approved_competitor", "about_disease"]


def prob_column(bucket: str) -> str:
    return "prob_" + re.sub(r"[^a-z0-9]+", "_", bucket.lower()).strip("_")


OUTPUT_COLUMNS = ["post_id", "post_content", "entity_bucket", "drugs_mentioned"] + \
                 [prob_column(b) for b in BUCKETS]


def score_buckets(answers: dict) -> tuple[str, dict[str, float]]:
    """Three yes/no probabilities -> (bucket, probability of each bucket, summing to 1)."""
    f, c, d = (answers[k] for k in CHECKS)
    probs = {FOCUS: f * (1 - c), BOTH: f * c, COMP: (1 - f) * c,
             GENERAL: (1 - f) * (1 - c) * d, NOISE: (1 - f) * (1 - c) * (1 - d)}
    if f > 0.5:
        return (BOTH if c > 0.5 else FOCUS), probs
    if c > 0.5:
        return COMP, probs
    return (GENERAL if d > 0.5 else NOISE), probs


# =============================================================================
# INPUT
# =============================================================================
class SetupError(Exception):
    """Bad input file or setup; the message is shown to the user."""


TEXT_COLUMNS = ["message", "post_content", "post content", "cleaned post content", "text", "full_text",
                "content", "post", "tweet", "body"]
ID_COLUMNS = ["post_id", "post id", "postid", "tweet_id", "id"]


@dataclass
class Dataset:
    """The input file, every value as text. `rows` keep the original columns for the error file."""
    columns: list[str]
    rows: list[list[str]]
    text_at: int
    id_at: int | None

    def text(self, i: int) -> str:
        return self.rows[i][self.text_at]

    def post_id(self, i: int) -> str:
        value = self.rows[i][self.id_at].strip() if self.id_at is not None else ""
        return value or f"row {i + 1}"


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return path.read_text(encoding="cp1252", errors="replace")


def _read_json(path: Path) -> list[dict]:
    text = _read_text(path)
    if path.suffix.lower() in (".jsonl", ".ndjson"):
        records = []
        for n, line in enumerate(text.split("\n"), start=1):
            if line.strip():
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError as e:
                    raise SetupError(f"{path.name}, line {n}: not valid JSON ({e.msg}).") from None
    else:
        try:
            records = json.loads(text)
        except json.JSONDecodeError as e:
            raise SetupError(f"{path.name}, line {e.lineno}: not valid JSON ({e.msg}).") from None
        if isinstance(records, dict):                    # {"posts": [...]} style wrapper
            lists = [v for v in records.values() if isinstance(v, list)]
            records = lists[0] if len(lists) == 1 else [records]
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise SetupError(f"{path.name}: expected a list of objects, one per post.")
    return records


def _find_column(columns: list[str], asked: str | None, known: list[str]) -> int | None:
    lower = [c.strip().lower() for c in columns]
    for name in [asked.strip().lower()] if asked else known:
        if name in lower:
            return lower.index(name)
    if asked:
        raise SetupError(f"No column '{asked}'. Columns: {', '.join(columns)}")
    return None


def _as_text(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    return json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)


def load_input(path: Path, text_col: str | None = None, id_col: str | None = None,
               sheet: str | int = 0) -> Dataset:
    if not path.is_file():
        raise SetupError(f"Input file not found: {path}")
    kind = path.suffix.lower()
    try:
        if kind in (".csv", ".tsv"):
            df = pd.read_csv(io.StringIO(_read_text(path)), sep="\t" if kind == ".tsv" else ",",
                             dtype=str, keep_default_na=False, index_col=False)
        elif kind in (".xlsx", ".xlsm"):
            df = pd.read_excel(path, sheet_name=sheet, dtype=str, keep_default_na=False)
        elif kind in (".json", ".jsonl", ".ndjson"):
            df = pd.DataFrame(_read_json(path), dtype=object)
        else:
            raise SetupError(f"Unsupported file type '{kind}'. Use .csv, .tsv, .json, .jsonl or .xlsx.")
    except SetupError:
        raise
    except PermissionError:
        raise SetupError(f"Cannot open {path.name}. Close it in Excel and try again.") from None
    except Exception as e:                               # pandas/openpyxl raise many types
        raise SetupError(f"Cannot read {path.name}: {e}") from None
    if df.empty:
        raise SetupError(f"{path.name} has no rows.")
    columns = [str(c) for c in df.columns]
    text_at = _find_column(columns, text_col, TEXT_COLUMNS)
    if text_at is None:
        raise SetupError(f"Cannot tell which column holds the post text. Use --text-col NAME. "
                         f"Columns: {', '.join(columns)}")
    rows = [[_as_text(v) for v in row] for row in df.itertuples(index=False, name=None)]
    return Dataset(columns, rows, text_at, _find_column(columns, id_col, ID_COLUMNS))


_URL_RE = re.compile(r"https?://\S+|\b(?:t\.co|x\.com|pic\.x\.com|pic\.twitter\.com|bit\.ly)/\S*")


def clean(text: str) -> str:
    """Text sent to the API: URLs removed, spaces tidied. @handles stay: they can be the only MS link."""
    return re.sub(r"\s+", " ", _URL_RE.sub(" ", text)).strip()[:MAX_INPUT_CHARS]


# =============================================================================
# BATCHES
# =============================================================================
RETRY_FILE_RE = re.compile(r"errors_(\d+)_(\d+)(?:_retry(\d+))?$")


def batch_ranges(total: int, parts: int) -> list[tuple[int, int]]:
    size = -(-total // parts)
    return [(s, min(s + size, total)) for s in range(0, total, size)]


def choose_batch(ranges: list[tuple[int, int]], asked: int | None) -> tuple[int, int]:
    if asked is not None:
        if not 1 <= asked <= len(ranges):
            raise SetupError(f"--batch must be 1 to {len(ranges)}.")
        return ranges[asked - 1]
    print("\nWhich batch do you want to run?")
    for n, (start, end) in enumerate(ranges, start=1):
        print(f"  {n}: rows {start}–{end}")
    while True:
        try:
            answer = input(f"Enter 1 to {len(ranges)}: ").strip()
        except EOFError:
            raise SetupError("No batch chosen. Add --batch N to run without the menu.") from None
        if answer.isdecimal() and 1 <= int(answer) <= len(ranges):
            return ranges[int(answer) - 1]
        print(f"Please type a number from 1 to {len(ranges)}.")


def batch_name(path: Path, start: int, end: int) -> str:
    """'0_5000', or '0_5000_retry1' when the input is the error file of an earlier run."""
    m = RETRY_FILE_RE.search(path.stem)
    if m:
        return f"{m.group(1)}_{m.group(2)}_retry{int(m.group(3) or 0) + 1}"
    return f"{start}_{end}"


# =============================================================================
# SAVED STATE (shared by every terminal on this computer)
# =============================================================================
class StopRun(Exception):
    """Nothing more can be done in this run (no usable key left, Ctrl+C)."""


class Store:
    """SQLite file with finished answers and each key's usage. Every answer is saved at once."""

    def __init__(self, path: Path | str):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, timeout=60, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS answers(id TEXT PRIMARY KEY, result TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS files(name TEXT PRIMARY KEY, source TEXT, sha TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS keys(id TEXT PRIMARY KEY, day TEXT, used INTEGER, "
                        "next_start REAL, hold_until REAL, slowdown REAL)")

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    @staticmethod
    def _id(text: str) -> str:
        return hashlib.sha256(f"{VERSION}\n{text}".encode("utf-8", "replace")).hexdigest()

    def get(self, text: str) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT result FROM answers WHERE id=?", (self._id(text),)).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, text: str, result: dict) -> None:
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO answers VALUES(?,?)", (self._id(text), json.dumps(result)))

    def close(self) -> None:
        with self.lock:
            self.db.close()


@contextmanager
def only_one_run(path: Path):
    """Stop two terminals from running the same batch. The lock ends with the process."""
    with path.open("a+") as f:
        try:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SetupError("Another terminal is already running this batch.") from None
        yield


# =============================================================================
# API KEYS AND RATE LIMITS
# =============================================================================
def pacific_date() -> str:
    """Google's daily quota resets at midnight Pacific time."""
    try:
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
    except Exception:                                    # no time zone data installed
        now = datetime.now(timezone.utc) - timedelta(hours=8)
    return now.strftime("%Y-%m-%d")


class KeyPool:
    """Hands out API keys evenly. Each key has its own requests/min, tokens/min and requests/day.

    Requests on a key are evenly spaced. A 429 pauses that key only and slows it down; each success
    speeds it up a little. Usage lives in the Store, so several terminals share keys safely.
    """

    def __init__(self, keys: dict[str, str] | list[str], store: Store, rpm: int, tpm: int, rpd: int, stop: threading.Event):
        self.names = list(keys.values()) if isinstance(keys, dict) else [f"key {n + 1}" for n in range(len(keys))]
        self.keys, self.store, self.stop = list(keys), store, stop
        self.rpm, self.tpm, self.rpd = rpm, tpm, rpd
        self.ids = [hashlib.sha256(k.encode()).hexdigest()[:16] for k in keys]
        self.holds = [0.0] * len(keys)
        self.rejected: dict[int, str] = {}
        with store.transaction() as db:
            for key_id in self.ids:
                db.execute("INSERT OR IGNORE INTO keys VALUES(?,?,0,0,0,1)", (key_id, pacific_date()))
                db.execute("UPDATE keys SET day=?, used=0 WHERE id=? AND day<>?",
                           (pacific_date(), key_id, pacific_date()))

    def left(self, n: int) -> int:
        """Requests this key has left today, by our own count (Google does not report it)."""
        with self.store.lock:
            used = self.store.db.execute("SELECT used FROM keys WHERE id=?", (self.ids[n],)).fetchone()[0]
        return max(0, self.rpd - used)

    def left_today(self) -> int:
        return sum(self.left(n) for n in range(len(self.keys)) if n not in self.rejected)

    def count_ping(self, n: int) -> None:
        with self.store.transaction() as db:
            db.execute("UPDATE keys SET used=used+1, next_start=MAX(next_start, ?)+? WHERE id=?",
                       (time.time(), max(60 / self.rpm, PING_TOKENS * 60 / self.tpm), self.ids[n]))

    def _book(self, tokens: int, avoid: int | None) -> tuple[int, float]:
        today, now = pacific_date(), time.time()
        with self.store.transaction() as db:
            choices = []
            for n, key_id in enumerate(self.ids):
                if n in self.rejected:
                    continue
                day, used, next_start, hold, slow = db.execute(
                    "SELECT day, used, next_start, hold_until, slowdown FROM keys WHERE id=?",
                    (key_id,)).fetchone()
                used = used if day == today else 0
                if used >= self.rpd:
                    continue
                if next_start > now + 600:               # the computer's clock was moved back
                    next_start = hold = 0
                start = max(now, next_start, hold)
                choices.append((start + (5 if n == avoid else 0), used, n, start, slow))
            if not choices:
                if len(self.rejected) == len(self.keys):
                    raise StopRun("every API key was rejected: " + "; ".join(
                        f"{self.names[n]}: {why}" for n, why in self.rejected.items()))
                raise StopRun("every API key has used its daily limit (resets at midnight Pacific time)")
            _, used, n, start, slow = min(choices)
            step = slow * max(60 / self.rpm, tokens * 60 / self.tpm)
            db.execute("UPDATE keys SET day=?, used=?, next_start=? WHERE id=?",
                       (today, used + 1, start + step, self.ids[n]))
        return n, start

    def acquire(self, tokens: int, avoid: int | None = None) -> int:
        """Wait for a free slot and return the key's number."""
        n, start = self._book(tokens, avoid)
        while not self.stop.is_set():
            if n in self.rejected or start < self.holds[n]:    # the key was paused while we waited
                n, start = self._book(tokens, avoid)
            wait = start - time.time()
            if wait <= 0:
                return n
            self.stop.wait(min(wait, 1))
        raise StopRun("stopped")

    def settle(self, n: int, estimated: int, actual: int) -> None:
        with self.store.transaction() as db:
            db.execute("UPDATE keys SET next_start=next_start+?, slowdown=MAX(1, slowdown*0.98) WHERE id=?",
                       ((actual - estimated) * 60 / self.tpm, self.ids[n]))

    def pause(self, n: int, seconds: float) -> None:
        now = time.time()
        with self.store.transaction() as db:
            hold = db.execute("SELECT hold_until FROM keys WHERE id=?", (self.ids[n],)).fetchone()[0]
            if now >= hold:                              # several 429s at once count as one
                db.execute("UPDATE keys SET slowdown=MIN(4, slowdown*1.5), next_start=? WHERE id=?",
                           (now + seconds, self.ids[n]))
            self.holds[n] = max(hold, now + seconds)
            db.execute("UPDATE keys SET hold_until=? WHERE id=?", (self.holds[n], self.ids[n]))

    def finish_for_today(self, n: int) -> None:
        with self.store.transaction() as db:
            db.execute("UPDATE keys SET day=?, used=1000000000 WHERE id=?", (pacific_date(), self.ids[n]))

    def reject(self, n: int, why: str) -> None:
        if n not in self.rejected:
            self.rejected[n] = why
            tqdm.write(f"{self.names[n]} was rejected and will not be used: {why}")


def backoff(attempt: int, floor: float = 0.0) -> float:
    """Exponential backoff with jitter: 1-2 s, 2-4 s, 4-8 s ... up to 60 s; never below `floor`."""
    base = min(60.0, 2.0 ** (attempt + 1))
    return floor + random.uniform(0, 1) if floor else random.uniform(base / 2, base)


def server_wait(headers, detail: str) -> float:
    """Seconds the server asked us to wait (Retry-After header or retryDelay in the body), else 0."""
    value = (headers.get("Retry-After") or "").strip() if headers else ""
    seconds = 0.0
    if re.fullmatch(r"\d+(\.\d+)?", value):
        seconds = float(value)
    elif value:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            pass
    if not seconds:
        m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"|retry in (\d+(?:\.\d+)?)\s*s', detail, re.I)
        if m:
            seconds = float(m.group(1) or m.group(2))
    return min(max(seconds, 0.0), 120.0)


# =============================================================================
# API CLIENT
# =============================================================================
BLOCK_CODES = {"prohibited_content", "safety", "blocklist", "image_safety", "content_blocked"}
NETWORK_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException)
BAD_RESPONSE = (ValueError, KeyError, TypeError, AttributeError)


def fetch(request: urllib.request.Request, timeout: float) -> bytes:
    """Read a response. `timeout` limits each network wait, and the whole download as well."""
    deadline, parts = time.monotonic() + timeout, []
    with urllib.request.urlopen(request, timeout=timeout) as response:
        while chunk := response.read1(65_536):
            parts.append(chunk)
            if time.monotonic() > deadline:
                raise TimeoutError(f"no complete answer after {timeout:g} s")
    return b"".join(parts)


DAILY_RE = re.compile(r"per[ _]?day", re.I)


def read_error(e: urllib.error.HTTPError) -> tuple[str, str, str]:
    """-> (error code, short message, full text)"""
    try:
        detail = e.read().decode("utf-8", "replace")
    except NETWORK_ERRORS:
        detail = ""
    try:
        error = json.loads(detail)["error"]
        return str(error.get("code") or "").lower(), f"HTTP {e.code}: {str(error.get('message'))[:300]}", detail
    except BAD_RESPONSE:
        return "", f"HTTP {e.code}: {detail[:300]}", detail


def key_is_bad(status: int, message: str) -> bool:
    return status in (401, 402, 403) or (status == 400 and "api key" in message.lower())


def api_request(text: str, key: str) -> urllib.request.Request:
    body = json.dumps({"model": MODEL, "input": f"{SOURCE}:\n{text}", "questions": QUESTIONS}).encode()
    return urllib.request.Request(API_URL, data=body, method="POST", headers={
        "x-goog-api-key": key, "Content-Type": "application/json"})


class DecisionsClient:
    def __init__(self, pool: KeyPool, retries: int, timeout: float):
        self.pool, self.retries, self.timeout = pool, retries, timeout
        self.overhead = len(json.dumps(QUESTIONS)) // 4  # tokens used by the questions; refined below

    @staticmethod
    def _result(data: dict) -> dict:
        """Validate a 200 response -> {'answers': {...}, 'tokens': n} or {'blocked': reason}."""
        feedback = data.get("prompt_feedback") or {}
        if feedback.get("block_reason"):
            return {"blocked": str(feedback["block_reason"])}
        answers = {k: float(data["answers"][k]["noul"]) for k in QUESTIONS}
        if not all(0 <= v <= 1 for v in answers.values()):
            raise ValueError("probability out of range")
        return {"answers": answers, "tokens": int((data.get("usage") or {}).get("total_input_tokens") or 0)}

    def decide(self, text: str) -> dict:
        """-> {'answers', 'tokens'} | {'blocked'} | {'error'}. Raises StopRun if the run must end."""
        input_tokens = len(text.encode("utf-8", "replace")) // 4
        failures, key = 0, None
        while True:
            estimate = input_tokens + self.overhead
            key = self.pool.acquire(estimate, avoid=key)
            request = api_request(text, self.pool.keys[key])
            rate_limited, wait = False, 0.0
            try:
                result = self._result(json.loads(fetch(request, self.timeout)))
                if result.get("tokens"):
                    self.pool.settle(key, estimate, result["tokens"])
                    self.overhead += (result["tokens"] - estimate) // 5
                return result
            except urllib.error.HTTPError as e:
                code, last, detail = read_error(e)
                if code in BLOCK_CODES:
                    return {"blocked": code}
                if key_is_bad(e.code, last):
                    self.pool.reject(key, last)          # try the next key; does not use up a retry
                    continue
                if e.code == 429 and DAILY_RE.search(detail):
                    self.pool.finish_for_today(key)
                    continue
                if e.code == 404:
                    raise StopRun(last) from None        # wrong model or address: every post would fail
                if e.code == 429:
                    rate_limited = True
                elif e.code != 408 and e.code < 500:
                    return {"error": last}               # a bad request fails the same way every time
                wait = server_wait(e.headers, detail)
            except NETWORK_ERRORS as e:
                last = f"network: {getattr(e, 'reason', None) or e or type(e).__name__}"
            except BAD_RESPONSE as e:
                last = f"unexpected response: {e!r}"
            pause = backoff(failures, wait)
            failures += 1
            if rate_limited:
                self.pool.pause(key, pause)              # other keys carry on
            if failures > self.retries:
                return {"error": f"failed after {self.retries} retries. {last}"}
            if not rate_limited and self.pool.stop.wait(pause):
                raise StopRun("stopped")


class FakeClient:
    """--dry-run: repeatable random answers."""

    def decide(self, text: str) -> dict:
        rnd = random.Random(text)
        return {"answers": {k: rnd.uniform(0.01, 0.99) for k in QUESTIONS}, "tokens": 0}


# =============================================================================
# OUTPUT FILES
# =============================================================================
def write_csv(path: Path, header: list[str], rows: list[list], final: bool) -> Path:
    """Write a CSV in one step, so a crash never leaves half a file. Returns the path used.

    If the file is open in Excel, the final save goes to a new name instead.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8-sig", errors="replace", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)
    try:
        os.replace(temp, path)
    except PermissionError:
        if not final:
            raise
        path = path.with_name(f"{path.stem}_{datetime.now():%Y%m%d_%H%M%S}.csv")
        os.replace(temp, path)
    return path


class BatchOutput:
    """Collects finished rows and writes results_<batch>.csv and errors_<batch>.csv."""

    def __init__(self, folder: Path, name: str, data: Dataset, store: Store, source: str):
        self.data, self.store, self.source = data, store, source
        self.results_path, self.errors_path = folder / f"results_{name}.csv", folder / f"errors_{name}.csv"
        self.reasons_path = folder / f"errors_{name}_reasons.csv"
        self.results: dict[int, list] = {}
        self.errors: dict[int, str] = {}
        self.saved_at = time.monotonic()
        self.saved_rows = 0
        for path in (self.results_path, self.errors_path):
            self._keep_if_not_ours(path)
        if not self.results_path.exists():               # create it with its headers before the first row
            self._write(self.results_path, OUTPUT_COLUMNS, [], final=True)

    def _keep_if_not_ours(self, path: Path) -> None:
        """Rename a file from another input, or one edited by hand, instead of overwriting it."""
        if path.exists():
            with self.store.lock:
                row = self.store.db.execute("SELECT source, sha FROM files WHERE name=?",
                                            (path.name,)).fetchone()
            if row != (self.source, hashlib.sha256(path.read_bytes()).hexdigest()):
                kept = path.with_name(f"{path.stem}_old_{datetime.now():%Y%m%d_%H%M%S}.csv")
                try:
                    path.rename(kept)
                except PermissionError:
                    raise SetupError(f"Close {path.name} in Excel and try again.") from None
                print(f"Kept your earlier {path.name} as {kept.name}")

    def add(self, i: int, result: dict) -> None:
        if "answers" in result:
            bucket, probs = score_buckets(result["answers"])
            raw = self.data.text(i)
            self.results[i] = [self.data.post_id(i), raw, bucket, drug_mentions(raw)] + \
                              [round(probs[b], 4) for b in BUCKETS]
        elif "blocked" in result:
            self.errors[i] = f"blocked by Google's content filter ({result['blocked']})"
        else:
            self.errors[i] = result["error"]

    def _write(self, path: Path, header: list[str], rows: list[list], final: bool,
               remember: bool = True) -> Path:
        used = write_csv(path, header, rows, final)
        if remember:
            with self.store.transaction() as db:
                db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?)",
                           (used.name, self.source, hashlib.sha256(used.read_bytes()).hexdigest()))
        return used

    def save(self, final: bool = True) -> Path:
        path = self._write(self.results_path, OUTPUT_COLUMNS,
                           [self.results[i] for i in sorted(self.results)], final)
        if self.errors:
            order = sorted(self.errors)
            self._write(self.errors_path, self.data.columns, [self.data.rows[i] for i in order], final)
            self._write(self.reasons_path, ["input_row", "post_id", "reason"],
                        [[i + 1, self.data.post_id(i), self.errors[i]] for i in order], final, remember=False)
        else:
            self.errors_path.unlink(missing_ok=True)     # ours and unedited: checked at the start
            self.reasons_path.unlink(missing_ok=True)
        self.saved_at, self.saved_rows = time.monotonic(), len(self.results) + len(self.errors)
        return path

    def save_if_due(self) -> None:
        finished = len(self.results) + len(self.errors)
        if finished - self.saved_rows >= SAVE_EVERY_ROWS or (
                finished > self.saved_rows and time.monotonic() - self.saved_at >= SAVE_EVERY_SECONDS):
            try:
                self.save(final=False)
            except OSError as e:                         # open in Excel, disk full ... answers stay safe
                self.saved_at, self.saved_rows = time.monotonic(), finished
                tqdm.write(f"Could not update the output files yet ({e}).")


# =============================================================================
# RUN ONE BATCH
# =============================================================================
def run_batch(indices: list[int], data: Dataset, client, store: Store, out: BatchOutput,
              workers: int, stop: threading.Event) -> str:
    """Classify the rows. Returns why the run stopped early, or ''."""
    waiting: dict[str, list[int]] = {}                   # text -> rows with that text
    done: queue.Queue = queue.Queue()
    reason, failed_in_a_row = "", 0
    pool = ThreadPoolExecutor(max_workers=workers)

    def work(text: str) -> None:
        try:
            result = client.decide(text)
            if "error" not in result:
                store.save(text, result)                 # on disk before anything else happens
            done.put((text, result))
        except StopRun as e:
            done.put((text, e))
        except Exception as e:                           # never lose a row silently
            done.put((text, {"error": f"unexpected: {e!r}"}))

    try:
        with tqdm(total=len(indices), desc="Posts", unit="post", dynamic_ncols=True, smoothing=0.05) as bar:
            def finish(rows: list[int], result: dict) -> None:
                for i in rows:
                    out.add(i, result)
                bar.update(len(rows))
                bar.set_postfix(errors=len(out.errors), refresh=False)
                out.save_if_due()

            for i in indices:                            # rows that need no API call
                raw, text = data.text(i), clean(data.text(i))
                if not raw.strip():
                    finish([i], {"error": "empty post"})
                elif not text:                           # only a link
                    finish([i], {"answers": dict.fromkeys(CHECKS, 0.0)})
                elif (saved := store.get(text)) is not None:
                    finish([i], saved)
                else:
                    waiting.setdefault(text, []).append(i)
            bar.initial, bar.start_t = bar.n, bar._time()       # speed and ETA count new posts only

            for text in waiting:
                pool.submit(work, text)
            for _ in range(len(waiting)):
                while True:                              # short waits keep Ctrl+C working on Windows
                    try:
                        text, result = done.get(timeout=0.5)
                        break
                    except queue.Empty:
                        bar.refresh()
                if isinstance(result, StopRun):
                    reason = str(result)
                    break
                finish(waiting[text], result)
                failed_in_a_row = failed_in_a_row + 1 if "error" in result else 0
                if failed_in_a_row >= MAX_FAILURES_IN_A_ROW:
                    reason = f"{MAX_FAILURES_IN_A_ROW} posts failed in a row ({result['error']})"
                    break
    except KeyboardInterrupt:
        reason = "stopped by you"
    finally:
        stop.set()
        pool.shutdown(wait=True, cancel_futures=True)
        while not done.empty():                          # answers that arrived while stopping
            text, result = done.get()
            if not isinstance(result, StopRun):
                for i in waiting[text]:
                    out.add(i, result)
    return reason


# =============================================================================
# MAIN
# =============================================================================
def load_env(path: Path) -> None:
    """Read NAME=value lines. A variable already set on the computer wins over .env."""
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            name, equals, value = line.strip().removeprefix("export ").partition("=")
            value = re.sub(r"(^|\s)#.*", "", value).strip().strip("\"'")
            if equals and not name.startswith("#") and value and not os.environ.get(name.strip()):
                os.environ[name.strip()] = value


def find_keys(env) -> dict[str, str]:
    """Every GEMINI_API_KEY_<N>, in order -> {key: name}. Repeated keys are listed once.

    Also accepts GEMINI_API_KEY, GOOGLE_API_KEY, GOOGLE_API_KEY_<N> and GOOGLE_API_KEYS=a,b,c.
    """
    numbered = []
    for name, value in env.items():
        m = re.fullmatch(r"(?:GOOGLE|GEMINI)_API_KEY(S|_?\d+)?", name)
        if m:
            digits = re.sub(r"\D", "", m.group(1) or "")
            numbered.append((int(digits or 0), name, value))
    keys: dict[str, str] = {}
    for _, name, value in sorted(numbered):
        parts = [k for k in re.split(r"[,;\s\"']+", value) if k]
        for n, key in enumerate(parts, start=1):
            keys.setdefault(key, name if len(parts) == 1 else f"{name} #{n}")
    return keys


# =============================================================================
# HEALTH CHECK (--health-check, and before every real run)
# =============================================================================
def show(status: str, what: str, detail: str) -> None:
    print(f"  [{status:^4}] {what:14s} {detail}")


def check_env(keys: dict[str, str]) -> None:
    path = HERE / ".env"
    if not keys:
        raise SetupError(f"No API key. {'Add' if path.is_file() else 'Create'} {path} with the line "
                         f"GEMINI_API_KEY_1=your_key")
    show("OK" if path.is_file() else "WARN", ".env", f"{'loaded' if path.is_file() else 'not found; using system variables'}"
         f", {len(keys)} different API key{'s' * (len(keys) != 1)}: {', '.join(keys.values())}")


def check_rules() -> None:
    if drug_mentions("Switched from Kesimpta to Ocrevus for my MS") != "Ocrevus, Kesimpta":
        raise SetupError("The drug rules are not working. Copy drug_mentions.py and "
                         "Entity_Classification_MS.py again.")
    show("OK", "Drug rules", "working")


def check_input(path: Path, data: Dataset) -> None:
    id_name = data.columns[data.id_at] if data.id_at is not None else None
    show("OK" if id_name else "WARN", "Input file", f"{path.name}: {len(data.rows)} rows, text column "
         f"'{data.columns[data.text_at]}', " + (f"ID column '{id_name}'" if id_name else
                                                "no ID column found (row numbers will be used)"))
    blank = sum(not row[data.text_at].strip() for row in data.rows)
    if blank == len(data.rows):
        raise SetupError(f"Column '{data.columns[data.text_at]}' is empty in every row. Use --text-col NAME.")
    if blank:
        show("WARN", "Input file", f"{blank} rows have no text; they will go to the error file")
    if id_name and any(re.fullmatch(r"\d(?:\.\d+)?E\+\d+", row[data.id_at].strip()) for row in data.rows):
        show("WARN", "Input file", "some IDs look like 1.99E+18: Excel has damaged them")


def check_output(folder: Path, name: str | None) -> None:
    """Create the folders and prove that files can be written. `name`: the batch, or None for all files."""
    try:
        (folder / ".state").mkdir(parents=True, exist_ok=True)
        write_csv(folder / f"write_test_{os.getpid()}.csv", OUTPUT_COLUMNS, [], final=True).unlink()
        if shutil.disk_usage(folder).free < 200_000_000:
            raise SetupError(f"Less than 200 MB free on the disk of {folder}")
    except OSError as e:
        raise SetupError(f"Cannot write to {folder}: {e}") from None
    files = [folder / f for f in (f"results_{name}.csv", f"errors_{name}.csv", f"errors_{name}_reasons.csv")] \
        if name else sorted(folder.glob("*.csv"))
    for path in files:
        if path.exists():
            try:
                path.open("r+b").close()
            except OSError:
                raise SetupError(f"Cannot write to {path.name}. Close it in Excel and try again.") from None
    show("OK", "Output folder", f"{folder} is writable")


def ping(key: str, timeout: float) -> tuple[str, str, float]:
    """One real request -> (ok | rejected | daily | busy | down, message, seconds)."""
    status, message, start = "down", "", 0.0
    for attempt in range(2):
        start = time.monotonic()
        try:
            DecisionsClient._result(json.loads(fetch(api_request("Started Ocrevus for my MS today.", key), timeout)))
            return "ok", "", time.monotonic() - start
        except urllib.error.HTTPError as e:
            _, message, detail = read_error(e)
            if key_is_bad(e.code, message):
                status = "rejected"
            elif e.code == 429:
                status = "daily" if DAILY_RE.search(detail) else "busy"
        except NETWORK_ERRORS as e:
            message = f"network: {getattr(e, 'reason', None) or e or type(e).__name__}"
        except BAD_RESPONSE as e:
            message = f"unexpected response: {e!r}"
        if status != "down":
            break
        if attempt == 0:
            time.sleep(1)
    return status, message.replace(key, "<key>"), time.monotonic() - start


def check_keys(pool: KeyPool, timeout: float) -> int:
    """Test every key with one request. Returns how many failed; stops if none can be used."""
    with ThreadPoolExecutor(max_workers=8) as threads:
        answers = list(threads.map(lambda key: ping(key, timeout), pool.keys))
    usable = 0
    for n, (status, message, seconds) in enumerate(answers):
        if status not in ("rejected", "down"):
            pool.count_ping(n)
        if status == "daily":
            pool.finish_for_today(n)
        left = pool.left(n)
        name = pool.names[n]
        if status == "ok" and left:
            show("OK", name, f"works, answered in {seconds:.1f} s, about {left} requests left today")
        elif status == "busy" and left:
            pool.pause(n, 15)
            show("WARN", name, "valid, but over its per-minute limit right now; it will be used after a pause")
        elif status in ("ok", "busy", "daily"):
            show("FAIL", name, "valid, but its daily limit is used up (resets at midnight Pacific time)")
            continue
        else:
            if status == "rejected":
                pool.rejected[n] = message
            show("FAIL", name, message)
            continue
        usable += 1
    if not usable:
        raise SetupError("No API key can be used right now, so nothing was processed.")
    return len(answers) - usable


def health_check(args: argparse.Namespace) -> int:
    """Run every check, show all problems, process nothing."""
    print("Health check")
    problems, keys, data, name = 0, find_keys(os.environ), None, None

    def attempt(what: str, check, *a):
        nonlocal problems
        try:
            return check(*a)
        except (SetupError, sqlite3.Error) as e:
            problems += 1
            show("FAIL", what, str(e))

    attempt(".env", check_env, keys)
    attempt("Drug rules", check_rules)
    if args.input is None:
        show("WARN", "Input file", "not checked; add the file name to the command")
    else:
        data = attempt("Input file", load_input, args.input, args.text_col, args.id_col, args.sheet)
    if data:
        attempt("Input file", check_input, args.input, data)
        if args.batch or len(data.rows) <= SINGLE_BATCH_ROWS:
            picked = attempt("Batch", pick_rows, args, data)
            name = batch_name(args.input, *picked) if picked else None
    writable = problems
    attempt("Output folder", check_output, OUT_DIR, name)
    store = None
    if problems == writable:
        store = attempt("Progress file", Store, OUT_DIR / ".state" / "progress.db")
    store = store or Store(":memory:")
    if keys:
        pool = KeyPool(keys, store, args.rpm, args.tpm, args.rpd, threading.Event())
        problems += attempt("API", check_keys, pool, args.timeout) or 0
    store.close()
    print("Ready to run." if not problems else f"{problems} problem{'s' * (problems != 1)} found.")
    return 2 if problems else 0


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Entity Bucket, bucket probabilities and Drug Mentions.")
    p.add_argument("input", type=Path, nargs="?", help=".csv, .tsv, .json, .jsonl or .xlsx file")
    p.add_argument("--batch", type=positive, help="batch number, to skip the menu")
    p.add_argument("--parts", type=positive, default=5, help="how many batches to split the file into (5)")
    p.add_argument("--limit", type=positive, help="only the first N rows of the batch")
    p.add_argument("--text-col", help="column with the post text (found automatically if omitted)")
    p.add_argument("--id-col", help="column with the post ID (found automatically if omitted)")
    p.add_argument("--sheet", default=0, help="Excel sheet name (default: first)")
    p.add_argument("--health-check", action="store_true", help="check keys, API, input and output, then exit")
    p.add_argument("--dry-run", action="store_true", help="fake answers, no API calls")
    g = p.add_argument_group("limits for each key (defaults fit the free tier: 200 RPM, 50,000 TPM, 10,000 RPD)")
    g.add_argument("--rpm", type=positive, default=180, help="requests per minute (180)")
    g.add_argument("--tpm", type=positive, default=45_000, help="input tokens per minute (45000)")
    g.add_argument("--rpd", type=positive, default=9_800, help="requests per day (9800)")
    g.add_argument("--workers", type=positive, help="parallel requests (default: 2 per key + 2)")
    g.add_argument("--retries", type=positive, default=6, help="retries per post (6)")
    g.add_argument("--timeout", type=positive, default=30, help="seconds per request (30)")
    args = p.parse_args(argv)
    if args.input is None and not args.health_check:
        p.error("give the input file, for example: entity_pipeline.py posts.csv")
    return args


def pick_rows(args: argparse.Namespace, data: Dataset) -> tuple[int, int]:
    total = len(data.rows)
    if args.batch is None and (total <= SINGLE_BATCH_ROWS or RETRY_FILE_RE.search(args.input.stem)):
        start, end = 0, total                            # small file or error file: no menu needed
    else:
        print(f"{total} posts")
        start, end = choose_batch(batch_ranges(total, args.parts), args.batch)
    return start, min(end, start + args.limit) if args.limit else end


def run(args: argparse.Namespace) -> int:
    load_env(HERE / ".env")
    if args.health_check:
        return health_check(args)
    keys = find_keys(os.environ)
    if not args.dry_run:
        check_env(keys)
    check_rules()
    print(f"Reading {args.input.name} ...")
    data = load_input(args.input, args.text_col, args.id_col, args.sheet)
    check_input(args.input, data)
    start, end = pick_rows(args, data)
    name = batch_name(args.input, start, end)
    folder = OUT_DIR / "dry_run" if args.dry_run else OUT_DIR
    check_output(folder, name)

    state = folder / ".state"
    stop = threading.Event()
    with only_one_run(state / f"{name}.lock"):
        store = Store(":memory:" if args.dry_run else state / "progress.db")
        try:
            if args.dry_run:
                client, workers = FakeClient(), 4
                print(f"Rows {start}–{end}, DRY RUN (fake answers)")
            else:
                pool = KeyPool(keys, store, args.rpm, args.tpm, args.rpd, stop)
                check_keys(pool, args.timeout)
                client = DecisionsClient(pool, args.retries, args.timeout)
                workers = args.workers or min(32, 2 * len(keys) + 2)
                print(f"Rows {start}–{end}, about {pool.left_today()} requests left today")
            source = hashlib.sha256(args.input.read_bytes()).hexdigest()
            out = BatchOutput(folder, name, data, store, source)
            reason = run_batch(list(range(start, end)), data, client, store, out, workers, stop)
            path = out.save()
        finally:
            store.close()

    counts = Counter(row[2] for row in out.results.values())
    print()
    for b in BUCKETS:
        print(f"  {b:26s}{counts[b]:6d}")
    print(f"Results: {path}")
    if out.errors:
        print(f"Errors:  {out.errors_path}  ({len(out.errors)} posts, reasons in {out.reasons_path.name})")
    pending = (end - start) - len(out.results) - len(out.errors)
    if pending:
        print(f"{pending} posts not done: {reason}. Run the same command again to continue.")
    return 1 if pending or out.errors else 0


def main() -> int:
    try:
        return run(parse_args())
    except SetupError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 1


if __name__ == "__main__":
    sys.exit(main())
