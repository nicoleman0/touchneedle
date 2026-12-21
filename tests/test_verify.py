"""Metadata comparison, status assignment, and the HTTP cache.

Nothing here touches the network: the Fetcher is always constructed offline,
and records are planted in the cache directly.
"""

import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from email.message import Message
from unittest import mock

from context import cc


def ref(raw="Smith, J. (2020) 'A study of prompt injection in language models', "
            "Journal of Things."):
    return cc.parse_entry(raw)


class TestTitleScore(unittest.TestCase):
    def test_identical_titles_score_one(self):
        self.assertEqual(cc.title_score("A paper about things",
                                        "A paper about things"), 1.0)

    def test_a_contained_title_scores_one(self):
        # A record that carries a subtitle the entry omits is still the same work.
        self.assertEqual(cc.title_score(
            "Attention is all you need",
            "Attention is all you need for machine translation tasks"), 1.0)

    def test_unrelated_titles_score_low(self):
        self.assertLess(cc.title_score(
            "A study of prompt injection in language models",
            "Quantum error correction thresholds in superconducting qubits"), 0.60)

    def test_empty_input_scores_zero(self):
        self.assertEqual(cc.title_score("", "A paper"), 0.0)


class TestAuthorPresent(unittest.TestCase):
    def test_surname_found_in_a_full_name_list(self):
        self.assertTrue(cc.author_present("Greshake", ["Kai Greshake", "Sahar Abdelnabi"]))

    def test_surname_absent(self):
        self.assertFalse(cc.author_present("Greshake", ["Ada Lovelace", "Alan Turing"]))

    def test_accents_do_not_defeat_the_match(self):
        self.assertTrue(cc.author_present("Öztürk", ["Mehmet Ozturk"]))

    def test_a_substring_of_another_surname_does_not_match(self):
        self.assertFalse(cc.author_present("Smith", ["Smithson, Jane"]))


class TestCheckMetadata(unittest.TestCase):
    def test_exact_record_verifies(self):
        r = ref()
        cc.check_metadata(r, "A study of prompt injection in language models",
                          ["Jane Smith"], "2020", "Crossref")
        self.assertEqual(r.status, "VERIFIED")

    def test_loose_title_match_is_partial_not_a_failure(self):
        r = cc.parse_entry(
            "Debenedetti, E. (2024) 'AgentDojo: A Dynamic Environment to Evaluate "
            "Attacks', NeurIPS.")
        cc.check_metadata(
            r, "AgentDojo: A Dynamic Environment for Evaluating Prompt Injection "
               "Attacks and Defenses", ["Edoardo Debenedetti"], "2024", "Crossref")
        self.assertEqual(r.status, "PARTIAL")
        self.assertTrue(any("partly matches" in n for n in r.notes))

    def test_a_different_title_is_a_mismatch(self):
        r = ref()
        cc.check_metadata(r, "Quantum error correction thresholds in "
                             "superconducting qubits", ["Jane Smith"], "2020", "Crossref")
        self.assertEqual(r.status, "MISMATCH")

    def test_right_title_wrong_authors_is_the_fabrication_signature(self):
        r = ref()
        cc.check_metadata(r, "A study of prompt injection in language models",
                          ["Ada Lovelace", "Alan Turing"], "2020", "Crossref")
        self.assertEqual(r.status, "MISMATCH")
        self.assertTrue(any("not among" in n for n in r.notes))

    def test_year_off_by_one_is_tolerated(self):
        # Preprint in one year, proceedings in the next -- routine, not an error.
        r = ref()
        cc.check_metadata(r, "A study of prompt injection in language models",
                          ["Jane Smith"], "2021", "Crossref")
        self.assertEqual(r.status, "VERIFIED")

    def test_year_off_by_more_than_one_is_a_mismatch(self):
        r = ref()
        cc.check_metadata(r, "A study of prompt injection in language models",
                          ["Jane Smith"], "2015", "Crossref")
        self.assertEqual(r.status, "MISMATCH")
        self.assertTrue(any("2020 vs 2015" in n for n in r.notes))

    def test_organisation_entries_skip_the_author_check(self):
        r = cc.parse_entry("Anthropic (2024) 'Model Context Protocol specification'.")
        cc.check_metadata(r, "Model Context Protocol specification", ["Some Person"],
                          "2024", "Crossref")
        self.assertEqual(r.status, "VERIFIED")

    def test_the_retrieved_record_is_recorded_as_evidence(self):
        r = ref()
        cc.check_metadata(r, "A study of prompt injection in language models",
                          ["Jane Smith"], "2020", "Crossref 10.1/x")
        self.assertTrue(any("Crossref 10.1/x" in e for e in r.evidence))


class TestSeverityOrdering(unittest.TestCase):
    def test_problem_statuses_sort_above_advisory_ones(self):
        for bad in cc.PROBLEM_STATUSES:
            for ok in ("PARTIAL", "LINK_MOVED", "UNVERIFIABLE", "VERIFIED"):
                with self.subTest(bad=bad, ok=ok):
                    self.assertLess(cc.SEVERITY[bad], cc.SEVERITY[ok])

    def test_partial_and_unverifiable_are_not_failures(self):
        self.assertNotIn("PARTIAL", cc.PROBLEM_STATUSES)
        self.assertNotIn("UNVERIFIABLE", cc.PROBLEM_STATUSES)


class TestOfflineVerify(unittest.TestCase):
    def test_offline_marks_entries_unverifiable_not_failed(self):
        # Absence of a lookup is not a finding against the citation.
        with tempfile.TemporaryDirectory() as tmp:
            f = cc.Fetcher(tmp, offline=True)
            r = cc.parse_entry("Smith, J. (2020) 'A paper', Journal. doi:10.1/x")
            cc.verify(r, f)
        self.assertEqual(r.status, "UNVERIFIABLE")
        self.assertNotIn(r.status, cc.PROBLEM_STATUSES)

    def test_an_entry_with_nothing_checkable_is_unverifiable(self):
        with tempfile.TemporaryDirectory() as tmp:
            # No quoted title and no academic container, so nothing routes to a
            # lookup -- this exercises the final branch without any network call.
            r = cc.parse_entry("Smith, J. (2020) An internal report held on file.")
            cc.verify(r, cc.Fetcher(tmp, offline=False))
        self.assertEqual(r.status, "UNVERIFIABLE")
        self.assertTrue(any("no DOI" in n for n in r.notes))


class TestOutagesAreNotFindings(unittest.TestCase):
    """The worst thing this tool can do is tell someone a correct citation is
    wrong. A lookup that never happened must never become evidence."""

    def plant(self, tmp, url, body="", ok=True, status=200, error=None):
        key = hashlib.sha256((url + "application/json").encode()).hexdigest() + ".json"
        with open(os.path.join(tmp, key), "w", encoding="utf-8") as fh:
            json.dump({"ok": ok, "status": status, "body": body,
                       "final_url": url, "error": error}, fh)

    def crossref_url(self, doi):
        import urllib.parse
        return f"https://api.crossref.org/works/{urllib.parse.quote(doi)}"

    def http_error(self, url, status):
        return cc.urllib.error.HTTPError(url, status, f"HTTP {status}", Message(), None)

    def test_a_rate_limited_crossref_does_not_condemn_the_doi(self):
        r = ref("Smith, J. (2020) 'A paper', Journal of Things. doi:10.1145/1234")
        url = self.crossref_url(r.doi)
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(cc.urllib.request, "urlopen",
                               side_effect=self.http_error(url, 429)):
            verdict = cc.verify_doi(r, cc.Fetcher(tmp))
        self.assertFalse(verdict)                 # no verdict, next route gets a turn
        self.assertNotEqual(r.status, "NOT_FOUND")
        self.assertTrue(any("could not be reached" in n for n in r.notes), r.notes)

    def test_a_404_from_crossref_still_condemns_the_doi(self):
        # The distinction the fix rests on: the server answered.
        r = ref("Smith, J. (2020) 'A paper', Journal of Things. doi:10.1000/nope")
        with tempfile.TemporaryDirectory() as tmp:
            self.plant(tmp, self.crossref_url(r.doi), ok=False, status=404,
                       error="HTTP 404")
            verdict = cc.verify_doi(r, cc.Fetcher(tmp))
        self.assertTrue(verdict)
        self.assertEqual(r.status, "NOT_FOUND")

    def test_a_silent_search_engine_is_named_and_withholds_the_verdict(self):
        import urllib.parse
        r = ref("Liu, Y. (2024) 'Formalizing and benchmarking prompt injection "
                "attacks and defenses', Proceedings of the USENIX Security Symposium.")
        q = urllib.parse.quote(r.title[:250])
        with tempfile.TemporaryDirectory() as tmp:
            self.plant(tmp, f"https://api.crossref.org/works?query.bibliographic={q}&rows=5",
                       body=json.dumps({"message": {"items": [
                           {"title": ["Something else entirely"],
                            "author": [{"given": "A", "family": "Other"}],
                            "issued": {"date-parts": [[2024]]}, "DOI": "10.1/x"}]}}))
            openalex_url = f"https://api.openalex.org/works?per-page=5&filter=title.search:{q}"
            with mock.patch.object(cc.urllib.request, "urlopen",
                                   side_effect=self.http_error(openalex_url, 429)):
                verdict = cc.verify_by_title(r, cc.Fetcher(tmp))
        self.assertFalse(verdict)
        self.assertNotEqual(r.status, "NOT_FOUND")
        self.assertTrue(any("OpenAlex" in n and "429" in n for n in r.notes), r.notes)

    def test_a_search_both_engines_answered_still_reports_not_found(self):
        import urllib.parse
        r = ref()
        q = urllib.parse.quote(r.title[:250])
        with tempfile.TemporaryDirectory() as tmp:
            self.plant(tmp, f"https://api.crossref.org/works?query.bibliographic={q}&rows=5",
                       body=json.dumps({"message": {"items": []}}))
            self.plant(tmp, f"https://api.openalex.org/works?per-page=5&filter=title.search:{q}",
                       body=json.dumps({"results": []}))
            verdict = cc.verify_by_title(r, cc.Fetcher(tmp))
        self.assertTrue(verdict)
        self.assertEqual(r.status, "NOT_FOUND")
        self.assertTrue(any("Crossref or OpenAlex" in n for n in r.notes), r.notes)

    def test_a_search_route_verdict_is_never_a_condemnation(self):
        # The invariant that replaced the old downgrade: whatever a searched
        # record disagrees about, the entry cannot leave this route condemned.
        import urllib.parse
        r = ref()
        q = urllib.parse.quote(r.title[:250])
        crossref_url = f"https://api.crossref.org/works?query.bibliographic={q}&rows=5"
        with tempfile.TemporaryDirectory() as tmp:
            self.plant(tmp, f"https://api.openalex.org/works?per-page=5&filter=title.search:{q}",
                       body=json.dumps({"results": [
                           {"display_name": r.title,
                            "authorships": [{"author": {"display_name": "Jane Smith"}}],
                            "publication_year": 2015}]}))
            with mock.patch.object(cc.urllib.request, "urlopen",
                                   side_effect=self.http_error(crossref_url, 429)):
                cc.verify_by_title(r, cc.Fetcher(tmp))
        self.assertNotIn(r.status, cc.PROBLEM_STATUSES)
        self.assertTrue(any("reprint or a duplicate record" in n for n in r.notes), r.notes)
        self.assertTrue(any("could not search Crossref" in n for n in r.notes), r.notes)

    def test_a_timeout_does_not_make_a_link_dead(self):
        r = cc.parse_entry("Example Corp (2024) 'A post'. "
                           "Available at: https://example.com/post")
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(cc.urllib.request, "urlopen",
                               side_effect=TimeoutError("timed out")):
            cc.verify_web(r, cc.Fetcher(tmp))
        self.assertEqual(r.status, "UNVERIFIABLE")

    def test_a_404_still_makes_a_link_dead(self):
        r = cc.parse_entry("Example Corp (2024) 'A post'. "
                           "Available at: https://example.com/gone")
        with tempfile.TemporaryDirectory() as tmp:
            key = hashlib.sha256(b"https://example.com/gone").hexdigest() + ".json"
            with open(os.path.join(tmp, key), "w", encoding="utf-8") as fh:
                json.dump({"ok": False, "status": 404, "body": "",
                           "final_url": r.url, "error": "HTTP 404"}, fh)
            cc.verify_web(r, cc.Fetcher(tmp))
        self.assertEqual(r.status, "LINK_DEAD")


class TestWebVerification(unittest.TestCase):
    def verify_page_title(self, page_title):
        r = cc.parse_entry(
            "Example Corp (2024) 'A useful article'. "
            "Available at: https://example.com/article"
        )
        with tempfile.TemporaryDirectory() as tmp:
            key = hashlib.sha256(r.url.encode()).hexdigest() + ".json"
            with open(os.path.join(tmp, key), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "ok": True,
                        "status": 200,
                        "body": f"<html><title>{page_title}</title></html>",
                        "final_url": r.url,
                        "error": None,
                    },
                    fh,
                )
            cc.verify_web(r, cc.Fetcher(tmp))
        return r

    def test_bot_interstitial_titles_are_partial_not_mismatches(self):
        titles = (
            "Just a moment…",
            "Attention Required! | Cloudflare",
            "Checking your browser",
            "Access denied",
            "403 Forbidden",
            "Are you a robot?",
            "Security check",
            "Please enable JavaScript",
        )
        for title in titles:
            with self.subTest(title=title):
                r = self.verify_page_title(title)
                self.assertEqual(r.status, "PARTIAL")
                self.assertTrue(any("block" in note.lower() for note in r.notes), r.notes)
                self.assertTrue(any(title.lower() in note.lower() for note in r.notes), r.notes)

    def test_genuine_page_title_mismatch_stays_a_mismatch(self):
        r = self.verify_page_title("Completely unrelated publication")
        self.assertEqual(r.status, "MISMATCH")
        self.assertTrue(any("mismatch" in note.lower() for note in r.notes), r.notes)


class TestSearchCandidates(unittest.TestCase):
    """A title search returns candidates, not the cited work. Only a candidate
    confident enough to *be* the work earns a metadata comparison."""

    plant = TestOutagesAreNotFindings.plant

    def search(self, tmp, r, title, authors, year=2024):
        import urllib.parse
        q = urllib.parse.quote(r.title[:250])
        self.plant(tmp, f"https://api.crossref.org/works?query.bibliographic={q}&rows=5",
                   body=json.dumps({"message": {"items": [
                       {"title": [title],
                        "author": [{"given": g, "family": f} for g, f in authors],
                        "issued": {"date-parts": [[year]]}, "DOI": "10.1/x"}]}}))
        self.plant(tmp, f"https://api.openalex.org/works?per-page=5&filter=title.search:{q}",
                   body=json.dumps({"results": []}))
        return cc.verify_by_title(r, cc.Fetcher(tmp))

    def test_a_near_neighbour_by_other_authors_is_not_a_mismatch(self):
        # The real case: a USENIX paper neither index covers, and Crossref
        # offers a different paper on the same subject. The search missed; the
        # citation is not thereby wrong.
        r = ref("Liu, Y. (2024) 'Formalizing and benchmarking prompt injection "
                "attacks and defenses', Proceedings of the USENIX Security Symposium.")
        with tempfile.TemporaryDirectory() as tmp:
            self.search(tmp, r, "Benchmarking prompt injection attacks and defenses "
                                "in language models", [("Eleena", "Mathew")])
        self.assertEqual(r.status, "NOT_FOUND")
        self.assertTrue(any("no confident match" in n for n in r.notes), r.notes)
        self.assertTrue(any("check this one by eye" in n for n in r.notes), r.notes)

    def test_a_matching_title_over_the_wrong_authors_is_not_found_not_mismatch(self):
        # On a search this is ambiguous: either the citation is fabricated, or
        # the search landed on a neighbour sharing the title -- which is what
        # happened to "Attention is all you need", a phrase that sits inside
        # book chapters that are not it. The report names the neighbour and
        # leaves the judgement to a person, rather than asserting a conflict.
        r = ref()
        with tempfile.TemporaryDirectory() as tmp:
            self.search(tmp, r, r.title, [("Eleena", "Mathew")], year=2020)
        self.assertEqual(r.status, "NOT_FOUND")
        self.assertTrue(any("closest" in n for n in r.notes), r.notes)

    def test_the_fabrication_signature_still_fires_on_an_identifier_lookup(self):
        # Where the record is the work by construction -- a DOI, an arXiv id --
        # a real title over the wrong authors remains exactly the signature this
        # tool exists to catch.
        r = ref()
        cc.check_metadata(r, r.title, ["Eleena Mathew"], "2020", "Crossref 10.1/x")
        self.assertEqual(r.status, "MISMATCH")
        self.assertTrue(any("not among" in n for n in r.notes), r.notes)

    def test_a_middling_title_with_the_cited_author_is_accepted(self):
        # Same author, title differing by a subtitle: the same work, described
        # loosely. Worth a glance, not an accusation.
        r = ref()
        with tempfile.TemporaryDirectory() as tmp:
            self.search(tmp, r, "Prompt injection in language models: a survey "
                                "of defences", [("Jane", "Smith")], year=2020)
        self.assertEqual(r.status, "PARTIAL")

    def test_an_organisation_entry_needs_the_stronger_title_match(self):
        # No author surname to corroborate with, so the title has to carry it.
        r = cc.parse_entry("Internet Engineering Task Force (2024) 'A study of "
                           "prompt injection in language models', Proceedings of IETF.")
        self.assertTrue(r.is_org)
        with tempfile.TemporaryDirectory() as tmp:
            self.search(tmp, r, "Prompt injection in language models: a survey "
                                "of defences", [("Jane", "Smith")])
        self.assertEqual(r.status, "NOT_FOUND")


class TestFetcherCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def plant(self, url, accept=None, body="cached body", age=0, *,
              ok=True, status=200, error=None, transient=None):
        key = hashlib.sha256((url + (accept or "")).encode()).hexdigest() + ".json"
        path = os.path.join(self.dir, key)
        os.makedirs(self.dir, exist_ok=True)
        rec = {"ok": ok, "status": status, "body": body,
               "final_url": url, "error": error}
        if transient is not None:
            rec["transient"] = transient
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(rec, fh)
        if age:
            os.utime(path, (time.time() - age, time.time() - age))
        return path

    def test_offline_returns_a_clean_miss_rather_than_reaching_out(self):
        rec = cc.Fetcher(self.dir, offline=True).get("https://example.com/never")
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["error"], "offline")

    def test_a_cached_record_is_served_even_offline(self):
        self.plant("https://example.com/x")
        rec = cc.Fetcher(self.dir, offline=True).get("https://example.com/x")
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["body"], "cached body")

    def test_legacy_arxiv_reference_uses_the_cached_atom_record(self):
        url = "http://export.arxiv.org/api/query?id_list=gr-qc/9310022&max_results=1"
        self.plant(url, accept="application/atom+xml", body=(
            '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
            '<title>An example observing log</title><author><name>R. Example</name></author>'
            '<published>1993-10-01T00:00:00Z</published></entry></feed>'
        ))
        ref = cc.parse_entry("Example, R. (1993) 'An example observing log', arXiv:gr-qc/9310022.")
        with mock.patch.object(cc.urllib.request, "urlopen",
                               side_effect=AssertionError("unexpected network request")) as opener:
            cc.verify(ref, cc.Fetcher(self.dir))
        opener.assert_not_called()
        self.assertEqual(ref.status, "VERIFIED")
        self.assertTrue(any("arXiv:gr-qc/9310022" in item for item in ref.evidence))

    def test_the_cache_key_includes_the_accept_header(self):
        self.plant("https://example.com/x", accept="application/json", body="json body")
        f = cc.Fetcher(self.dir, offline=True)
        self.assertEqual(f.get("https://example.com/x",
                               accept="application/json")["body"], "json body")
        self.assertFalse(f.get("https://example.com/x")["ok"])

    def test_a_record_past_the_ttl_is_not_served(self):
        self.plant("https://example.com/x", age=cc.CACHE_TTL + 60)
        rec = cc.Fetcher(self.dir, offline=True).get("https://example.com/x")
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["error"], "offline")

    def test_transient_cached_failure_is_retried(self):
        url = "https://example.com/transient"
        self.plant(url, ok=False, status=429, error="HTTP 429")
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b"fresh"
        response.headers = Message()
        response.status = 200
        response.geturl.return_value = url
        with mock.patch.object(cc.urllib.request, "urlopen", return_value=response) as opener:
            rec = cc.Fetcher(self.dir, delay=0).get(url)
        opener.assert_called_once()
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["body"], "fresh")

    def test_definitive_absence_remains_cached(self):
        url = "https://example.com/gone"
        self.plant(url, ok=False, status=404, error="HTTP 404")
        with mock.patch.object(cc.urllib.request, "urlopen") as opener:
            rec = cc.Fetcher(self.dir, delay=0).get(url)
        opener.assert_not_called()
        self.assertEqual(rec["status"], 404)

    def test_transient_failure_is_not_written(self):
        url = "https://example.com/unavailable"
        error = cc.urllib.error.HTTPError(url, 503, "Service Unavailable", Message(), None)
        with mock.patch.object(cc.urllib.request, "urlopen", side_effect=error):
            rec = cc.Fetcher(self.dir, delay=0).get(url)
        self.assertTrue(cc.lookup_failed(rec))
        self.assertEqual(os.listdir(self.dir), [])

    def test_the_user_agent_carries_the_version_and_a_contact_url(self):
        self.assertIn(cc.__version__, cc.UA)
        self.assertIn("http", cc.UA)

    def test_rate_limit_is_per_host(self):
        f = cc.Fetcher(self.dir, delay=0.4)
        with mock.patch.object(cc.time, "monotonic", side_effect=[100.0, 100.0,
                                                                     100.0, 100.0,
                                                                     100.1, 100.1]), \
             mock.patch.object(cc.time, "sleep") as sleep:
            f._wait_for_host("https://api.crossref.org/works/one")
            f._wait_for_host("https://api.openalex.org/works/one")
            f._wait_for_host("https://api.crossref.org/works/two")
        sleep.assert_called_once_with(mock.ANY)
        self.assertAlmostEqual(sleep.call_args.args[0], 0.3, places=6)

    def test_concurrent_same_url_has_one_request_and_a_valid_cache(self):
        calls = 0
        calls_lock = threading.Lock()

        class Response:
            status = 200
            headers = Message()

            def read(self, _max_bytes):
                return b"<html></html>"

            def geturl(self):
                return "https://example.com/same"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

        def open_url(_request, timeout):
            nonlocal calls
            self.assertEqual(timeout, 25)
            with calls_lock:
                calls += 1
            time.sleep(0.05)
            return Response()

        f = cc.Fetcher(self.dir, delay=0)
        with (mock.patch.object(cc.urllib.request, "urlopen", side_effect=open_url),
              cc.concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool):
            results = list(pool.map(lambda _: f.get("https://example.com/same"), range(2)))

        self.assertEqual(calls, 1)
        self.assertTrue(all(result["ok"] for result in results))
        self.assertEqual(f.get("https://example.com/same")["body"], "<html></html>")

    def test_different_hosts_can_reach_the_opener_together(self):
        opened = []
        opened_lock = threading.Lock()
        reached_together = threading.Barrier(2)
        barrier_passes = 0
        passes_lock = threading.Lock()

        class Response:
            status = 200
            headers = Message()

            def __init__(self, url):
                self.url = url

            def read(self, _max_bytes):
                return b"ok"

            def geturl(self):
                return self.url

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

        def open_url(request, timeout):
            nonlocal barrier_passes
            self.assertEqual(timeout, 25)
            with opened_lock:
                opened.append(request.full_url)
            try:
                reached_together.wait(timeout=0.1)
            except threading.BrokenBarrierError:
                pass
            else:
                with passes_lock:
                    barrier_passes += 1
            return Response(request.full_url)

        f = cc.Fetcher(self.dir, delay=0.2)
        with (mock.patch.object(cc.urllib.request, "urlopen", side_effect=open_url),
              cc.concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool):
            results = list(pool.map(f.get, ["https://one.example/a", "https://two.example/b"]))

        self.assertEqual(len(opened), 2)
        self.assertEqual(barrier_passes, 2)
        self.assertTrue(all(result["ok"] for result in results))


if __name__ == "__main__":
    unittest.main()
