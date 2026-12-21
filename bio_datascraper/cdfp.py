"""CDFP search, HTTP caching, taxon parsing and distribution lookup."""

import hashlib
import json
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from .files import atomic_write

INDEX_URL = "https://www.philippineplants.org/index.html"
FAMILY_BASE = "https://www.philippineplants.org/Families/"
AUTO_NA = re.compile(r"\b(?:sp|spp|hybrid)\b", re.I)
NAME = re.compile(r"^([A-Za-z][A-Za-z-]*)\s+(?:(×|[xX])\s*)?([A-Za-z][A-Za-z-]*)\b")
RANK = re.compile(r"\b(subsp\.?|ssp\.?|subspecies|var\.?|variety|subvar\.?|forma|form|f\.)\s+([a-z][a-z-]*)\b", re.I)
RANK_NAMES = {
    "subsp": "subsp.", "ssp": "subsp.", "subspecies": "subsp.",
    "var": "var.", "variety": "var.", "subvar": "subvar.",
    "f": "forma", "form": "forma", "forma": "forma",
}
# A rank can follow a short scientific author citation in an entry. Keep the
# original wording for excerpts while comparing the normalized rank and epithet.
INFRASPECIFIC_SUFFIX = re.compile(
    r"\s+(?:(?:\([^();:!?]+\)|(?-i:[A-Z][A-Za-z.-]*)|ex|in|de|van|von|et|&)\s+)*"
    + RANK.pattern,
    re.I,
)
FIELD = re.compile(r"^(?:distribution|notes?|conservation status|DAO category|natural hybrid)\s*:", re.I)
STATUS = (
    r"non[-\s‐‑–]*native|not\s+native|not\s+naturali[sz]ed|"
    r"not\s+spontaneous|native|naturali[sz]ed|introduced|invasive|"
    r"cultivated|cryptogenic|endemic|casual|adventive|alien|exotic|escaped"
)
STATUS_LIST = re.compile(
    rf"^(?:{STATUS})(?:\s*(?:[,;/.&]|\band\b)\s*(?:{STATUS}))*[.]?$", re.I
)
RECORD_CLASSES = {"species_record", "infra_species_record"}


def clean(text):
    return " ".join(text.split())


def taxon_key(text):
    return clean(text).casefold()


def rank_name(text):
    return RANK_NAMES[text.casefold().rstrip(".")]


def scientific_name(text, *, allow_author_rank=False):
    """Return the scientific name at the beginning, excluding author citations."""
    text = clean(text)
    match = NAME.match(text)
    if not match:
        return ""
    genus, hybrid, epithet = match.groups()
    name = f"{genus} {'× ' if hybrid else ''}{epithet}"
    tail = text[match.end():]
    if allow_author_rank:
        # Scientific names may contain an author between species and rank.
        rank = RANK.search(tail.split(";")[0])
        if rank and rank.group(1).casefold() == "f." and (
            rank.group(2)[0].isupper() or rank.group(2).casefold() in {"ex", "in", "et"}
        ):
            rank = None
    else:
        rank = RANK.match(tail.lstrip())
    if rank:
        name += f" {rank_name(rank.group(1))} {rank.group(2)}"
    return name


def match_key(text):
    return taxon_key(scientific_name(text, allow_author_rank=True) or text)


class RetryableFailure(Exception):
    def __init__(self, url, reason):
        self.url = url
        super().__init__(reason)


class PageCache:
    def __init__(self, directory, delay=1.0, timeout=25.0, retries=3, session=None):
        self.directory = Path(directory)
        self.delay = delay
        self.timeout = timeout
        self.retries = retries
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": "CDFP-plant-trade-research/1.0"})
        self.last_request = None
        self.requests = 0
        self.cache_hits = 0
        self.failures = {}

    def path(self, url):
        return self.directory / (hashlib.sha256(url.encode()).hexdigest() + ".html")

    def load(self, url, parse):
        if url in self.failures:
            raise RetryableFailure(url, self.failures[url])
        path = self.path(url)
        if path.exists():
            try:
                value = parse(path.read_bytes())
            except (ValueError, OSError) as exc:
                print(f"Invalid cache for {url}: {exc}; downloading again.", file=sys.stderr)
            else:
                self.cache_hits += 1
                return value
        reason = ""
        for attempt in range(self.retries):
            if self.last_request is not None:
                time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            self.requests += 1
            try:
                response = self.session.get(url, timeout=self.timeout)
                response.raise_for_status()
                value = parse(response.content)
                atomic_write(path, lambda handle: handle.write(response.content))
                return value
            except (requests.RequestException, ValueError, OSError) as exc:
                reason = f"{type(exc).__name__}: {exc}"
                if attempt + 1 < self.retries:
                    time.sleep(min(2 ** attempt, 8))
        self.failures[url] = f"{self.retries} attempts failed: {reason}"
        raise RetryableFailure(url, self.failures[url])


def parse_index(html):
    soup = BeautifulSoup(html, "html.parser")
    data = soup.find(id="plantFamiliesAndGeneraData")
    if data is None:
        raise ValueError("CDFP search index is missing")
    families = json.loads(data.get_text() or data.string or "")
    if not isinstance(families, dict) or not families:
        raise ValueError("CDFP search index is empty or malformed")
    lookup = defaultdict(list)
    for family, terms in families.items():
        if not isinstance(terms, list) or not all(isinstance(t, str) for t in terms):
            raise ValueError("CDFP search index has an unexpected format")
        url = FAMILY_BASE + quote(family, safe="") + ".html"
        for term in (family, *terms):
            key = taxon_key(term)
            if url not in lookup[key]:
                lookup[key].append(url)
    return lookup


def own_text(element, record):
    """Text belonging to this record, including inline elements but excluding subrecords."""
    return clean(" ".join(
        str(node) for node in element.descendants
        if isinstance(node, NavigableString) and not isinstance(node, Comment)
        and node.find_parent("li") is record
    ))


def own_tags(record, name=None, **kwargs):
    return (tag for tag in record.find_all(name, **kwargs) if tag.find_parent("li") is record)


def nomenclature_nodes(record):
    """Return the name and nomenclature nodes preceding the labelled fields."""
    for child in record.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, Tag):
            if child.name in ("ul", "ol") or "annotation" in child.get("class", []):
                break
            value = own_text(child, record)
            if child.name in ("b", "strong") and FIELD.match(value):
                break
        yield child


def listed_synonyms(record):
    # CDFP explicitly distinguishes = and ≡ synonyms from ≠ misapplied names.
    nodes = list(nomenclature_nodes(record))
    synonyms = []
    for index, node in enumerate(nodes):
        if not isinstance(node, Tag) or not index:
            continue
        if node.name not in ("i", "em") and node.find(["i", "em"]) is None:
            continue
        previous_index = index - 1
        while previous_index > 0 and isinstance(nodes[previous_index], NavigableString) and not str(nodes[previous_index]).strip():
            previous_index -= 1
        preceding = nodes[previous_index]
        preceding_text = own_text(preceding, record) if isinstance(preceding, Tag) else str(preceding)
        if not preceding_text.rstrip().endswith(("=", "≡")):
            continue
        if re.search(r"\?\s*[=≡]\s*$", preceding_text):
            continue
        # Names and rank epithets can occupy separate italic elements. Parse
        # the contiguous name, then stop at the author citation that follows.
        following = " ".join(
            own_text(part, record) if isinstance(part, Tag) else str(part) for part in nodes[index:]
        )
        # Bound the citation before looking for a rank after the species author.
        # Otherwise a variety can be mistaken for a synonym of the whole species.
        clause = re.split(r"[,;=≡≠]|(?<=\.)\s+(?=[A-Z][a-z]+\s+[a-z]+\b)", following, 1)[0]
        if re.search(r"\?|\bauct\.?\s+non\b|\b(?:possibly|probably|tentative|uncertain)\b", clause, re.I):
            continue
        name = scientific_name(clause, allow_author_rank=True)
        if name:
            synonyms.append(name)
    return tuple(dict.fromkeys(synonyms))


def classification(record):
    # Distribution annotations live inside each species or infraspecies record.
    # Genus-level annotations, IUCN/DAO fields, citations and notes are outside this query.
    raw = [own_text(tag, record) for tag in own_tags(record, class_="annotation")]
    raw = [value for value in raw if value]
    if not raw:
        # Some entries have no terminal annotation. Accept an explicit label in
        # the Distribution field when it is itself a complete classification.
        parts = []
        in_distribution = False
        for child in record.children:
            if isinstance(child, Comment):
                continue
            if isinstance(child, Tag):
                if child.name in ("ul", "ol"):
                    break
                value = own_text(child, record)
                if child.name in ("b", "strong") and FIELD.match(value):
                    if in_distribution:
                        break
                    in_distribution = value.casefold().startswith("distribution:")
                    if in_distribution:
                        parts.append(value.split(":", 1)[1])
                    continue
            else:
                value = str(child)
            if in_distribution:
                parts.append(value)
        value = clean(" ".join(parts))
        if STATUS_LIST.fullmatch(value):
            raw = [value]
        else:
            # Recognize complete classification sentences in the distribution
            # field, while ignoring its geographic descriptions.
            raw = [part for part in re.split(r"(?<=[.])\s+", value) if STATUS_LIST.fullmatch(part)]
    if not raw:
        return "", "", "Matched record has no explicit distribution classification"

    labels = []
    for wording in raw:
        value = wording.strip().strip("()").rstrip(".").strip()
        if not STATUS_LIST.fullmatch(value):
            return "", " | ".join(raw), f"Unrecognized or ambiguous distribution annotation: {wording}"
        value = re.sub(r"\b(?:non[-\s‐‑–]*native|not\s+native)\b", "nonnative", value, flags=re.I)
        labels.append(value.lower())
    return ", ".join(labels), " | ".join(raw), ""


@dataclass(frozen=True)
class Entry:
    name: str
    synonyms: tuple
    value: str
    original_status: str
    reason: str
    text: str


MENTIONED = "mentioned — status unresolved"


def mention_relationship(before, after):
    """Describe the immediate wording. The excerpt is authoritative for review."""
    if re.match(r"\s*(?:auct\.?\s+non|auct\b)", after, re.I) or re.search(
        r"(?:≠|misidentified as)\s*$", before, re.I
    ):
        return "misapplied name"
    if re.search(r"(?:\?\s*[=≡]|[=≡]\s*\?)\s*$", before) or re.search(
        r"\b(?:possibly|probably|perhaps|may be|might be)\s+(?:a\s+)?synonym of\s*$", before, re.I
    ):
        return "tentative synonym"
    if re.search(r"[=≡]\s*$", before) and re.search(r"\?", re.split(r"[,;=≡≠]", after, 1)[0]):
        return "tentative synonym"
    if INFRASPECIFIC_SUFFIX.match(after):
        return "name within an infraspecific taxon"
    if re.search(r"×\s*$", before) or re.match(r"\s*×", after):
        return "hybrid parent"
    if re.match(r"^[^;:!?]{0,65}\bspecies complex\b", after, re.I):
        return "species complex"
    if re.search(r"synonym of\s*$", before, re.I):
        return "synonym discussed in notes"
    return "other mention"


class FamilyPage:
    def __init__(self, entries):
        self.entries = entries
        self.direct = defaultdict(list)
        self.synonyms = defaultdict(list)
        for entry in entries:
            self.direct[match_key(entry.name)].append(entry)
            for synonym in entry.synonyms:
                self.synonyms[match_key(synonym)].append((entry, synonym))

    def mentions(self, key, url):
        base = NAME.match(key)
        if not base:
            return
        rank = RANK.match(key[base.end():].lstrip())
        # The query key uses canonical ranks, while the checklist may spell a
        # rank differently or place an author between the species and rank.
        pattern = re.compile(r"(?<![\w-])" + re.escape(base.group()) + r"(?![\w-])", re.I)
        for entry in self.entries:
            for hit in pattern.finditer(entry.text):
                end = hit.end()
                if rank:
                    occurrence = INFRASPECIFIC_SUFFIX.match(entry.text, end)
                    if not occurrence or (
                        rank_name(occurrence.group(1)), occurrence.group(2).casefold()
                    ) != (rank_name(rank.group(1)), rank.group(2).casefold()):
                        continue
                    end = occurrence.end()
                before = entry.text[max(0, hit.start() - 100):hit.start()]
                after = entry.text[end:end + 140]
                yield {
                    "entry": entry.name, "url": url,
                    "relationship": mention_relationship(before, after),
                    "excerpt": before + entry.text[hit.start():end] + after,
                }


def parse_family(html):
    soup = BeautifulSoup(html, "html.parser")
    container = soup.select_one(".all_genera")
    if container is None or soup.find("h1") is None:
        raise ValueError("CDFP family checklist structure is missing")
    records = container.select("li.species_record, li.infra_species_record")
    if not records:
        raise ValueError("CDFP checklist contains no readable species records")
    entries = []
    parent_names = {}
    for record in records:
        heading = next(own_tags(record, ["b", "strong"]), None)
        if heading is None:
            raise ValueError("CDFP species record has no scientific name heading")
        heading_text = own_text(heading, record)
        if "infra_species_record" in record.get("class", []):
            parent = record.find_parent("li", class_=lambda c: c and bool(RECORD_CLASSES.intersection(c.split())))
            parent_name = parent_names.get(id(parent))
            prefix = []
            for child in record.children:
                if child is heading:
                    break
                if isinstance(child, NavigableString) and not isinstance(child, Comment):
                    prefix.append(str(child))
            rank = RANK.search(clean(" ".join(prefix) + " " + heading_text))
            if not parent_name or rank is None:
                # Some records can contain an already fully expanded name.
                name = scientific_name(heading_text, allow_author_rank=True)
                if not name or not RANK.search(name):
                    raise ValueError("CDFP infraspecific record lacks a readable parent/rank")
            else:
                name = f"{parent_name} {rank_name(rank.group(1))} {rank.group(2)}"
        else:
            name = scientific_name(heading_text, allow_author_rank=True)
            if not name:
                # Unnamed or otherwise unusual records are not species-name matches.
                # Failing closed prevents a false 'not found' if the markup changed.
                raise ValueError(f"Unreadable scientific name heading: {heading_text!r}")
        parent_names[id(record)] = name
        value, raw, reason = classification(record)
        entries.append(Entry(name, listed_synonyms(record), value, raw, reason, own_text(record, record)))
    return FamilyPage(entries)


@dataclass
class Result:
    query: str = ""
    query_field: str = ""
    source_url: str = ""
    matched_name: str = ""
    match_type: str = ""
    synonym_name: str = ""
    original_status: str = ""
    value: str = ""
    status: str = "review"
    reason: str = ""
    attempts: int = 1
    failure_history: str = ""
    mention_evidence: list = field(default_factory=list)


class Scraper:
    def __init__(self, cache):
        self.cache = cache
        self.index = None
        self.pages = {}
        self.lookups = 0

    def lookup(self, taxon, genus, family):
        self.lookups += 1
        if AUTO_NA.search(taxon):
            return Result(value="N/A", status="complete", match_type="automatic",
                          reason="Standalone sp, spp, or hybrid in Taxon")
        query_field = "Genus" if genus.strip() else "Family"
        query = clean(genus if genus.strip() else family)
        result = Result(query=query, query_field=query_field)
        if not taxon.strip():
            result.reason = "Missing Taxon"
            return result
        if not query or taxon_key(query) == "n/a":
            result.reason = f"Missing or unusable {query_field} lookup field"
            return result

        try:
            if self.index is None:
                self.index = self.cache.load(INDEX_URL, parse_index)
            urls = list(self.index.get(taxon_key(query), []))
            # The homepage's mapping is maintained separately from taxon entries.
            # For an unindexed genus, inspect the supplied family's page as well.
            if query_field == "Genus" and not urls and family.strip():
                urls = list(self.index.get(taxon_key(family), []))
            if not urls:
                result.source_url = INDEX_URL
                result.value = "not found"
                result.status = "complete"
                result.reason = "No relevant family page in the CDFP search index"
                return result

            direct, synonyms = [], []
            key = match_key(taxon)
            for url in urls:
                if url not in self.pages:
                    self.pages[url] = self.cache.load(url, parse_family)
                page = self.pages[url]
                direct.extend((url, entry, "") for entry in page.direct.get(key, []))
                synonyms.extend((url, entry, alias) for entry, alias in page.synonyms.get(key, []))
            result.source_url = " | ".join(urls)
            matches = direct or synonyms
            if not matches:
                result.mention_evidence = [
                    hit for url in urls for hit in self.pages[url].mentions(key, url)
                ]
                if result.mention_evidence:
                    result.value = MENTIONED
                    result.match_type = "mention"
                    result.reason = "Taxon mentioned without a confirmed match at the requested rank"
                    return result
                result.value = "not found"
                result.status = "complete"
                result.reason = "No accepted name, confirmed synonym or mention on relevant pages"
                return result

            # Duplicate identical entries are harmless. Distinct accepted names or
            # competing classifications require review instead of guessing.
            result.match_type = "direct" if direct else "synonym"
            result.matched_name = " | ".join(dict.fromkeys(e.name for _, e, _ in matches))
            result.synonym_name = " | ".join(dict.fromkeys(alias for _, _, alias in matches if alias))
            result.original_status = " | ".join(dict.fromkeys(e.original_status for _, e, _ in matches if e.original_status))
            if len({(match_key(e.name), e.value, e.reason) for _, e, _ in matches}) > 1:
                result.reason = "Conflicting matching records; manual review required"
                return result
            entry = matches[0][1]
            result.value = entry.value
            result.status = "complete" if entry.value else "review"
            result.reason = entry.reason
            return result
        except RetryableFailure as exc:
            result.source_url = exc.url
            result.status = "pending"
            result.reason = str(exc)
            return result
