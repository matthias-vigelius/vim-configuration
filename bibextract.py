#!/usr/bin/env python3
"""
bibextract - identify DjVu/PDF books and papers, write BibTeX, optionally rename files.

All file processing is local (djvulibre, poppler, tesseract). Only extracted
identifiers (ISBN, DOI, arXiv id) and title/author strings are sent to open
services: Open Library, Google Books, Crossref, arXiv.

Usage:
    bibextract.py [DIR]                 # dry run: show what was found and the proposed names
    bibextract.py [DIR] --rename        # also rename files: "[QA377] Author - Title (Year).djvu"
    bibextract.py [DIR] --code msc      # prefix with the main MSC code instead (or lcc+msc, none)
    bibextract.py [DIR] --undo          # revert the renames of the last --rename run

State is kept in DIR/.bibextract/ (lookup cache, results, rename log).
The BibTeX file is written to DIR/library.bib (change with --bib).
"""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

EXTS = {".djvu", ".djv", ".pdf"}
UA = "bibextract/1.0 (personal library tool; python-urllib)"
STATE = ".bibextract"
CONF_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3}
BOOK_TYPES = {"book", "monograph", "edited-book", "reference-book", "book-set", "book-series"}

VERBOSE = False


def log(*a):
    if VERBOSE:
        print("   ", *a, file=sys.stderr)


# --------------------------------------------------------------------------- local extraction

def run(cmd, timeout=180):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return r.stdout.decode("utf-8", "replace")
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        log("command failed:", cmd[0], e)
        return ""


def is_djvu(path):
    return path.suffix.lower() in (".djvu", ".djv")


def page_count(path):
    if is_djvu(path):
        out = run(["djvused", "-e", "n", str(path)]).strip()
        return int(out) if out.isdigit() else 0
    m = re.search(r"^Pages:\s+(\d+)", run(["pdfinfo", str(path)]), re.M)
    return int(m.group(1)) if m else 0


def page_text(path, first, last):
    if last < first or first < 1:
        return ""
    if is_djvu(path):
        return run(["djvutxt", f"--page={first}-{last}", str(path)])
    return run(["pdftotext", "-q", "-f", str(first), "-l", str(last), str(path), "-"])


def metadata_text(path):
    if is_djvu(path):
        return run(["djvused", "-e", "print-meta", str(path)])
    return run(["pdfinfo", str(path)]) + "\n" + run(["pdfinfo", "-meta", str(path)])


def pdf_meta_field(meta, field):
    m = re.search(rf"^{field}:\s+(.+)$", meta, re.M)
    return m.group(1).strip() if m else ""


def tesseract_langs():
    out = run(["tesseract", "--list-langs"])
    have = {l.strip() for l in out.splitlines()[1:] if l.strip() and l.strip() != "osd"}
    pref = [l for l in ("eng", "deu", "fra") if l in have]
    return "+".join(pref or sorted(have))


def ocr_pages(path, pages, langs):
    texts = []
    with tempfile.TemporaryDirectory(prefix="bibextract-") as tmp:
        for p in pages:
            if is_djvu(path):
                img = Path(tmp) / f"p{p}.pnm"
                run(["ddjvu", "-format=pnm", f"-page={p}", "-scale=300", str(path), str(img)])
            else:
                base = Path(tmp) / f"p{p}"
                run(["pdftoppm", "-r", "300", "-gray", "-png", "-singlefile",
                     "-f", str(p), "-l", str(p), str(path), str(base)])
                img = base.with_suffix(".png")
            if img.exists():
                texts.append(run(["tesseract", str(img), "stdout", "-l", langs]))
                img.unlink()
    return "\n".join(texts)


def sha1(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------- identifiers

def isbn10_ok(s):
    if not re.fullmatch(r"\d{9}[\dX]", s):
        return False
    total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s))
    return total % 11 == 0


def isbn13_ok(s):
    if not re.fullmatch(r"97[89]\d{10}", s):
        return False
    return sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s)) % 10 == 0


def isbn10_to_13(s):
    core = "978" + s[:9]
    check = (10 - sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core)) % 10) % 10
    return core + str(check)


def norm_isbn(raw):
    """Return a valid ISBN-13 from a raw digit string, or None."""
    s = re.sub(r"[^\dXx]", "", raw.replace("O", "0").replace("o", "0")).upper()
    if s.startswith(("978", "979")) and len(s) >= 13 and isbn13_ok(s[:13]):
        return s[:13]
    if len(s) >= 10 and isbn10_ok(s[:10]):
        return isbn10_to_13(s[:10])
    return None


SEP = r"[\s‐-―\-]"
RE_ISBN_KW = re.compile(rf"ISBN(?:{SEP}?1[03])?[\s:.#]*((?:[\dXxOo]{SEP}?){{9,16}}[\dXx])", re.I)
RE_ISBN13_BARE = re.compile(rf"(?<![\d-])97[89](?:{SEP}?\d){{10}}(?![\d-])")
RE_ISBN10_HYPH = re.compile(r"(?<![\d-])\d{1,5}-\d{1,7}-\d{1,7}-[\dX](?![\d-])")
RE_DOI = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9<>]+)")
RE_ARXIV = re.compile(r"arXiv:\s?(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?", re.I)


def find_isbns(text, strict=False):
    found = []
    for m in RE_ISBN_KW.finditer(text):
        found.append(norm_isbn(m.group(1)))
    for m in RE_ISBN13_BARE.finditer(text):
        found.append(norm_isbn(m.group(0)))
    if not strict:
        for m in RE_ISBN10_HYPH.finditer(text):
            if len(re.sub(r"\D", "", m.group(0))) >= 9:
                found.append(norm_isbn(m.group(0)))
    return [i for i in dict.fromkeys(found) if i]


def find_isbns_filename(name):
    out = find_isbns(name, strict=True)
    for m in re.finditer(r"(?<![\dA-Za-z])(97[89]\d{10}|\d{9}[\dXx])(?![\dA-Za-z])", name):
        i = norm_isbn(m.group(1))
        if i:
            out.append(i)
    return list(dict.fromkeys(out))


def find_dois(text):
    out = []
    for m in RE_DOI.finditer(text):
        d = m.group(1).rstrip(".,;:)>]").split("<")[0]
        if len(d) > 8:
            out.append(d)
    return list(dict.fromkeys(out))


def find_arxiv(text):
    return list(dict.fromkeys(m.group(1) for m in RE_ARXIV.finditer(text)))


# --------------------------------------------------------------------------- text similarity

STOP = set("""the and for with von und der die das des with from into its their an a of on in to by at
introduction edition second third fourth fifth revised volume vol part series press publishing
publisher university inc ltd verlag books book""".split())


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def toks(s):
    return [w for w in norm(s).split() if len(w) > 2 and w not in STOP]


def surname(name):
    name = (name or "").strip()
    if "," in name:
        return name.split(",")[0].strip()
    parts = [p for p in name.split() if p.rstrip(".").lower() not in ("jr", "sr", "ii", "iii", "iv")]
    if not parts:
        return name
    i = len(parts) - 1
    while i > 0 and parts[i - 1].lower() in ("van", "von", "de", "der", "den", "du", "la", "le", "di", "da", "ter"):
        i -= 1
    return " ".join(parts[i:])


def coverage(title, hay):
    t = toks(title)
    return sum(w in hay for w in t) / len(t) if t else 0.0


def author_hit(rec, hay):
    for a in (rec.get("authors") or []) + (rec.get("editors") or []):
        sn = norm(surname(a)).split()
        if sn and sn[-1] in hay and len(sn[-1]) > 2:
            return True
    return False


def plausible(rec, hay, pages):
    if not rec or not rec.get("title"):
        return False
    if pages > 60 and rec.get("type") in ("article", "inproceedings", "incollection"):
        return False   # a DOI of a cited paper inside a book
    cov = coverage(rec["title"], hay)
    return cov >= 0.75 or (cov >= 0.4 and author_hit(rec, hay))


# --------------------------------------------------------------------------- network

class Net:
    def __init__(self, cache_file, mailto=None, offline=False, delay=1.0):
        self.cache_file = cache_file
        self.cache = json.loads(cache_file.read_text()) if cache_file.exists() else {}
        self.mailto, self.offline, self.delay, self.last = mailto, offline, delay, 0.0
        self.dead = set()   # hosts that keep rate-limiting us: skipped for the rest of the run

    def save(self):
        self.cache_file.write_text(json.dumps(self.cache))

    def get(self, url, as_json=True):
        if url in self.cache:
            return self.cache[url]
        host = urllib.parse.urlsplit(url).hostname
        if self.offline or host in self.dead:
            return None
        ua = UA + (f" (mailto:{self.mailto})" if self.mailto and "crossref" in url else "")
        req = urllib.request.Request(url, headers={"User-Agent": ua})
        for attempt in range(3):
            wait = self.delay - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            try:
                log("GET", url)
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read().decode("utf-8", "replace")
                data = json.loads(raw) if as_json else raw
                self.cache[url] = data
                self.save()
                return data
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    self.cache[url] = None
                    self.save()
                    return None
                log("HTTP", e.code, url)
                if e.code not in (429, 500, 502, 503, 504):
                    return None
                if attempt >= 1:
                    print(f"    {host} keeps refusing (HTTP {e.code}); skipping it for this run", file=sys.stderr)
                    self.dead.add(host)
                    return None
                time.sleep(5)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
                log("network error:", e)
                time.sleep(3)
            finally:
                self.last = time.time()
        return None


def year_of(s):
    m = re.search(r"(1[5-9]\d\d|20\d\d)", str(s or ""))
    return m.group(1) if m else ""


def dedupe_names(names):
    seen, out = set(), []
    for n in names:
        k = norm(n)
        if n and k not in seen:
            seen.add(k)
            out.append(n.strip())
    return out


def rec(**kw):
    base = dict(type="book", title="", subtitle="", authors=[], editors=[], year="", publisher="",
                isbn="", doi="", journal="", volume="", number="", pages="", series="", url="", source="")
    base.update({k: v for k, v in kw.items() if v})
    base["authors"], base["editors"] = dedupe_names(base["authors"]), dedupe_names(base["editors"])
    return base


def names_from_by_statement(by):
    """'Uri M. Ascher, Robert M.M. Mattheij, Robert D. Russell.' -> list of names (best effort)."""
    by = re.split(r";|\btranslated\b|\bwith a\b|\bforeword\b|\[", by or "", flags=re.I)[0]
    by = re.sub(r"^\s*(by|edited by|ed\. by)\s+", "", by, flags=re.I).strip(" .")
    out = []
    for n in re.split(r",\s*(?:and\s+)?|\s+and\s+|\s*&\s*", by):
        n = n.strip(" .")
        words = n.split()
        if not (re.fullmatch(r"[A-Z][\w.'\- ]{2,40}", n) and 2 <= len(words) <= 5):
            continue
        if any(w[0].islower() and w not in ("van", "von", "de", "der", "den", "du", "la", "le", "di", "da")
               for w in words):
            continue
        if re.search(r"universit|institut|college|department|school|laborator|press\b|inc\b|ltd\b|"
                     r"corporation|academy|center|centre", n, re.I):
            continue
        out.append(n)
    return out


def ol_isbn(net, isbn):
    d = net.get(f"https://openlibrary.org/api/books?bibkeys=ISBN:{isbn}&format=json&jscmd=data")
    r = (d or {}).get(f"ISBN:{isbn}")
    if not r:
        return None
    authors = [a.get("name", "") for a in r.get("authors", [])]
    by = names_from_by_statement(r.get("by_statement"))
    if len(by) > len(authors):
        authors = by
    return rec(title=r.get("title"), subtitle=r.get("subtitle"), authors=authors,
               publisher=(r.get("publishers") or [{}])[0].get("name", ""),
               year=year_of(r.get("publish_date")), isbn=isbn, source="openlibrary")


def gb_isbn(net, isbn):
    d = net.get(f"https://www.googleapis.com/books/v1/volumes?q=isbn:{isbn}")
    for it in (d or {}).get("items", []):
        v = it.get("volumeInfo", {})
        ids = {x.get("identifier") for x in v.get("industryIdentifiers", [])}
        if isbn in ids or not ids:
            return rec(title=v.get("title"), subtitle=v.get("subtitle"), authors=v.get("authors", []),
                       publisher=v.get("publisher"), year=year_of(v.get("publishedDate")),
                       isbn=isbn, source="googlebooks")
    return None


CR_TYPES = {"journal-article": "article", "proceedings-article": "inproceedings",
            "book-chapter": "incollection", "book-section": "incollection", "book-part": "incollection",
            "posted-content": "misc", "report": "techreport", "dissertation": "phdthesis"}


def cr_to_rec(m):
    def names(lst):
        return [(" ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name", ""))
                for a in lst or []]
    date = None
    for k in ("published-print", "issued", "published-online", "created"):
        dp = (m.get(k) or {}).get("date-parts")
        if dp and dp[0] and dp[0][0]:
            date = dp[0][0]
            break
    typ = m.get("type", "")
    return rec(type="book" if typ in BOOK_TYPES else CR_TYPES.get(typ, "misc"),
               title=(m.get("title") or [""])[0], subtitle=(m.get("subtitle") or [""])[0],
               authors=names(m.get("author")), editors=names(m.get("editor")),
               year=str(date or ""), publisher=m.get("publisher", ""),
               isbn=(m.get("ISBN") or [""])[0].replace("-", ""), doi=m.get("DOI", ""),
               journal=(m.get("container-title") or [""])[0] if typ not in BOOK_TYPES else "",
               series=(m.get("container-title") or [""])[0] if typ in BOOK_TYPES else "",
               volume=m.get("volume"), number=m.get("issue"), pages=m.get("page"),
               source="crossref")


def cr_doi(net, doi):
    d = net.get("https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="/:;()"))
    return cr_to_rec(d["message"]) if d and d.get("message") else None


def cr_isbn(net, isbn):
    d = net.get(f"https://api.crossref.org/works?filter=isbn:{isbn}&rows=5")
    items = ((d or {}).get("message") or {}).get("items") or []
    items = [m for m in items if m.get("type") in BOOK_TYPES]
    return cr_to_rec(items[0]) if items else None


def arxiv(net, aid):
    raw = net.get(f"https://export.arxiv.org/api/query?id_list={urllib.parse.quote(aid)}", as_json=False)
    if not raw:
        return None
    ns = {"a": "http://www.w3.org/2005/Atom", "x": "http://arxiv.org/schemas/atom"}
    try:
        e = ET.fromstring(raw).find("a:entry", ns)
    except ET.ParseError:
        return None
    if e is None or e.find("a:title", ns) is None:
        return None
    doi = e.findtext("x:doi", "", ns)
    return rec(type="misc", title=" ".join(e.findtext("a:title", "", ns).split()),
               authors=[a.findtext("a:name", "", ns) for a in e.findall("a:author", ns)],
               year=year_of(e.findtext("a:published", "", ns)), doi=doi,
               url=f"https://arxiv.org/abs/{aid}", journal=e.findtext("x:journal_ref", "", ns),
               source="arxiv", number=aid)


def merge(recs):
    recs = [r for r in recs if r and r.get("title")]
    if not recs:
        return None
    # Open Library / Google give the edition year of the ISBN; Crossref sometimes the online date
    recs.sort(key=lambda r: (r["source"] == "crossref", not r["authors"], not r["year"], not r["publisher"]))
    out = dict(recs[0])
    for r in recs[1:]:
        for k, v in r.items():
            if not out.get(k) and v:
                out[k] = v
    # author lists are often truncated to the first author: take the longest one of the same book
    for r in recs:
        if len(r["authors"]) > len(out["authors"]) and coverage(r["title"], set(toks(out["title"]))) >= 0.6:
            out["authors"] = r["authors"]
    out["source"] = "+".join(dict.fromkeys(r["source"] for r in recs))
    return out


def lookup_isbn(net, isbn):
    r = merge([ol_isbn(net, isbn), gb_isbn(net, isbn), cr_isbn(net, isbn)])
    if r:
        r["isbn"] = isbn
    return r


def title_search(net, query, hay, pages, year_hint, title=None, author=None):
    q = urllib.parse.quote(query)
    cands = []
    if title:
        aq = f"&author={urllib.parse.quote(author)}" if author else ""
        d = net.get(f"https://openlibrary.org/search.json?title={urllib.parse.quote(title)}{aq}&limit=8"
                    "&fields=title,subtitle,author_name,first_publish_year,publisher")
        for doc in (d or {}).get("docs", []):
            cands.append(rec(title=doc.get("title"), subtitle=doc.get("subtitle"),
                             authors=doc.get("author_name", []), year=str(doc.get("first_publish_year") or ""),
                             publisher=(doc.get("publisher") or [""])[0], source="openlibrary-search"))
    d = net.get(f"https://api.crossref.org/works?query.bibliographic={q}&rows=8")
    for m in ((d or {}).get("message") or {}).get("items") or []:
        r = cr_to_rec(m)
        if pages > 60 and r["type"] != "book":
            continue
        cands.append(r)
    d = net.get(f"https://openlibrary.org/search.json?q={q}&limit=8"
                "&fields=title,subtitle,author_name,first_publish_year,publisher")
    for doc in (d or {}).get("docs", []):
        cands.append(rec(title=doc.get("title"), subtitle=doc.get("subtitle"),
                         authors=doc.get("author_name", []), year=str(doc.get("first_publish_year") or ""),
                         publisher=(doc.get("publisher") or [""])[0], source="openlibrary-search"))
    best, best_score = None, 0.0
    for r in cands:
        cov = coverage(r["title"], hay)
        ah = author_hit(r, hay)
        score = 0.7 * cov + (0.3 if ah else 0) + (0.05 if year_hint and r["year"] == year_hint else 0)
        score -= 0.02 * max(0, 3 - len(toks(r["title"])))   # very short titles match too easily
        if score > best_score:
            best, best_score = r, score
    if not best:
        return None, "none"
    conf = "medium" if best_score >= 0.9 else "low" if best_score >= 0.55 else "none"
    return best, conf


# --------------------------------------------------------------------------- classification (LCC, MSC)

def isbn13_to_10(s):
    if not s or not s.startswith("978") or len(s) != 13:
        return None
    core = s[3:12]
    c = (11 - sum((10 - i) * int(d) for i, d in enumerate(core)) % 11) % 11
    return core + ("X" if c == 10 else str(c))


def denorm_lcc(c):
    """Open Library search form 'QA-0372.00000000.B42 1965' -> 'QA372 .B42 1965'."""
    m = re.match(r"([A-Z]{1,3})-0*(\d+)\.(\d*?)0*(?:[ .](.*))?$", c)
    if not m:
        return c
    out = m.group(1) + m.group(2) + ("." + m.group(3) if m.group(3) else "")
    return out + (" ." + m.group(4).lstrip(".") if m.group(4) else "")


def pick_lcc(codes, year=""):
    good = [c.strip() for c in codes or [] if re.match(r"^[A-Z]{1,3}\s?\d", c.strip())
            and not re.search(r"\d-\d", c) and not c.startswith(("AS", "Z"))]   # ranges, report series
    if not good:
        return ""
    # prefer a full call number (with author cutter), ideally of the same edition year
    good.sort(key=lambda c: (not re.search(r"\.[A-Z]", c), not (year and year in c), -len(c)))
    return good[0]


def lcc_lookup(net, r):
    if r.get("isbn"):
        d = net.get(f"https://openlibrary.org/api/books?bibkeys=ISBN:{r['isbn']}&format=json&jscmd=data")
        c = ((d or {}).get(f"ISBN:{r['isbn']}") or {}).get("classifications", {})
        lcc = pick_lcc(c.get("lc_classifications"), r["year"])
        if lcc:
            return lcc
    people = r["authors"] or r["editors"]
    aq = f"&author={urllib.parse.quote(surname(people[0]))}" if people else ""
    d = net.get(f"https://openlibrary.org/search.json?title={urllib.parse.quote(r['title'])}{aq}"
                "&fields=title,lcc&limit=10")
    codes = []
    for doc in (d or {}).get("docs", []):
        if coverage(r["title"], set(toks(doc.get("title", "")))) >= 0.75:
            codes += [denorm_lcc(c) for c in doc.get("lcc", [])]
    return pick_lcc(codes, r["year"])


def zb_search(net, query):
    d = net.get("https://api.zbmath.org/v1/document/_search?" +
                urllib.parse.urlencode({"search_string": query, "page": 0, "results_per_page": 10}))
    return (d or {}).get("result") or []


def msc_lookup(net, r):
    """Return (list of MSC codes, primary first; zbMATH id)."""
    def ok(hit, min_cov):
        return hit.get("msc") and coverage(r["title"], set(toks(hit["title"]["title"] or ""))) >= min_cov
    hits = []
    if r.get("isbn"):
        hits = [h for h in zb_search(net, f"en:{isbn13_to_10(r['isbn']) or r['isbn']}") if ok(h, 0.6)]
    if not hits:
        title = re.sub(r"[&|()\"*!:]", " ", r["title"])
        people = r["authors"] or r["editors"]
        q = f"ti:{title}" + (f" & au:{surname(people[0])}" if people else "") + " & dt:b"
        hits = [h for h in zb_search(net, q) if ok(h, 0.75)]
    if not hits:
        return [], ""
    def year(h):
        return str(((h.get("source") or {}).get("book") or [{}])[0].get("year") or "")
    hits.sort(key=lambda h: (year(h) != r["year"], -len(h["msc"])))
    return [m["code"] for m in hits[0]["msc"]], hits[0].get("identifier", "")


def classify(net, res):
    r = res.get("record")
    if r:
        r["lcc"] = lcc_lookup(net, r)
        r["msc"], r["zbl"] = msc_lookup(net, r)
    res["classified"] = True


# --------------------------------------------------------------------------- per-file analysis

def filename_query(stem):
    s = re.sub(r"Anna.s\s*(Archive|Ar\w*)?", " ", stem)
    s = re.sub(r"\b[0-9a-f]{32}\b", " ", s)
    s = re.sub(r"\bisbn(1[03])?\b|\b97[89]\d{10}\b|\b\d{9}[\dXx]\b", " ", s, flags=re.I)
    s = re.sub(r"\(Eds?\.\)|-1$", " ", s)
    s = re.sub(r"[_\-–—()\[\],;]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()[:200]


def parse_filename(stem):
    """Guess (title, first author surname) from common shadow-library naming schemes."""
    s = re.sub(r"\s*-1$", "", stem.replace("_", " "))
    if " -- " in s:                                   # Title (Series -- Authors -- ... -- Anna's Archive
        parts = s.split(" -- ")
        title = re.sub(r"\s*\([^)]*$", "", parts[0])
        authors = parts[1] if len(parts) > 1 else ""
    elif " - " in s:                                  # (Series) Author - Title-Publisher (Year)
        s = re.sub(r"^\([^)]*\)\s*", "", s)
        authors, rest = s.split(" - ", 1)
        title = re.sub(r"\s*-(?=[A-Z])(?:[^-()]|-(?:Verlag|Wesley|Hill|Interscience|Heinemann|Hall))*"
                       r"(\(\d{4}\))?\s*$", "", rest)       # "-Publisher (Year)"
        title = re.sub(r"\s*\(\d{4}\)\s*$", "", title)
    else:
        return "", ""
    authors = re.sub(r"\(Eds?\.\)", "", authors)
    first = re.split(r",(?=\s*[A-Z][a-z])| and |;| & ", authors)[0].strip()
    first = re.sub(r"\b[A-Z]\.\s*", "", first).strip()      # drop initials
    sn = surname(first) if first else ""
    if "," in authors and " " not in authors.split(",")[0].strip():   # "Bellman R., Kalaba R." / "Stratton, Julius"
        sn = authors.split(",")[0].split()[0]
    title = re.split(r"\s*:\s*|\s{2,}", title)[0].strip()       # drop subtitle
    return title, sn


def year_hint_of(stem):
    m = re.findall(r"\((1[5-9]\d\d|20\d\d)\)", stem) or re.findall(r"\b(1[5-9]\d\d|20\d\d)\b", stem)
    return m[-1] if m else ""


def analyze(path, net, langs, use_ocr):
    n = page_count(path)
    meta = metadata_text(path)
    title_pages = page_text(path, 1, min(n, 6))
    front = page_text(path, 1, min(n, 15))
    back = page_text(path, n - 1, n) if n > 15 else ""
    cands = []   # (kind, value, origin)

    def add(kind, values, origin):
        for v in values:
            cands.append((kind, v, origin))

    add("doi", find_dois(meta), "metadata")
    add("isbn", find_isbns(meta), "metadata")
    add("isbn", find_isbns(front), "text")
    add("doi", find_dois(front), "text")
    add("arxiv", find_arxiv(meta + front), "text")

    ocr_used = False
    sparse = len(front.strip()) < 500
    if use_ocr and langs and n and (sparse or not cands):
        print("    OCR of the first pages (no usable text layer)..." if sparse else
              "    no identifier in text layer, OCR of the first pages...", file=sys.stderr)
        ocr_front = ocr_pages(path, range(1, min(n, 8) + 1), langs)
        ocr_back = ocr_pages(path, range(max(9, n - 1), n + 1), langs) if n > 10 else ""
        ocr_used = True
        add("isbn", find_isbns(ocr_front), "ocr")
        add("doi", find_dois(ocr_front), "ocr")
        add("arxiv", find_arxiv(ocr_front), "ocr")
        add("isbn", find_isbns(ocr_back), "ocr-back")
        title_pages += "\n" + ocr_front
    add("isbn", find_isbns_filename(path.name), "filename")
    add("isbn", find_isbns(back), "back-cover")

    hay = set(toks(path.stem + " " + meta + " " + title_pages))
    seen, tried = set(), []
    for kind, val, origin in cands:
        if (kind, val) in seen:
            continue
        seen.add((kind, val))
        r = {"isbn": lookup_isbn, "doi": cr_doi, "arxiv": arxiv}[kind](net, val)
        ok = plausible(r, hay, n)
        tried.append(f"{kind}:{val}({origin}){'' if r else ' not found'}{' rejected' if r and not ok else ''}")
        log(tried[-1], "->", r and r.get("title"))
        if ok:
            conf = "high" if origin in ("metadata", "text", "ocr") else "medium"
            return dict(record=r, confidence=conf, method=f"{kind.upper()} {val} ({origin})",
                        tried=tried, pages=n, ocr=ocr_used)

    # fallback: title/author search
    queries = []
    ftitle, fauthor = parse_filename(path.stem)
    fq = filename_query(path.stem)
    if ftitle and len(toks(ftitle)) >= 1:
        queries.append((f"{ftitle} {fauthor}", ftitle, fauthor))
    if len(toks(fq)) >= 2:
        queries.append((fq, None, None))
    if not is_djvu(path):
        mt = (pdf_meta_field(meta, "Title") + " " + pdf_meta_field(meta, "Author")).strip()
        if len(toks(mt)) >= 2:
            queries.append((mt, pdf_meta_field(meta, "Title"), surname(pdf_meta_field(meta, "Author"))))
    if not queries:
        lines = [l.strip() for l in title_pages.splitlines() if len(l.strip()) > 3][:12]
        queries.append((" ".join(lines)[:200], None, None))
    yh = year_hint_of(path.stem)
    for q, qt, qa in queries:
        if not q.strip():
            continue
        r, conf = title_search(net, q, hay, n, yh, qt, qa)
        tried.append(f"title-search '{q[:60]}' -> {conf}")
        if r and conf != "none":
            if yh and r["source"] == "openlibrary-search":
                r["year"] = yh   # first_publish_year is not edition specific
            return dict(record=r, confidence=conf, method="title search", tried=tried, pages=n, ocr=ocr_used)
    return dict(record=None, confidence="none", method="", tried=tried, pages=n, ocr=ocr_used)


# --------------------------------------------------------------------------- naming / bibtex

def clean_title(t):
    t = re.sub(r"\s+", " ", t or "").strip()
    t = re.sub(r"\s*\([^()]*\b[Ss]eries\b[^()]*\)$", "", t)      # "(IEEE Press Series on ...)"
    return t[:1].upper() + t[1:]


def lcc_class(lcc):
    """'QC20.7.D5 H93 2000' -> 'QC20.7', 'QA377 .P76 1984' -> 'QA377'."""
    m = re.match(r"([A-Z]{1,3})\s?(\d+(?:\.\d+)?)", lcc or "")
    return m.group(1) + m.group(2) if m else ""


def msc_main(codes):
    """Primary topical MSC code: skip form codes like 35-01 (textbook) or 65-02 (monograph)."""
    topical = [c for c in codes or [] if not re.search(r"-0\d$", c)]
    return (topical or codes or [""])[0]


def name_code(r, which):
    lcc, msc = lcc_class(r.get("lcc")), msc_main(r.get("msc"))
    if which == "lcc":
        return lcc
    if which == "msc":
        return msc
    if which == "lcc+msc":
        return " ".join(x for x in (lcc, msc) if x)
    if which == "lcc-or-msc":
        return lcc or msc
    return ""


def target_name(r, ext, code=""):
    people = r["authors"] or r["editors"]
    sn = [surname(a) for a in people if a]
    who = (sn[0] + " et al.") if len(sn) > 3 else ", ".join(sn)
    parts = []
    code = name_code(r, code)
    if who:
        parts.append(who)
    parts.append(clean_title(r["title"]))
    name = " - ".join(parts)
    if r["year"]:
        name += f" ({r['year']})"
    name = name.replace(":", " -").replace("/", "-").replace("\\", "-")
    name = re.sub(r'[\x00-\x1f*?"<>|]', "", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if code:
        name = f"[{code}] {name}"
    while len(name.encode()) > 200:
        name = name[:-1]
    return name.strip(" .") + ext.lower()


def bib_escape(s):
    return re.sub(r"([&%$#_])", r"\\\1", str(s))


def bib_key(r, used):
    sn = norm(surname((r["authors"] or r["editors"] or ["anon"])[0])).replace(" ", "")
    tw = (toks(r["title"]) or ["untitled"])[0]
    base = f"{sn}{r['year']}{tw}"
    key, i = base, 0
    while key in used:
        i += 1
        key = base + "abcdefghijklmnopqrstuvwxyz"[(i - 1) % 26]
    used.add(key)
    return key


def bib_entry(r, fname, used):
    f = {}
    if r["authors"]:
        f["author"] = " and ".join(r["authors"])
    if r["editors"]:
        f["editor"] = " and ".join(r["editors"])
    title = clean_title(r["title"])
    if r["subtitle"] and r["subtitle"].lower() not in title.lower():
        title += ": " + clean_title(r["subtitle"])
    f["title"] = title
    for k in ("journal", "series", "volume", "number", "pages", "publisher", "year", "isbn", "doi", "url",
              "lcc", "zbl"):
        if r.get(k):
            f[k] = r[k]
    if r.get("msc"):
        f["msc"] = ", ".join(r["msc"])
    if r["source"] == "arxiv":
        f["eprint"], f["archiveprefix"] = r["number"], "arXiv"
        f.pop("number", None)
    f["file"] = fname
    body = ",\n".join(f"  {k:<9} = {{{bib_escape(v)}}}" for k, v in f.items())
    return f"@{r['type']}{{{bib_key(r, used)},\n{body}\n}}\n"


# --------------------------------------------------------------------------- main

def undo(directory, state):
    logf = state / "renames.jsonl"
    if not logf.exists():
        sys.exit("nothing to undo")
    entries = [json.loads(l) for l in logf.read_text().splitlines() if l.strip()]
    if not entries:
        sys.exit("nothing to undo")
    last = entries[-1]["run"]
    for e in reversed([e for e in entries if e["run"] == last]):
        new, old = directory / e["new"], directory / e["old"]
        if new.exists() and not old.exists():
            new.rename(old)
            print(f"restored  {e['old']}")
        else:
            print(f"SKIPPED   {e['new']} (missing, or original name taken)")
    logf.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries if e["run"] != last))


def main():
    global VERBOSE
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", nargs="?", default=".", help="folder with .djvu/.pdf files (default: .)")
    ap.add_argument("--rename", action="store_true", help="actually rename files (default: dry run)")
    ap.add_argument("--min-confidence", choices=["low", "medium", "high"], default="medium",
                    help="minimum confidence for renaming (default: medium)")
    ap.add_argument("--code", choices=["lcc", "msc", "lcc+msc", "lcc-or-msc", "none"], default="lcc",
                    help="classification code to prefix file names with, e.g. '[QA377] ...' (default: lcc)")
    ap.add_argument("--bib", help="BibTeX output file (default: DIR/library.bib)")
    ap.add_argument("--no-ocr", action="store_true", help="never run tesseract")
    ap.add_argument("--offline", action="store_true", help="use only cached lookups")
    ap.add_argument("--refresh", action="store_true", help="re-analyse files already processed")
    ap.add_argument("--mailto", help="e-mail for Crossref's 'polite pool' (optional)")
    ap.add_argument("--undo", action="store_true", help="revert renames of the last --rename run")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    VERBOSE = a.verbose

    directory = Path(a.dir).resolve()
    state = directory / STATE
    state.mkdir(exist_ok=True)
    if a.undo:
        return undo(directory, state)

    net = Net(state / "cache.json", a.mailto, a.offline)
    results_f = state / "results.json"
    results = json.loads(results_f.read_text()) if results_f.exists() else {}
    langs = "" if a.no_ocr else tesseract_langs()
    if not a.no_ocr and not langs:
        print("warning: no tesseract language data found; OCR disabled", file=sys.stderr)

    files = sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in EXTS)
    hashes = {}
    for i, p in enumerate(files, 1):
        print(f"[{i}/{len(files)}] {p.name[:100]}", file=sys.stderr)
        h = sha1(p)
        hashes[p] = h
        if h in results and not a.refresh and (results[h].get("classified") or a.offline):
            continue
        if h in results and not a.refresh:
            continue   # identified before, only needs classification (done below)
        res = analyze(p, net, langs, not a.no_ocr)
        res["original_name"] = p.name
        results[h] = res
        results_f.write_text(json.dumps(results, indent=1, ensure_ascii=False))
    for p in files:
        res = results[hashes[p]]
        if not res.get("classified"):
            classify(net, res)
            results_f.write_text(json.dumps(results, indent=1, ensure_ascii=False))

    # plan renames
    run_id = time.strftime("%Y%m%dT%H%M%S")
    taken = {p.name for p in files}
    first_of_hash, plan = {}, []
    print()
    for p in files:
        h = hashes[p]
        res = results[h]
        r, conf = res["record"], res["confidence"]
        tag = f"[{conf:<6}]"
        if h in first_of_hash:
            print(f"{tag} DUPLICATE of '{first_of_hash[h].name}':  {p.name}")
            continue
        first_of_hash[h] = p
        if not r:
            print(f"{tag} NOT IDENTIFIED:  {p.name}\n          tried: {'; '.join(res['tried']) or '-'}")
            continue
        new = target_name(r, p.suffix, a.code)
        cls = "  ".join(x for x in (r.get("lcc") and f"LCC {r['lcc']}",
                                     r.get("msc") and "MSC " + " ".join(r["msc"])) if x)
        print(f"{tag} {res['method']}  [{r['source']}]\n          {p.name}\n       -> {new}"
              + (f"\n          {cls}" if cls else ""))
        if CONF_RANK[conf] < CONF_RANK[a.min_confidence] or new == p.name:
            continue
        if new in taken:
            stem, ext = new[: -len(p.suffix)], p.suffix.lower()
            k = 2
            while f"{stem} [{k}]{ext}" in taken:
                k += 1
            new = f"{stem} [{k}]{ext}"
        taken.discard(p.name)
        taken.add(new)
        plan.append((p, new))

    current = {p: p.name for p in files}
    if a.rename and plan:
        with open(state / "renames.jsonl", "a") as logf:
            for p, new in plan:
                target = directory / new
                if target.exists():
                    print(f"SKIP (exists): {new}")
                    continue
                p.rename(target)
                current[p] = new
                logf.write(json.dumps({"run": run_id, "old": p.name, "new": new}, ensure_ascii=False) + "\n")
        print(f"\nRenamed {len(plan)} file(s). Undo with: {Path(sys.argv[0]).name} '{directory}' --undo")
    elif plan:
        print(f"\nDry run: {len(plan)} file(s) would be renamed (confidence >= {a.min_confidence}). "
              "Run again with --rename to do it.")

    # bibtex for everything identified, with the current file names
    used, entries = set(), []
    for p in files:
        h = hashes[p]
        if first_of_hash.get(h) is not p or not results[h]["record"]:
            continue
        if CONF_RANK[results[h]["confidence"]] < CONF_RANK["low"]:
            continue
        e = bib_entry(results[h]["record"], current[p], used)
        if results[h]["confidence"] == "low":
            e = "% LOW CONFIDENCE (title search), please check\n" + e
        entries.append(e)
    bib = Path(a.bib) if a.bib else directory / "library.bib"
    bib.write_text("\n".join(entries))
    print(f"Wrote {len(entries)} BibTeX entries to {bib}")


if __name__ == "__main__":
    main()
