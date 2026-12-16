"""藥名正規化：成分拆解、去劑量、去鹽類、INN/USAN 別名。"""
from __future__ import annotations

import re
import unicodedata

ATC7_RE = re.compile(r"^[A-Z]\d{2}[A-Z]{2}\d{2}$")
ATC_ANY_RE = re.compile(r"^[A-Z](\d{2}([A-Z]([A-Z](\d{2})?)?)?)?$")

# 劑量：5MG、0.5 mg/ml、100 IU、2.5%、10MG/5ML ...
_UNIT = r"(?:mg|g|gm|mcg|µg|ug|ng|ml|l|iu|u|units?|%|mmol|meq|kiu|mega\s*u)"
_DOSE_RE = re.compile(
    rf"\b\d+(?:[.,]\d+)?\s*{_UNIT}(?:\s*/\s*(?:\d+(?:[.,]\d+)?\s*)?{_UNIT})?(?![a-z])",
    re.I,
)
_PAREN_RE = re.compile(r"[\(\[（【][^\)\]）】]*[\)\]）】]")
_EQ_RE = re.compile(r"\b(?:eq(?:uivalent)?\.?\s*to|as)\b.*$", re.I)
_SPLIT_RE = re.compile(r"\s*(?:;|；|\+|＋|/|、|，|,|&|\band\b|\bwith\b)\s*", re.I)

SALT_WORDS = {
    "hydrochloride", "hcl", "dihydrochloride", "hydrobromide", "hbr", "sodium", "disodium",
    "monosodium", "potassium", "calcium", "magnesium", "besylate", "besilate", "maleate",
    "mesylate", "mesilate", "dimesylate", "tartrate", "bitartrate", "succinate", "fumarate",
    "hemifumarate", "citrate", "sulfate", "sulphate", "bisulfate", "hydrogen", "phosphate",
    "acetate", "bromide", "nitrate", "lactate", "gluconate", "dihydrate", "monohydrate",
    "trihydrate", "hemihydrate", "sesquihydrate", "hydrate", "anhydrous", "dipropionate",
    "propionate", "valerate", "furoate", "xinafoate", "pamoate", "embonate", "estolate",
    "stearate", "ethylsuccinate", "trometamol", "tromethamine", "meglumine", "medoxomil",
    "cilexetil", "hyclate", "napsylate", "oxalate", "tosylate", "edisylate", "malate",
    "hippurate", "axetil", "pivoxil", "proxetil", "zinc", "base", "free",
}

# 英式/INN → 美式/USAN（DrugBank 多數以美式名稱為主名，但兩者都會試）
ALIASES = {
    "paracetamol": "acetaminophen",
    "aspirin": "acetylsalicylic acid",
    "acetylsalicylic acid": "aspirin",
    "salbutamol": "albuterol",
    "adrenaline": "epinephrine",
    "noradrenaline": "norepinephrine",
    "glibenclamide": "glyburide",
    "frusemide": "furosemide",
    "lignocaine": "lidocaine",
    "ciclosporin": "cyclosporine",
    "rifampicin": "rifampin",
    "colecalciferol": "cholecalciferol",
    "pethidine": "meperidine",
    "isoprenaline": "isoproterenol",
    "sodium valproate": "valproic acid",
    "valproate sodium": "valproic acid",
    "valproate": "valproic acid",
    "amoxycillin": "amoxicillin",
    "cefalexin": "cephalexin",
    "cefalotin": "cephalothin",
    "cefazolin sodium": "cefazolin",
    "oestradiol": "estradiol",
    "levothyroxine sodium": "levothyroxine",
    "thyroxine": "levothyroxine",
    "hyoscine": "scopolamine",
    "hyoscine butylbromide": "butylscopolamine",
    "dicycloverine": "dicyclomine",
    "mesalazine": "mesalamine",
    "orciprenaline": "metaproterenol",
    "aciclovir": "acyclovir",
    "valaciclovir": "valacyclovir",
    "chlorphenamine": "chlorpheniramine",
    "dexchlorphenamine": "dexchlorpheniramine",
    "dosulepin": "dothiepin",
    "glyceryl trinitrate": "nitroglycerin",
    "phytomenadione": "phytonadione",
    "retinol": "vitamin a",
    "liquid paraffin": "mineral oil",
    "dimeticone": "dimethicone",
    "simeticone": "simethicone",
    "aluminium hydroxide": "aluminum hydroxide",
    "sennoside": "sennosides",
}

_SPELLING = [
    (re.compile(r"aluminium"), "aluminum"),
    (re.compile(r"sulph"), "sulf"),
    (re.compile(r"\boes"), "es"),
    (re.compile(r"caesium"), "cesium"),
]


def nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "")


def norm(s: str) -> str:
    """一般比對用：NFKC、小寫、合併空白。"""
    s = nfkc(s).lower()
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def has_cjk(s: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in s)


def clean_ingredient(piece: str) -> str:
    s = norm(piece)
    s = _PAREN_RE.sub(" ", s)
    s = _EQ_RE.sub(" ", s)
    s = _DOSE_RE.sub(" ", s)
    s = re.sub(r"[^a-z0-9\-\s'.]", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .-")
    # 純數字/單位殘渣
    if not s or re.fullmatch(rf"[\d\s.,]*{_UNIT}?", s, re.I):
        return ""
    return s


def split_ingredients(raw: str) -> list[str]:
    """'AMLODIPINE BESYLATE 5MG;;ATORVASTATIN CALCIUM 10MG' → ['amlodipine besylate', 'atorvastatin calcium']"""
    if not raw:
        return []
    s = nfkc(raw)
    s = _DOSE_RE.sub(" ", s)  # 先去劑量，避免 mg/ml 被 '/' 切開
    out: list[str] = []
    for piece in _SPLIT_RE.split(s):
        c = clean_ingredient(piece)
        if c and c not in out:
            out.append(c)
    return out


def strip_salt(name: str) -> str:
    toks = norm(name).split()
    if len(toks) <= 1:
        return " ".join(toks)
    keep = [toks[0]] + [t for t in toks[1:] if t not in SALT_WORDS]
    return " ".join(keep)


def canonical(name: str) -> str:
    """成分比對鍵：去鹽、英美拼字統一。"""
    s = strip_salt(clean_ingredient(name) or norm(name))
    for pat, rep in _SPELLING:
        s = pat.sub(rep, s)
    return s


def name_variants(name: str) -> list[str]:
    """送 DrugBank 搜尋時依序嘗試的名稱。"""
    base = clean_ingredient(name) or norm(name)
    cands = [base, canonical(base)]
    for c in list(cands):
        if c in ALIASES:
            cands.append(ALIASES[c])
    out: list[str] = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


def norm_atc(s: str) -> str:
    s = nfkc(s).upper().replace(" ", "")
    return s if s and ATC_ANY_RE.match(s) else ""


def title(s: str) -> str:
    return " ".join(w[:1].upper() + w[1:] for w in s.split())
