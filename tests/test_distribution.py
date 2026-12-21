"""Small deterministic checks of CDFP parsing, caching and checkpoint recovery."""

import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import requests

from bio_datascraper.cdfp import (
    FAMILY_BASE, INDEX_URL, MENTIONED, PageCache, Scraper, match_key, parse_family,
)
from bio_datascraper.cli import output_paths
from bio_datascraper.dataset import run_dataset
from bio_datascraper.files import read_input, write_csv

ORCHIDS = FAMILY_BASE + "Orchidaceae.html"
OTHER = FAMILY_BASE + "Otheraceae.html"


def index_html(mapping):
    return ('<script id="plantFamiliesAndGeneraData" type="json">' +
            json.dumps(mapping) + "</script>").encode()


def family_html(records):
    return (f'<h1>Family</h1><div class="all_genera"><div class="genus_block">'
            f'<ol>{records}</ol></div></div>').encode()


ORCHID_HTML = family_html("""
<li class="species_record">
  <b><i>Paphiopedilum</i> <i>adductum</i></b> Asher.
  <b>Distribution:</b> Philippines.
  <b>Conservation status:</b> Endangered (IUCN).
  <span class="annotation native">Native.</span>
  <ul>
    <li class="infra_species_record">
      var. <b><i>anitum</i></b> (Golamco) Koop.;
      ≡ <i>Paphiopedilum anitum</i> Golamco.
      <b>Distribution:</b> Philippines.
      <b>Notes:</b> Part of the <i>Testgenus</i> <i>nested</i> species complex.
      <span class="annotation naturalized">Naturalized.</span>
      <span class="annotation invasive">Invasive.</span>
    </li>
  </ul>
</li>
<li class="species_record">
  <b><i>Testgenus spathulata</i></b> Author.
  = <i>Oldgenus spathulata</i> Author.
  = <i>Testgenus absent</i> Author.
  ≡ <i>Oldgenus speciosa</i> L. var. <i>minor</i> Author.
  ≠ <i>Testgenus misapplied</i> auct.
  ?= <i>Testgenus tentative</i> Author.
  = <i>?Testgenus probable</i> Author.
  = <i>Testgenus misuse</i> auct. non Author.
  <b>Distribution:</b> Philippines.
  <b>Notes:</b> <i>Testgenus citation</i>; = <i>Testgenus note</i>.
  <i>Testgenus parenta</i> × <i>Testgenus parentb</i>.
  <i>Testgenus ranked</i> (L.) Author ssp. <i>minor</i> is related.
  <span class="annotation not_native">Non-native.</span>
</li>
<li class="species_record">
  <b><i>Testgenus missing</i></b> Author.
  <b>Notes:</b> Native in another country.
  <b>DAO category:</b> Vulnerable.
</li>
<li class="species_record">
  <b><i>Testgenus ambiguous</i></b>
  <span class="annotation">Possibly native.</span>
</li>
<li class="species_record">
  <b><i>Testgenus cultivation</i></b>
  <span class="annotation cultivated">Cultivated, not naturalized.</span>
</li>
<li class="species_record">
  <b><i>Testgenus introduced</i></b>
  <b>Notes:</b> Compared with <i>Testgenus nested</i>.
  <span class="annotation">Not native.</span>
  <span class="annotation">Introduced.</span>
</li>
""")
OTHER_HTML = family_html("""
<li class="species_record">
  <b><i>Failgenus plant</i></b> Author.
  <span class="annotation native">Native.</span>
</li>
<li class="species_record">
  <b><i>Testgenus absent</i></b> Author.
  <span class="annotation native">Native.</span>
</li>
""")


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.headers = {}
        self.calls = []

    def get(self, url, timeout):
        self.calls.append(url)
        content = self.responses[url]
        if isinstance(content, Exception):
            raise content
        response = requests.Response()
        response.status_code = 200
        response._content = content
        response.url = url
        return response


def cache(directory, responses):
    session = FakeSession(responses)
    return PageCache(directory, delay=0, retries=1, session=session), session


class ScraperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.index = index_html({
            "Orchidaceae": ["Paphiopedilum", "Testgenus", "Oldgenus"],
            "Otheraceae": ["Failgenus", "Testgenus"],
        })

    def test_repository_output_paths(self):
        self.assertEqual(
            output_paths(Path("distribution_filled.csv")),
            (Path("data/output/distribution_filled.csv"),
             Path("data/logs/distribution_filled.lookup.csv"),
             Path("data/checkpoints/distribution_filled.state.sqlite3")),
        )
        custom_output = self.directory / "custom.csv"
        self.assertEqual(
            output_paths(custom_output),
            (custom_output, self.directory / "custom.lookup.csv", self.directory / "custom.state.sqlite3"),
        )

    def test_automatic_no_request(self):
        page_cache, session = cache(self.directory, {})
        scraper = Scraper(page_cache)
        for name in ("Paphiopedilum sp.", "Paphiopedilum SP", "Paphiopedilum SPP.",
                     "Orchidaceae hybrid", "Orchidaceae Hybrid"):
            self.assertEqual(scraper.lookup(name, "Paphiopedilum", "Orchidaceae").value, "N/A")
        self.assertEqual(session.calls, [])
        self.assertEqual(scraper.lookup("Missing name", "", "").status, "review")
        self.assertEqual(session.calls, [])

    def test_rank_synonyms_and_status(self):
        page = parse_family(ORCHID_HTML)
        self.assertEqual(page.direct[match_key("Paphiopedilum adductum Asher")][0].value, "native")
        variant = page.direct[match_key("Paphiopedilum adductum var. anitum")][0]
        self.assertEqual(variant.value, "naturalized, invasive")
        self.assertEqual(variant.original_status, "Naturalized. | Invasive.")
        self.assertEqual(page.synonyms[match_key("Paphiopedilum anitum")][0][0], variant)
        self.assertEqual(page.synonyms[match_key("Oldgenus speciosa var. minor")][0][0].name,
                         "Testgenus spathulata")
        for name in ("Testgenus misapplied", "Testgenus citation", "Testgenus note"):
            self.assertNotIn(match_key(name), page.synonyms)
            self.assertNotIn(match_key(name), page.direct)
        self.assertEqual(page.direct["testgenus spathulata"][0].value, "nonnative")
        self.assertEqual(page.direct["testgenus introduced"][0].value, "nonnative, introduced")
        self.assertEqual(page.direct["testgenus cultivation"][0].value, "cultivated, not naturalized")
        for name in ("testgenus ambiguous", "testgenus missing"):
            self.assertEqual(page.direct[name][0].value, "")
            self.assertTrue(page.direct[name][0].reason)

    def test_search_multiple_pages_and_disk_cache(self):
        page_cache, session = cache(self.directory, {
            INDEX_URL: self.index, ORCHIDS: ORCHID_HTML, OTHER: OTHER_HTML
        })
        scraper = Scraper(page_cache)
        result = scraper.lookup("Testgenus absent", "Testgenus", "Orchidaceae")
        self.assertEqual(result.value, "native")
        self.assertEqual(result.match_type, "direct")
        self.assertEqual(set(session.calls), {INDEX_URL, ORCHIDS, OTHER})
        result = scraper.lookup("Testgenus spathulata", "Testgenus", "Orchidaceae")
        self.assertEqual(result.value, "nonnative")
        self.assertEqual(len(session.calls), 3)
        result = scraper.lookup("Testgenus unknown", "Testgenus", "Orchidaceae")
        self.assertEqual(result.value, "not found")
        self.assertEqual(len(session.calls), 3)
        result = scraper.lookup("Paphiopedilum anitum", "", "Orchidaceae")
        self.assertEqual(result.match_type, "synonym")
        self.assertEqual(result.matched_name, "Paphiopedilum adductum var. anitum")
        self.assertEqual(result.synonym_name, "Paphiopedilum anitum")
        self.assertEqual(result.query_field, "Family")
        new_cache, new_session = cache(self.directory, {})
        result = Scraper(new_cache).lookup("Testgenus missing", "Testgenus", "Orchidaceae")
        self.assertEqual(result.status, "review")
        self.assertEqual(result.value, "")
        self.assertEqual(new_session.calls, [])
        self.assertEqual(new_cache.cache_hits, 3)

    def test_mentions_are_review_evidence_only(self):
        page_cache, _ = cache(self.directory, {
            INDEX_URL: self.index, ORCHIDS: ORCHID_HTML, OTHER: OTHER_HTML
        })
        scraper = Scraper(page_cache)
        for taxon, relationship in (
            ("Testgenus misapplied", "misapplied name"),
            ("Oldgenus speciosa", "name within an infraspecific taxon"),
            ("Testgenus note", "other mention"),
            ("Testgenus tentative", "tentative synonym"),
            ("Testgenus probable", "tentative synonym"),
            ("Testgenus misuse", "misapplied name"),
            ("Testgenus parenta", "hybrid parent"),
            ("Testgenus parentb", "hybrid parent"),
            ("Testgenus ranked", "name within an infraspecific taxon"),
        ):
            with self.subTest(taxon=taxon):
                result = scraper.lookup(taxon, "", "Orchidaceae")
                self.assertEqual(result.value, MENTIONED)
                self.assertEqual(result.status, "review")
                hit, = result.mention_evidence
                self.assertEqual(hit["entry"], "Testgenus spathulata")
                self.assertEqual(hit["url"], ORCHIDS)
                self.assertEqual(hit["relationship"], relationship)
                self.assertIn(taxon, hit["excerpt"])
        self.assertEqual(scraper.lookup("Testgenus misappl", "", "Orchidaceae").value, "not found")
        variant = scraper.lookup("Oldgenus speciosa var. minor", "", "Orchidaceae")
        self.assertEqual((variant.match_type, variant.value), ("synonym", "nonnative"))
        variant_mention = scraper.lookup("Testgenus ranked subsp. minor", "", "Orchidaceae")
        self.assertEqual(variant_mention.value, MENTIONED)
        self.assertIn("Testgenus ranked (L.) Author ssp. minor", variant_mention.mention_evidence[0]["excerpt"])
        self.assertEqual(scraper.lookup("Testgenus ranked var. minor", "", "Orchidaceae").value, "not found")
        nested = scraper.lookup("Testgenus nested", "", "Orchidaceae")
        self.assertEqual(nested.value, MENTIONED)
        self.assertEqual(
            [(hit["entry"], hit["relationship"]) for hit in nested.mention_evidence],
            [("Paphiopedilum adductum var. anitum", "species complex"),
             ("Testgenus introduced", "other mention")],
        )

    def test_recheck_only_saved_not_found_taxa(self):
        source = self.directory / "input.csv"
        output = self.directory / "output.csv"
        log = self.directory / "output.lookup.csv"
        state = self.directory / "output.sqlite3"
        header = ["Year", "App.", "Taxon", "Class", "Order", "Family", "Genus",
                  "Distribution (CO's Digital)", "Other", "DENR", "IUCN"]
        taxa = ["Testgenus note", "Testgenus note", "Testgenus unknown",
                "Paphiopedilum adductum", "Paphiopedilum sp.", "Testgenus missing", "Failgenus plant"]
        rows = [[str(n), "", name, "", "", "Orchidaceae", "", "", "N/A", "", "N/A"]
                for n, name in enumerate(taxa, 1)]
        rows[-1][5:7] = ["Otheraceae", "Failgenus"]
        write_csv(source, [header, *rows])
        original = source.read_bytes()
        old_page = ORCHID_HTML.replace(b"= <i>Testgenus note</i>.", b"")
        page_cache, _ = cache(self.directory / "pages", {
            INDEX_URL: self.index, ORCHIDS: old_page, OTHER: requests.Timeout("simulated")
        })
        run_dataset(source, output, log, state, Scraper(page_cache))
        _, before, _, _ = read_input(output)
        self.assertEqual([row[7] for row in before], ["not found", "not found", "not found", "native", "N/A", "", ""])
        with sqlite3.connect(state) as db:
            # Simulate a checkpoint written before the new evidence field existed.
            saved = dict(db.execute("SELECT taxon, result FROM results"))
            for key, value in saved.items():
                result = json.loads(value)
                result.pop("mention_evidence", None)
                saved[key] = json.dumps(result)
                db.execute("UPDATE results SET result=? WHERE taxon=?", (saved[key], key))

        page_cache.path(ORCHIDS).write_bytes(ORCHID_HTML)
        new_cache, new_session = cache(self.directory / "pages", {})
        scraper = Scraper(new_cache)
        counts = run_dataset(source, output, log, state, scraper, resume=True, recheck_not_found=True)
        self.assertEqual(counts, {"complete": 3, "review": 3, "pending": 1})
        self.assertEqual(scraper.lookups, 2)
        self.assertEqual(new_session.calls, [])
        self.assertEqual(new_cache.cache_hits, 2)
        new_header, after, _, _ = read_input(output)
        self.assertEqual(new_header, header)
        self.assertEqual(len(after), len(before))
        self.assertEqual([row[7] for row in after], [MENTIONED, MENTIONED, "not found", "native", "N/A", "", ""])
        self.assertEqual([row[:7] + row[8:] for row in after], [row[:7] + row[8:] for row in before])
        with sqlite3.connect(state) as db:
            updated = dict(db.execute("SELECT taxon, result FROM results"))
        for key, value in saved.items():
            if json.loads(value)["value"] != "not found":
                self.assertEqual(updated[key], value)
        with log.open(newline="") as handle:
            audit = list(csv.DictReader(handle))
        self.assertEqual(audit[0]["lookup_status"], "review")
        self.assertEqual(audit[0]["mention_evidence"], audit[1]["mention_evidence"])
        self.assertEqual(json.loads(audit[0]["mention_evidence"])[0]["entry"], "Testgenus spathulata")
        self.assertEqual(audit[0]["failure_history"], "")
        self.assertEqual(audit[1]["first_lookup_row"], "2")

        resume_cache, resume_session = cache(self.directory / "pages", {OTHER: OTHER_HTML})
        resumed = Scraper(resume_cache)
        self.assertEqual(run_dataset(source, output, log, state, resumed, resume=True), {"complete": 4, "review": 3})
        self.assertEqual(resumed.lookups, 1)
        self.assertEqual(resume_session.calls, [OTHER])
        self.assertEqual(source.read_bytes(), original)

    def test_unreadable_page_is_pending(self):
        page_cache, _ = cache(self.directory, {
            INDEX_URL: self.index, ORCHIDS: ORCHID_HTML, OTHER: b"<h1>Error</h1>"
        })
        result = Scraper(page_cache).lookup("Testgenus unknown", "Testgenus", "Orchidaceae")
        self.assertEqual(result.status, "pending")
        self.assertEqual(result.value, "")
        self.assertEqual(result.source_url, OTHER)
        self.assertFalse(page_cache.path(OTHER).exists())

    def test_failure_resume_and_full_row_preservation(self):
        source = self.directory / "input.csv"
        output = self.directory / "output.csv"
        log = self.directory / "output.lookup.csv"
        state = self.directory / "output.sqlite3"
        header = ["Year", "App.", "Taxon", "Class", "Order", "Family", "Genus",
                  "Distribution (CO's Digital)", "Other", "DENR", "IUCN"]

        def row(number, taxon, family, genus):
            return [str(number), "", taxon, "", "", family, genus, "", "N/A", "", "N/A"]

        rows = [
            row(1, "Failgenus plant", "Otheraceae", "Failgenus"),
            row(2, "Paphiopedilum sp.", "Orchidaceae", "Paphiopedilum"),
            row(3, "Paphiopedilum adductum", "Orchidaceae", "Paphiopedilum"),
            row(4, "Paphiopedilum adductum", "Orchidaceae", "Paphiopedilum"),
        ] + [row(n, "Paphiopedilum spp.", "Orchidaceae", "Paphiopedilum")
             for n in range(5, 5002)] + [
            row(5002, "Failgenus plant", "Otheraceae", "Failgenus")
        ]
        write_csv(source, [header, *rows])
        original_bytes = source.read_bytes()
        page_cache, session = cache(self.directory / "pages", {
            INDEX_URL: self.index, ORCHIDS: ORCHID_HTML, OTHER: requests.Timeout("simulated")
        })
        scraper = Scraper(page_cache)
        counts = run_dataset(source, output, log, state, scraper)
        self.assertEqual(counts, {"pending": 2, "complete": 5000})
        self.assertEqual(scraper.lookups, 4)
        self.assertEqual(session.calls.count(OTHER), 1)
        self.assertEqual(session.calls.count(ORCHIDS), 1)
        _, first_output, _, _ = read_input(output)
        self.assertEqual(first_output[0][7], "")
        self.assertEqual(first_output[-1][7], "")
        with sqlite3.connect(state) as db:
            scanned = db.execute("SELECT value FROM metadata WHERE key='rows_scanned'").fetchone()
            self.assertEqual(scanned, ("5002",))

        new_cache, new_session = cache(self.directory / "pages", {OTHER: OTHER_HTML})
        resumed = Scraper(new_cache)
        counts = run_dataset(source, output, log, state, resumed, resume=True)
        self.assertEqual(counts, {"complete": 5002})
        self.assertEqual(resumed.lookups, 1)
        self.assertEqual(new_session.calls, [OTHER])
        self.assertEqual(new_cache.cache_hits, 1)
        output_header, output_rows, _, _ = read_input(output)
        self.assertEqual(output_header, header)
        self.assertEqual(len(output_rows), len(rows))
        for before, after in zip(rows, output_rows):
            self.assertEqual(before[:7] + before[8:], after[:7] + after[8:])
        self.assertEqual(output_rows[0][7], "native")
        self.assertEqual(output_rows[-1][7], "native")
        self.assertEqual(output_rows[1][7], "N/A")
        self.assertEqual(output_rows[2][7], "native")
        self.assertEqual(output_rows[3][7], "native")
        self.assertEqual(source.read_bytes(), original_bytes)
        with log.open(newline="") as handle:
            audit = list(csv.DictReader(handle))
        self.assertEqual(len(audit), len(rows))
        self.assertEqual(audit[3]["first_lookup_row"], "4")
        self.assertEqual(audit[-1]["first_lookup_row"], "2")
        self.assertEqual(audit[0]["lookup_attempts"], "2")
        self.assertIn("Timeout: simulated", audit[0]["failure_history"])
        self.assertTrue(all(item["lookup_status"] == "complete" for item in audit))


if __name__ == "__main__":
    unittest.main()
