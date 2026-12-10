"""Find every MS drug named in a post: drug_mentions(raw_text) -> "Ocrevus, Briumvi" or "".

Starts from the validated rules in Entity_Classification_MS.py (names, misspellings,
fuzzy matching) and fixes what an audit of 22,630 posts showed they miss or get wrong:
  + a clearly written drug name always counts in a post about MS or another MS drug
  + brand accounts (@OCREVUS_USA), names cut off by Twitter ("ocreli..."), investor shorthand
    ("O to B switchers"), more misspellings, non-English names
  - interferon as a lab substance (interferon-gamma, type I interferon), the Czech word "Zunovo"
"""
from __future__ import annotations

import logging
import re
import unicodedata

import Entity_Classification_MS as rules

logging.getLogger(rules.__name__).setLevel(logging.ERROR)

OUR = set(rules.OUR_DRUGS)
INTERFERON = "Interferon beta (generic)"
# Also cancer drugs. As in the original rules, they count only in a post with a link to MS.
CANCER_DRUGS = {"Rituxan", "Lemtrada", "Mavenclad"}
SURE_METHODS = {"exact", "variant", "regex"}
# "generic Teri" = teriflunomide; trusted only next to treatment words
rules.EXTENDED_COMPETITOR_DRUGS["Aubagio"]["context_names"] = ["teri"]
_CLF = rules.get_classifier()

# Names the rules have no pattern for
EXTRA_PATTERNS = [(canon, re.compile(rx, re.I)) for canon, rx in {
    "Tecfidera": r"\bd[iy]m[ae]th[iy]l[\s-]?f[uo]m[ae]r[aeiy]te?\b|\bBG-?12\b",
    "Vumerity": r"\bd[iy]r[oa]x[iy]m[ae]l[\s-]?f[uo]m[ae]r[aeiy]te?\b",
    "Bafiertam": r"\bmonom[ae]th[iy]l[\s-]?f[uo]m[ae]r[aeiy]te?\b",
    "Rituxan": r"\br[iye]t[aiuo]x[iya]m[auo]b\b|\br[iye]t[uo]x[aei]n\b|\b(?:rixathon|blitzima)\b",
    "Ocrevus": r"окревус|окрелизумаб|オクレリズマブ|奥瑞(?:利)?珠单抗|奧瑞珠單抗|أوكريليزوماب",
    "Kesimpta": r"кесимпта|офатумумаб|ケシンプタ|オファツムマブ|奥法妥木单抗|全欣达",
    "Tysabri": r"тизабри|натализумаб|タイサブリ|ナタリズマブ|那他珠单抗",
    "Gilenya": r"финголимод|フィンゴリモド|芬戈莫德",
    "Mayzent": r"сипонимод|シポニモド|西尼莫德|辛波莫德",
    "Aubagio": r"терифлуномид|特立氟胺",
    "Mavenclad": r"кладрибин|克拉屈滨",
    "Copaxone": r"копаксон|глатирамер|コパキソン|醋酸格拉替雷",
    "Rebif": r"ребиф",
    "Rituxan ": r"ритуксимаб|リツキシマブ|利妥昔单抗",
}.items()]

# Short form trusted only when MS is named close by
DMF_RE = re.compile(r"\bDMF\b.{0,40}(?:multiple sclerosis|\bMS\b)|(?:multiple sclerosis|\bMS\b).{0,40}\bDMF\b")

# Brand accounts. A username that merely contains a drug name (@_ocrelizumab_) is a person.
_BRANDS = {c.lower(): c for c in _CLF.drugs if c != INTERFERON}
HANDLE_RE = re.compile(r"(?<![\w@])@(" + "|".join(_BRANDS) + r")(?:_?(?:us|usa|hcp|official|global))?\b(?!_)", re.I)

# Names cut off by Twitter: "ocreli..." (6+ letters, start of one drug's name)
TRUNCATED_RE = re.compile(r"(?<![a-z])([a-z]{6,})(?:…|\.\.\.)", re.I)

# Interferon the cytokine, not the medicine
_CYTOKINE_BEFORE = re.compile(r"(?:type[\s-]?(?:i{1,3}|1|2|3)|anti-?|tonic)[\s-]*$")
_CYTOKINE_AFTER = re.compile(
    r"^s?[\s-]*(?:\(?(?:gamma|alpha|lambda|γ|α|λ)|opath|signal|signature|response|receptor|"
    r"production|antibod|release|stimulat|induc|pathway|regulat|\(e\.g)")

# Investor shorthand: O = Ocrevus, B = Briumvi, K = Kesimpta (case-sensitive, MS-stock posts only)
_LETTER = {"O": "Ocrevus", "B": "Briumvi", "K": "Kesimpta"}
_STOCK_RE = re.compile(r"\$?\bTGTX\b|\bBriumvi\b", re.I)
_PAIR_RE = re.compile(r"(?<![\w$.'&-])([OBK])\s*(?:to|vs\.?|versus|over|or|and|->|→|/)\s*([OBK])(?![\w'&-]|\s?cell|\.\w)")
_SINGLE_RE = re.compile(
    r"\b(?:on|off|below|than|from|vs\.?|versus|of|generic|to)\s+([OBK])(?![\w'&-]|\s?[Cc]ell|\s?lymph|\.\w)"
    r"|(?<![\w$.'&-])([OBK])\s+(?:sales|scripts|patients|switchers|switches|infusions?|revenue|IV|SC|SubQ)\b")


def _shorthand(text: str) -> set[str]:
    if not _STOCK_RE.search(text):
        return set()
    found = {x for m in _PAIR_RE.finditer(text) if m.group(1) != m.group(2) for x in m.groups()}
    found |= {m.group(1) or m.group(2) for m in _SINGLE_RE.finditer(text)}
    return {_LETTER[x] for x in found}


def _interferon_is_medicine(norm: str) -> bool:
    for m in re.finditer(r"interferon|\bifn[\s-]?(?:b\b|beta|β)", norm):
        if m.group(0) != "interferon":
            return True
        if not (_CYTOKINE_BEFORE.search(norm[:m.start()]) or _CYTOKINE_AFTER.match(norm[m.end():])):
            return True
    return not re.search(r"interferon", norm)            # found through a misspelling


def find_drugs(raw: str | None) -> set[str]:
    raw = str(raw or "")
    if not raw.strip():
        return set()
    cleaned, result = rules.classify_raw(raw)
    found = set(result.our_drugs) | set(result.competitor_drugs)
    cased = rules._strip_accents(rules._expand_hashtags(cleaned))
    norm = re.sub(r"\s+", " ", cased).strip().lower()

    about_ms = result.ms_score > 0 or bool(found)
    for d in _CLF.detect_drugs(norm) if about_ms else ():
        if d.canonical == INTERFERON:                    # needs MS context, which the rules check
            continue
        if d.method in SURE_METHODS or (d.method == "fuzzy1" and len(d.surface) >= 7):
            found.add(d.canonical)
    text = unicodedata.normalize("NFKC", raw)
    for canon, rx in EXTRA_PATTERNS:
        if rx.search(text) and (about_ms or canon.strip() not in CANCER_DRUGS):
            found.add(canon.strip())
    if DMF_RE.search(text):
        found.add("Tecfidera")
    for m in HANDLE_RE.finditer(text):
        found.add(_BRANDS[m.group(1).lower()])
    if result.ms_score > 0:
        for m in TRUNCATED_RE.finditer(text):
            owners = {c for n, c in _CLF._exact_lookup.items() if n.startswith(m.group(1).lower())}
            if len(owners) == 1 and INTERFERON not in owners:
                found |= owners
    found |= _shorthand(text)

    if INTERFERON in found and not _interferon_is_medicine(norm):
        found.discard(INTERFERON)
    if "Ocrevus" in found and re.search(r"z[ůú]novo", text, re.I) and not re.search(
            r"o[ck]r[aeiou]|\bzunovo", text, re.I):
        found.discard("Ocrevus")
    return found


def drug_mentions(raw: str | None) -> str:
    """Our brand first, then competitors alphabetically, comma separated."""
    found = find_drugs(raw)
    return ", ".join(sorted(found, key=lambda d: (d not in OUR, d.casefold())))
