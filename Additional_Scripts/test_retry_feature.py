"""
Offline tests for the RETRY APPROACH feature (no real LLM calls, no API keys, no internet).

How to run (put this file next to Topic_Modeling_Code_main.py and llm_client.py):

    python test_retry_feature.py

What it does:
    * Replaces `call_llm` with a FakeLLM that answers instantly with predictable values derived
      from each Post ID (e.g. topics = "Topic-<id>"), so every mapping can be checked exactly.
    * The FakeLLM can be told to fail certain Post IDs (LLM call failure), return broken JSON,
      return Post IDs that were never requested, or answer in reverse order.
    * Builds small dummy Excel workbooks in a temp folder. Your real files are never touched.
    * Skips all sleeps/delays, so the whole suite finishes in a few seconds.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import re
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd
from rich.console import Console

# >>> change only if your main script has a different file name <<<
MAIN_MODULE_NAME = "Topic_Modeling_Code_main"

sys.path.insert(0, str(Path(__file__).resolve().parent))
app = importlib.import_module(MAIN_MODULE_NAME)

CLS = list(app.CLASSIFICATION_COLUMNS)
FIRST_RUN_IDS = [27058, 70176, 5322, 53432, 59054, 57273, 10763, 28178, 579, 76204]  # IDs hard-coded in load_input_data


# ------------------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------------------
def expected_values(pid) -> dict[str, str]:
    """What the FakeLLM returns for a Post ID (so tests can verify the exact mapping)."""
    pid = str(pid)
    return {
        "Speaker_Voice": f"Voice-{pid}",
        "Ocrevus_Sentiment": "Positive",
        "Competitor_Sentiment": "Neutral",
        "MS_Sentiment": "Negative",
        "topics": f"Topic-{pid}",
        "theme": f"Theme-{pid}",
        "justification": f"Because-{pid}",
    }


class FakeLLM:
    """Drop-in replacement for call_llm(prompt, ...) -> (raw_response, error)."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []     # Post IDs seen in each call
        self.fail_ids: set[str] = set()      # a call containing any of these -> LLM call failure
        self.bad_json_ids: set[str] = set()  # a call containing any of these -> unparseable text
        self.extra_ids: list[str] = []       # hallucinated IDs appended to every response
        self.reverse = False                 # answer in reverse order
        self.raise_keyboard_interrupt_on_call: int | None = None

    @property
    def ids_called(self) -> set[str]:
        return {i for call in self.calls for i in call}

    def __call__(self, prompt: str, **kwargs):
        ids = re.findall(r"--- Post ID: (\S+) ---", prompt)
        self.calls.append(ids)
        if self.raise_keyboard_interrupt_on_call == len(self.calls):
            raise KeyboardInterrupt()
        if any(i in self.fail_ids for i in ids):
            return None, "simulated LLM failure"
        if any(i in self.bad_json_ids for i in ids):
            return "Sorry, here is some text but no JSON {{{ broken", None
        ordered = list(reversed(ids)) if self.reverse else list(ids)
        result = {i: expected_values(i) for i in ordered + [str(x) for x in self.extra_ids]}
        return json.dumps(result), None


def read_all(path: Path) -> dict[str, pd.DataFrame]:
    return pd.read_excel(path, sheet_name=None, keep_default_na=False, na_values=[""])


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def blank(series: pd.Series) -> pd.Series:
    return series.isna() | (series.astype(str).str.strip() == "")


def build_master(n: int = 30, base: int = 1000) -> pd.DataFrame:
    """Dummy Master Data: every row classified with OLD-* values (tests blank the failed ones)."""
    rows = []
    for i in range(1, n + 1):
        pid = base + i
        rows.append(
            {
                "Post ID": pid,
                "Message": f"Text for post {pid}",
                "Entity Bucket": ["Ocrevus Only", "General MS (No Drug)", "Noise / Others", "Competitor Only"][i % 4],
                "Drug Mentions": "Ocrevus, Kesimpta" if i % 3 == 0 else "",
                "Author": f"user_{pid}",
                "Likes": i * 3,
                "Speaker_Voice": f"OLD-Voice-{pid}",
                "Ocrevus_Sentiment": "OLD-Pos",
                "Competitor_Sentiment": "OLD-Neu",
                "MS_Sentiment": "OLD-Neg",
                "topics": f"OLD-Topic-{pid}",
                "theme": f"OLD-Theme-{pid}",
                "justification": f"OLD-Because-{pid}",
            }
        )
    df = pd.DataFrame(rows)
    # Tricky text values that pandas would normally turn into blanks:
    df.loc[1, "Message"] = "NA"
    df.loc[2, "Message"] = "null"
    df.loc[3, "Entity Bucket"] = "N/A"
    return df


def write_workbook(
    path: Path,
    master: pd.DataFrame,
    failed_ids: list,
    *,
    blank_failed_rows: bool = True,
    existing_json_failed: bool = True,
) -> None:
    """Write Master Data + 'LLM Call Failed' + 'JSON Parsing Failed' like the first run does."""
    master = master.copy()
    keys = master["Post ID"].map(app._norm_pid)
    if blank_failed_rows:
        for col in CLS:
            master.loc[keys.isin([app._norm_pid(x) for x in failed_ids]), col] = ""
    llm_failed = pd.DataFrame(
        {
            "Post ID": failed_ids,
            "Message": ["(text)"] * len(failed_ids),
            "batch_number": [1] * len(failed_ids),
            "error_reason": ["first run failure"] * len(failed_ids),
        }
    )
    json_failed = pd.DataFrame(
        {
            "Post ID": [999999] if existing_json_failed else [],
            "Message": ["old json failure text"] if existing_json_failed else [],
            "batch_number": [9] if existing_json_failed else [],
            "llm_raw_response": ["raw"] if existing_json_failed else [],
            "parse_error": ["old parse error"] if existing_json_failed else [],
        }
    )
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        master.to_excel(writer, sheet_name="Master Data", index=False)
        llm_failed.to_excel(writer, sheet_name="LLM Call Failed", index=False)
        json_failed.to_excel(writer, sheet_name="JSON Parsing Failed", index=False)


# ------------------------------------------------------------------------------------------
# Base test case: isolates module globals, silences output, removes all delays
# ------------------------------------------------------------------------------------------
class BaseRetryTest(unittest.TestCase):
    GLOBALS_TO_RESTORE = [
        "RETRY_APPROACH", "RETRY_FILE_PATH", "RETRY_MASTER_TAB", "RETRY_SOURCE_TAB",
        "RETRY_SKIP_ALREADY_CLASSIFIED", "BATCH_SIZE", "START_BATCH", "ROW_INDICES",
        "INPUT_FILENAME", "OUTPUT_FILENAME", "PROMPT_FILE_PATH", "OUTPUT_COLUMNS", "console",
    ]

    def setUp(self) -> None:
        self._saved = {name: getattr(app, name) for name in self.GLOBALS_TO_RESTORE}
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

        app.console = Console(file=io.StringIO(), width=200)  # silence rich output
        self.fake = FakeLLM()

        prompt_file = self.tmp / "prompt.md"
        prompt_file.write_text("Classify these posts and answer in JSON.\n\n{posts_to_classify}", encoding="utf-8")
        app.PROMPT_FILE_PATH = str(prompt_file)
        app.RETRY_MASTER_TAB = "Master Data"
        app.RETRY_SOURCE_TAB = "LLM Call Failed"
        app.RETRY_SKIP_ALREADY_CLASSIFIED = True
        app.START_BATCH = 1
        app.ROW_INDICES = None
        app.OUTPUT_COLUMNS = None
        app.BATCH_SIZE = 2

        patches = [
            mock.patch.object(app, "call_llm", self.fake),
            mock.patch.object(app, "time_delay", lambda *a, **k: None),
            mock.patch.object(app.time, "sleep", lambda *a, **k: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        for name, value in self._saved.items():
            setattr(app, name, value)
        try:
            signal.signal(signal.SIGINT, signal.default_int_handler)
        except Exception:
            pass
        self._tmp.cleanup()

    # -- helpers -------------------------------------------------------------------------
    def run_retry(self, xlsx: Path, source_tab: str = "LLM Call Failed", batch_size: int = 2) -> None:
        app.RETRY_APPROACH = True
        app.RETRY_FILE_PATH = str(xlsx)
        app.RETRY_SOURCE_TAB = source_tab
        app.BATCH_SIZE = batch_size
        app.main()

    def master_by_id(self, sheets: dict) -> dict[str, pd.Series]:
        m = sheets["Master Data"]
        return {app._norm_pid(r["Post ID"]): r for _, r in m.iterrows()}

    def assert_row_has_llm_values(self, row: pd.Series, pid) -> None:
        for col, expected in expected_values(pid).items():
            self.assertEqual(str(row[col]), expected, f"Post ID {pid}: column {col}")


# ==========================================================================================
# 1. Unit tests for the small helpers
# ==========================================================================================
class TestHelpers(BaseRetryTest):
    def test_norm_pid_equivalent_forms(self):
        for raw in [123, 123.0, "123", " 123 ", "123.0", pd.Series([123]).iloc[0], pd.Series([123.0]).iloc[0]]:
            self.assertEqual(app._norm_pid(raw), "123", repr(raw))

    def test_norm_pid_blanks_and_text_ids(self):
        for raw in [None, float("nan"), pd.NA, ""]:
            self.assertEqual(app._norm_pid(raw), "", repr(raw))
        self.assertEqual(app._norm_pid(" abc-77 "), "abc-77")

    def test_tab_name_chain(self):
        names = app._derive_retry_tab_names("LLM Call Failed", [])
        self.assertEqual((names["run_no"], names["failed"], names["results"]), (1, "LLM Call Failed Retry 1", "Retry Results 1"))
        names = app._derive_retry_tab_names("LLM Call Failed Retry 1", [])
        self.assertEqual((names["run_no"], names["failed"], names["json"]), (2, "LLM Call Failed Retry 2", "JSON Parsing Failed Retry 2"))
        names = app._derive_retry_tab_names("LLM Call Failed Retry 11", [])
        self.assertEqual(names["failed"], "LLM Call Failed Retry 12")
        self.assertTrue(all(len(n) <= 31 for n in (names["failed"], names["json"], names["results"])))

    def test_tab_name_custom_source_never_overwrites_existing(self):
        names = app._derive_retry_tab_names("My Custom Tab", ["LLM Call Failed Retry 1", "LLM Call Failed Retry 2"])
        self.assertEqual(names["failed"], "LLM Call Failed Retry 3")

    def test_merge_is_by_post_id_not_by_position(self):
        """retry_df is in a different order and has different index labels than Master Data."""
        master = build_master(6)
        for col in CLS:
            master[col] = ""
        retry = master.iloc[::-1].copy()          # reversed order
        retry.index = [100, 101, 102, 103, 104, 105]  # unrelated index labels
        for i, row in retry.iterrows():
            for col, val in expected_values(row["Post ID"]).items():
                retry.at[i, col] = val
        stats = app.merge_retry_into_master(master, retry, "Post ID")
        self.assertEqual(stats, {"master_rows_updated": 6, "mismatches": 0})
        for _, row in master.iterrows():
            self.assert_row_has_llm_values(row, row["Post ID"])


# ==========================================================================================
# 2. Real end-to-end: normal first run (flag False) -> then retry run(s) on its output file
# ==========================================================================================
class TestEndToEndWithRealFirstRun(BaseRetryTest):
    def make_first_run_input(self) -> Path:
        inp = self.tmp / "input.xlsx"
        df = pd.DataFrame(
            {
                "Post ID": FIRST_RUN_IDS + [1, 2, 3],  # extra IDs are removed by the hard-coded filter in load_input_data
                "Message": [f"Message {i}" for i in FIRST_RUN_IDS + [1, 2, 3]],
                "Entity Bucket": ["Ocrevus Only"] * (len(FIRST_RUN_IDS) + 3),
                "Drug Mentions": ["Ocrevus"] * (len(FIRST_RUN_IDS) + 3),
                "Author": [f"a{i}" for i in FIRST_RUN_IDS + [1, 2, 3]],
            }
        )
        df.to_excel(inp, sheet_name="Sheet1", index=False)
        return inp

    def run_first_run(self, out: Path) -> None:
        inp = self.make_first_run_input()
        app.RETRY_APPROACH = False
        app.INPUT_FILENAME = str(inp)
        app.SHEET_NAME = "Sheet1"
        app.OUTPUT_FILENAME = str(out)
        app.BATCH_SIZE = 2
        app.main()

    def test_first_run_unchanged_when_flag_false_then_full_retry_chain(self):
        out = self.tmp / "output.xlsx"

        # ---------------- FIRST RUN (retry flag False) with some LLM failures ----------------
        self.fake.fail_ids = {"27058", "5322", "59054"}
        self.run_first_run(out)
        sheets = read_all(out)
        self.assertEqual(list(sheets), ["Master Data", "LLM Call Failed", "JSON Parsing Failed"])
        self.assertEqual(len(sheets["Master Data"]), 10)

        failed_run1 = {app._norm_pid(x) for x in sheets["LLM Call Failed"]["Post ID"]}
        self.assertTrue({"27058", "5322", "59054"} <= failed_run1)
        blank_run1 = {app._norm_pid(r["Post ID"]) for _, r in sheets["Master Data"].iterrows() if blank(pd.Series([r["topics"]])).iloc[0]}
        self.assertEqual(failed_run1, blank_run1, "first run: blank rows must equal the 'LLM Call Failed' IDs")
        self.assertGreaterEqual(len(failed_run1), 3)
        for pid, row in self.master_by_id(sheets).items():
            if pid not in failed_run1:
                self.assert_row_has_llm_values(row, pid)
        snapshot_run1 = sheets
        ok_ids = [p for p in map(app._norm_pid, FIRST_RUN_IDS) if p not in failed_run1]

        # ---------------- RETRY 1: one of the previously failed IDs fails AGAIN ----------------
        still_bad_1 = sorted(failed_run1)[:2]
        self.fake = FakeLLM()
        self.fake.fail_ids = set(still_bad_1)
        with mock.patch.object(app, "call_llm", self.fake):
            self.run_retry(out, "LLM Call Failed", batch_size=1)
        s1 = read_all(out)
        self.assertEqual(
            list(s1),
            ["Master Data", "LLM Call Failed", "JSON Parsing Failed", "LLM Call Failed Retry 1", "JSON Parsing Failed Retry 1", "Retry Results 1"],
        )
        self.assertEqual(self.fake.ids_called, failed_run1, "only the failed IDs may be sent to the LLM")
        by_id = self.master_by_id(s1)
        for pid in failed_run1:
            if pid in still_bad_1:
                self.assertTrue(blank(pd.Series([by_id[pid]["topics"]])).iloc[0], f"{pid} must remain blank")
            else:
                self.assert_row_has_llm_values(by_id[pid], pid)
        for pid in ok_ids:  # rows that worked in run 1 are untouched
            self.assert_row_has_llm_values(by_id[pid], pid)
        # original tabs untouched, same content as after the first run
        pd.testing.assert_frame_equal(s1["LLM Call Failed"], snapshot_run1["LLM Call Failed"])
        pd.testing.assert_frame_equal(s1["JSON Parsing Failed"], snapshot_run1["JSON Parsing Failed"])
        self.assertEqual({app._norm_pid(x) for x in s1["LLM Call Failed Retry 1"]["Post ID"]}, set(still_bad_1))
        self.assertEqual(len(s1["Master Data"]), 10)
        self.assertEqual(list(s1["Master Data"]["Post ID"]), list(snapshot_run1["Master Data"]["Post ID"]), "row order must not change")

        # ---------------- RETRY 2: source = 'LLM Call Failed Retry 1', one fails again ----------------
        still_bad_2 = still_bad_1[:1]
        self.fake = FakeLLM()
        self.fake.fail_ids = set(still_bad_2)
        with mock.patch.object(app, "call_llm", self.fake):
            self.run_retry(out, "LLM Call Failed Retry 1", batch_size=1)
        s2 = read_all(out)
        self.assertIn("LLM Call Failed Retry 2", s2)
        self.assertEqual(self.fake.ids_called, set(still_bad_1))
        self.assertEqual({app._norm_pid(x) for x in s2["LLM Call Failed Retry 2"]["Post ID"]}, set(still_bad_2))
        by_id = self.master_by_id(s2)
        recovered_2 = set(still_bad_1) - set(still_bad_2)
        for pid in recovered_2:
            self.assert_row_has_llm_values(by_id[pid], pid)
        pd.testing.assert_frame_equal(s2["LLM Call Failed Retry 1"], s1["LLM Call Failed Retry 1"])  # previous run's tab kept

        # ---------------- RETRY 3: everything succeeds ----------------
        self.fake = FakeLLM()
        with mock.patch.object(app, "call_llm", self.fake):
            self.run_retry(out, "LLM Call Failed Retry 2", batch_size=1)
        s3 = read_all(out)
        self.assertEqual(len(s3["LLM Call Failed Retry 3"]), 0)
        for pid, row in self.master_by_id(s3).items():
            self.assert_row_has_llm_values(row, pid)  # nothing blank, every row correctly mapped
        self.assertEqual(len(s3["Master Data"]), 10)


# ==========================================================================================
# 3. Edge cases on synthetic workbooks
# ==========================================================================================
class TestRetryEdgeCases(BaseRetryTest):
    def setUp(self) -> None:
        super().setUp()
        self.xlsx = self.tmp / "output.xlsx"
        self.master = build_master(30)
        self.failed = [1005, 1017, 1002, 1029, 1011, 1008, 1023]  # deliberately unordered

    def test_mapping_is_exact_and_other_rows_untouched(self):
        write_workbook(self.xlsx, self.master, self.failed)
        before = read_all(self.xlsx)
        self.fake.reverse = True  # LLM answers in reverse order: mapping must still follow Post ID
        self.run_retry(self.xlsx)
        after = read_all(self.xlsx)

        self.assertEqual(self.fake.ids_called, {str(i) for i in self.failed})
        failed_keys = {str(i) for i in self.failed}
        before_m, after_m = before["Master Data"], after["Master Data"]
        self.assertEqual(len(after_m), 30)
        self.assertEqual(list(after_m["Post ID"]), list(before_m["Post ID"]), "row order must be unchanged")
        for pid, row in self.master_by_id(after).items():
            if pid in failed_keys:
                self.assert_row_has_llm_values(row, pid)
        # every non-failed row identical in ALL columns; failed rows identical in all NON-classification columns
        non_cls = [c for c in before_m.columns if c not in CLS]
        pd.testing.assert_frame_equal(before_m[non_cls], after_m[non_cls])
        keep = ~before_m["Post ID"].map(app._norm_pid).isin(failed_keys)
        pd.testing.assert_frame_equal(before_m[keep].reset_index(drop=True), after_m[keep].reset_index(drop=True))
        self.assertEqual(list(after_m.columns), list(before_m.columns), "no column added/removed/reordered in Master Data")

    def test_text_like_NA_null_values_survive_rewrite(self):
        write_workbook(self.xlsx, self.master, self.failed)
        self.run_retry(self.xlsx)
        m = read_all(self.xlsx)["Master Data"]
        self.assertEqual(m.loc[1, "Message"], "NA")
        self.assertEqual(m.loc[2, "Message"], "null")
        self.assertEqual(m.loc[3, "Entity Bucket"], "N/A")

    def test_original_tabs_preserved_and_run_tabs_added(self):
        write_workbook(self.xlsx, self.master, self.failed)
        before = read_all(self.xlsx)
        self.run_retry(self.xlsx)
        after = read_all(self.xlsx)
        self.assertEqual(list(after)[:3], ["Master Data", "LLM Call Failed", "JSON Parsing Failed"])
        pd.testing.assert_frame_equal(before["LLM Call Failed"], after["LLM Call Failed"])
        pd.testing.assert_frame_equal(before["JSON Parsing Failed"], after["JSON Parsing Failed"])
        for tab in ("LLM Call Failed Retry 1", "JSON Parsing Failed Retry 1", "Retry Results 1"):
            self.assertIn(tab, after)
        self.assertEqual(len(after["LLM Call Failed Retry 1"]), 0)
        self.assertEqual(list(after["LLM Call Failed Retry 1"].columns), ["Post ID", "Message", "batch_number", "error_reason"])

    def test_retry_results_safety_tab_matches_llm_output_and_master(self):
        write_workbook(self.xlsx, self.master, self.failed)
        self.run_retry(self.xlsx)
        after = read_all(self.xlsx)
        res = after["Retry Results 1"]
        self.assertEqual(list(res.columns), list(after["Master Data"].columns))
        self.assertEqual({app._norm_pid(x) for x in res["Post ID"]}, {str(i) for i in self.failed})
        master_by_id = self.master_by_id(after)
        for _, row in res.iterrows():
            pid = app._norm_pid(row["Post ID"])
            self.assert_row_has_llm_values(row, pid)
            for col in res.columns:  # safety tab row == master row
                self.assertEqual(str(row[col]), str(master_by_id[pid][col]), f"{pid}/{col}")

    def test_post_id_types_whitespace_and_duplicates_in_failed_tab(self):
        messy = [1005, "1017", 1002.0, " 1029 ", 1005, "1017", None, ""]  # int/str/float/space/dups/blank
        write_workbook(self.xlsx, self.master, [1005, 1017, 1002, 1029])
        sheets = read_all(self.xlsx)
        sheets["LLM Call Failed"] = pd.DataFrame({"Post ID": messy, "Message": ["x"] * len(messy)})
        with pd.ExcelWriter(self.xlsx, engine="openpyxl") as w:
            for n, d in sheets.items():
                d.to_excel(w, sheet_name=n, index=False)
        self.run_retry(self.xlsx, batch_size=1)
        self.assertEqual(sorted(self.fake.ids_called), ["1002", "1005", "1017", "1029"])
        self.assertEqual(len(self.fake.calls), 4, "each unique Post ID must be sent exactly once")
        after = read_all(self.xlsx)
        for pid in ("1002", "1005", "1017", "1029"):
            self.assert_row_has_llm_values(self.master_by_id(after)[pid], pid)

    def test_ids_not_in_master_are_ignored_not_fatal(self):
        write_workbook(self.xlsx, self.master, [1005, 424242, 1017])
        self.run_retry(self.xlsx)
        self.assertEqual(self.fake.ids_called, {"1005", "1017"})
        after = read_all(self.xlsx)
        self.assertEqual(len(after["Master Data"]), 30)
        self.assert_row_has_llm_values(self.master_by_id(after)["1005"], "1005")

    def test_duplicate_post_id_rows_in_master_are_all_filled(self):
        master = build_master(10)
        dup = master.iloc[[4]].copy()               # same Post ID twice in Master Data
        master = pd.concat([master, dup], ignore_index=True)
        write_workbook(self.xlsx, master, [1005])
        self.run_retry(self.xlsx)
        m = read_all(self.xlsx)["Master Data"]
        rows = m[m["Post ID"] == 1005]
        self.assertEqual(len(rows), 2)
        for _, row in rows.iterrows():
            self.assert_row_has_llm_values(row, 1005)
        self.assertEqual(len(m), 11)

    def test_already_classified_rows_are_skipped_by_default(self):
        write_workbook(self.xlsx, self.master, self.failed + [1020])  # 1020 is listed but already has OLD values
        master_fixed = read_all(self.xlsx)
        # make sure 1020 really keeps its OLD values in the file
        m = master_fixed["Master Data"]
        for col in CLS:
            m.loc[m["Post ID"] == 1020, col] = build_master(30).loc[19, col]
        with pd.ExcelWriter(self.xlsx, engine="openpyxl") as w:
            for n, d in master_fixed.items():
                d.to_excel(w, sheet_name=n, index=False)
        self.run_retry(self.xlsx)
        self.assertNotIn("1020", self.fake.ids_called)
        row = self.master_by_id(read_all(self.xlsx))["1020"]
        self.assertEqual(row["topics"], "OLD-Topic-1020")

    def test_already_classified_rows_are_overwritten_when_skip_is_off(self):
        write_workbook(self.xlsx, self.master, [1020], blank_failed_rows=False)  # 1020 keeps OLD values
        app.RETRY_SKIP_ALREADY_CLASSIFIED = False
        self.run_retry(self.xlsx)
        self.assertEqual(self.fake.ids_called, {"1020"})
        self.assert_row_has_llm_values(self.master_by_id(read_all(self.xlsx))["1020"], "1020")

    def test_empty_failed_tab_is_a_noop(self):
        write_workbook(self.xlsx, self.master, [])
        h = file_hash(self.xlsx)
        self.run_retry(self.xlsx)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(file_hash(self.xlsx), h, "file must not be modified")

    def test_nothing_unclassified_is_a_noop(self):
        write_workbook(self.xlsx, self.master, [1003, 1004], blank_failed_rows=False)
        h = file_hash(self.xlsx)
        self.run_retry(self.xlsx)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(file_hash(self.xlsx), h)

    def test_missing_source_tab_stops_cleanly_without_touching_file(self):
        write_workbook(self.xlsx, self.master, self.failed)
        h = file_hash(self.xlsx)
        self.run_retry(self.xlsx, source_tab="LLM Call Failed Retry 7")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(file_hash(self.xlsx), h)

    def test_missing_file_stops_cleanly(self):
        missing = self.tmp / "does_not_exist.xlsx"
        self.run_retry(missing)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(missing.exists())

    def test_master_missing_required_column_stops_cleanly(self):
        write_workbook(self.xlsx, self.master.drop(columns=["Message"]), self.failed)
        h = file_hash(self.xlsx)
        self.run_retry(self.xlsx)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(file_hash(self.xlsx), h)

    def test_llm_failure_again_goes_to_next_failed_tab_and_row_stays_blank(self):
        write_workbook(self.xlsx, self.master, self.failed)
        self.fake.fail_ids = {"1005", "1017"}
        self.run_retry(self.xlsx, batch_size=1)
        after = read_all(self.xlsx)
        failed_again = {app._norm_pid(x) for x in after["LLM Call Failed Retry 1"]["Post ID"]}
        self.assertEqual(failed_again, {"1005", "1017"})
        by_id = self.master_by_id(after)
        for pid in ("1005", "1017"):
            self.assertTrue(blank(pd.Series([by_id[pid]["topics"]])).iloc[0])
        for pid in ("1002", "1029", "1011", "1008", "1023"):
            self.assert_row_has_llm_values(by_id[pid], pid)
        # the original tab is not modified
        self.assertEqual(len(after["LLM Call Failed"]), len(self.failed))

    def test_json_parse_failure_goes_to_json_retry_tab(self):
        write_workbook(self.xlsx, self.master, self.failed)
        before = read_all(self.xlsx)
        self.fake.bad_json_ids = {"1008"}
        self.run_retry(self.xlsx, batch_size=1)
        after = read_all(self.xlsx)
        self.assertEqual({app._norm_pid(x) for x in after["JSON Parsing Failed Retry 1"]["Post ID"]}, {"1008"})
        self.assertTrue(blank(pd.Series([self.master_by_id(after)["1008"]["topics"]])).iloc[0])
        pd.testing.assert_frame_equal(before["JSON Parsing Failed"], after["JSON Parsing Failed"])  # old tab kept
        self.assert_row_has_llm_values(self.master_by_id(after)["1005"], "1005")

    def test_hallucinated_post_ids_in_llm_answer_cannot_touch_other_rows(self):
        write_workbook(self.xlsx, self.master, self.failed)
        before = self.master_by_id(read_all(self.xlsx))
        self.fake.extra_ids = [1003, 1004, 424242]  # classified rows + unknown ID, never requested
        self.run_retry(self.xlsx)
        after = self.master_by_id(read_all(self.xlsx))
        for pid in ("1003", "1004"):
            for col in CLS:
                self.assertEqual(str(after[pid][col]), str(before[pid][col]), f"{pid}/{col} must be untouched")

    def test_start_batch_setting_is_ignored_in_retry_mode(self):
        write_workbook(self.xlsx, self.master, self.failed)
        app.START_BATCH = 3
        self.run_retry(self.xlsx)
        self.assertEqual(self.fake.ids_called, {str(i) for i in self.failed})

    def test_row_indices_setting_is_ignored_in_retry_mode(self):
        write_workbook(self.xlsx, self.master, self.failed)
        app.ROW_INDICES = [0, 1]
        self.run_retry(self.xlsx)
        self.assertEqual(self.fake.ids_called, {str(i) for i in self.failed})

    def test_interrupt_midway_saves_progress_and_rerun_finishes_only_the_rest(self):
        failed = list(range(1001, 1021))  # 20 rows -> 10 batches (size 2) -> 5 pairs
        write_workbook(self.xlsx, self.master, failed)
        self.fake.raise_keyboard_interrupt_on_call = 5  # Ctrl+C during the 3rd pair
        self.run_retry(self.xlsx)
        mid = read_all(self.xlsx)
        by_id = self.master_by_id(mid)
        done_ids = [p for p in map(str, failed) if not blank(pd.Series([by_id[p]["topics"]])).iloc[0]]
        todo_ids = [p for p in map(str, failed) if p not in done_ids]
        self.assertTrue(0 < len(done_ids) < 20, "some rows saved, some still pending")
        for pid in done_ids:
            self.assert_row_has_llm_values(by_id[pid], pid)

        # re-run with the same source tab: only still-blank rows are sent to the LLM
        self.fake = FakeLLM()
        with mock.patch.object(app, "call_llm", self.fake):
            self.run_retry(self.xlsx)
        self.assertEqual(self.fake.ids_called, set(todo_ids))
        final = self.master_by_id(read_all(self.xlsx))
        for pid in map(str, failed):
            self.assert_row_has_llm_values(final[pid], pid)

    def test_first_run_checkpoint_function_is_not_hijacked_when_flag_false(self):
        """With RETRY_APPROACH False, save_results_to_excel must still write the normal 3-tab workbook."""
        df = pd.DataFrame({"Post ID": [1], "post_id": [1], "Message": ["m"], **{c: ["x"] for c in CLS}})
        df.attrs["input_columns"] = ["Post ID", "Message"]
        out = self.tmp / "normal.xlsx"
        app._RETRY_STATE["master_df"] = "stale state from an earlier retry"  # must be ignored
        app.RETRY_APPROACH = False
        app.save_results_to_excel(df, [], [], out, "Message", "Post ID", preview=False)
        self.assertEqual(list(read_all(out)), ["Master Data", "LLM Call Failed", "JSON Parsing Failed"])
        app._RETRY_STATE.clear()


if __name__ == "__main__":
    unittest.main(verbosity=2)