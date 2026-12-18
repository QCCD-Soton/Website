"""Fetch group publications from ORCID and OpenAlex into data/publications.json.

Reads the ORCID iD of every current member from content/people/*.md, collects
their works from the ORCID public API, fills in authors, journal and
open-access links from OpenAlex, removes duplicates and writes the result
newest first. Only papers the group leader is an author of are kept, so a
member's work from before they joined isn't listed, and arXiv preprints are
left out (they are listed by hand in content/preprints.yml). Works with no
authors are left out too: ORCID never gives authors, so these are works with no
DOI that OpenAlex knows, such as conference abstracts imported from Scopus,
whose only link is a Scopus page that needs a login. Uses only the Python
standard library.

Run from the repository root:  python scripts/fetch_publications.py
"""

import json
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PEOPLE_DIR = ROOT / "content" / "people"
SITE_FILE = ROOT / "content" / "site.yml"
OUTPUT = ROOT / "data" / "publications.json"

# OpenAlex asks API users to identify themselves; requests with an email get a faster pool.
CONTACT = "qccd-website@users.noreply.github.com"
USER_AGENT = f"qccd-website (mailto:{CONTACT})"


def get_json(url, headers=None):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def front_matter_value(text, key):
    """Value of a simple `key: value` line in a file's front matter, or None."""
    match = re.match(r"---\n(.*?)\n---", text, re.S)
    if not match:
        return None
    line = re.search(rf"^{key}:[ \t]*([^#\n]*)", match.group(1), re.M)
    value = line.group(1).strip().strip("\"'") if line else ""
    return value or None


def current_people():
    """(name, ORCID iD, group) of every current member with an ORCID iD."""
    people = []
    for path in sorted(PEOPLE_DIR.glob("*.md")):
        if path.name.startswith("example-"):
            continue  # the template to copy, not a person
        text = path.read_text(encoding="utf-8")
        orcid = front_matter_value(text, "orcid")
        group = front_matter_value(text, "group")
        if orcid and group != "alumni":
            people.append((front_matter_value(text, "name") or "", orcid, group))
    return people


def name_parts(name):
    """Lower-case words of a name without accents or titles: "Dr Karl-Michael Ziems" -> ["karl", "michael", "ziems"]."""
    plain = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    words = re.findall(r"[a-z]+", plain)
    return [w for w in words if w not in ("dr", "prof", "professor")]


def is_author(person, authors):
    """True if the person is in the author list: same surname and same first initial."""
    parts = name_parts(person)
    if not parts:
        return False
    for author in authors:
        words = name_parts(author)
        if words and words[-1] == parts[-1] and words[0][0] == parts[0][0]:
            return True
    return False


def title_key(title):
    return re.sub(r"[^a-z0-9]", "", (title or "").lower())


def is_preprint(work):
    """arXiv and other preprints, which aren't listed with the published papers."""
    return (work["preprint"]
            or (work["doi"] or "").startswith("10.48550/")  # arXiv's own DOIs
            or (work["venue"] or "").strip().lower() == "arxiv")


def since_year():
    match = re.search(r"^publications_since:\s*(\d{4})", SITE_FILE.read_text(encoding="utf-8"), re.M)
    return int(match.group(1)) if match else 0


def orcid_works(orcid):
    """One summary per work: title, year, DOI, journal and link, as the person recorded them."""
    data = get_json(f"https://pub.orcid.org/v3.0/{orcid}/works", {"Accept": "application/json"})
    works = []
    for group in data.get("group", []):
        summary = group["work-summary"][0]  # ORCID's preferred version of this work
        ids = {
            e["external-id-type"]: e["external-id-value"]
            for e in (summary.get("external-ids") or {}).get("external-id", [])
        }
        year = ((summary.get("publication-date") or {}).get("year") or {}).get("value")
        works.append({
            "title": ((summary.get("title") or {}).get("title") or {}).get("value"),
            "year": int(year) if year else None,
            "doi": ids.get("doi", "").lower() or None,
            "arxiv": ids.get("arxiv"),
            "venue": (summary.get("journal-title") or {}).get("value"),
            "url": (summary.get("url") or {}).get("value"),
            "preprint": summary.get("type") == "preprint",
        })
    return works


def openalex_by_doi(dois):
    """OpenAlex records keyed by lower-case DOI, fetched 50 at a time."""
    found = {}
    dois = sorted(dois)
    for start in range(0, len(dois), 50):
        batch = "|".join(dois[start:start + 50])
        query = urllib.parse.urlencode({"filter": f"doi:{batch}", "per-page": 50, "mailto": CONTACT})
        for work in get_json(f"https://api.openalex.org/works?{query}")["results"]:
            if work.get("doi"):
                found[work["doi"].removeprefix("https://doi.org/").lower()] = work
    return found


def latin(name):
    """True for a name written in the Latin alphabet (accents allowed), so "Journal of Physical
    Chemistry A" or "Zeitschrift für Physik" but not a Japanese or Chinese title. OpenAlex sometimes
    files a paper under the wrong source, and that source's name is often in another script."""
    letters = [c for c in name or "" if c.isalpha()]
    return bool(letters) and all(unicodedata.name(c, "").startswith("LATIN") for c in letters)


def merge(work, record):
    """Prefer OpenAlex's details where it has them, keeping ORCID's as a fallback."""
    if record:
        # The journal, even when OpenAlex's primary location is a repository such as PubMed.
        # Failing that, ORCID's journal title, and only then the repository's name.
        sources = [(loc.get("source") or {}) for loc in
                   [record.get("primary_location") or {}] + (record.get("locations") or [])]
        # Only names in the Latin alphabet, so a mis-filed source can't put a foreign-language title on the page.
        journal = next((s["display_name"] for s in sources
                        if latin(s.get("display_name")) and s.get("type") in ("journal", "conference")), None)
        repository = next((s["display_name"] for s in sources if latin(s.get("display_name"))), None)
        work.update({
            "title": record.get("display_name") or work["title"],
            "year": record.get("publication_year") or work["year"],
            "venue": journal or (work["venue"] if latin(work["venue"]) else None) or repository,
            "authors": [a["author"]["display_name"] for a in record.get("authorships", [])],
            "open_access_url": (record.get("open_access") or {}).get("oa_url"),
            "preprint": record.get("type") == "preprint" or work["preprint"],
        })
    # Some records end the title with a full stop; titles on the page don't have one.
    if work["title"]:
        work["title"] = re.sub(r"(?<!\.)\.\s*$", "", work["title"].strip())
    work.setdefault("authors", [])
    work.setdefault("open_access_url", None)
    if work["doi"]:
        work["url"] = f"https://doi.org/{work['doi']}"
    elif work["arxiv"] and not work["url"]:
        work["url"] = f"https://arxiv.org/abs/{work['arxiv']}"
    return work


def deduplicate(works):
    """One entry per paper: same DOI, or same title (a preprint and its published version)."""
    def key(w):
        return w["doi"] or re.sub(r"[^a-z0-9]", "", (w["title"] or "").lower())

    by_title = {}
    for w in works:
        k = re.sub(r"[^a-z0-9]", "", (w["title"] or "").lower())
        kept = by_title.get(k)
        # Keep the published version over a preprint, otherwise the first seen.
        if kept is None or (kept["preprint"] and not w["preprint"]):
            by_title[k] = w
    unique = {}
    for w in by_title.values():
        unique.setdefault(key(w), w)
    return list(unique.values())


def main():
    people = current_people()
    if not people:
        print("No ORCID iDs found in content/people/. Nothing to fetch.")
        return
    leads = [name for name, _, group in people if group == "lead"]

    works = []
    leads_works = set()  # DOIs and titles on the group leader's own ORCID record
    for name, orcid, group in people:
        found = orcid_works(orcid)
        if group == "lead":
            leads_works |= {w["doi"] for w in found if w["doi"]} | {title_key(w["title"]) for w in found if w["title"]}
        works += found
        print(f"{orcid}: {len(works)} works so far")

    minimum = since_year()
    works = [w for w in works if w["title"] and (w["year"] or 0) >= minimum]

    works = deduplicate(works)
    records = openalex_by_doi({w["doi"] for w in works if w["doi"]})
    works = [merge(w, records.get(w["doi"])) for w in works]

    # Only the group's papers: the leader is an author (or it's on their ORCID record), and not a preprint.
    # With no group leader in content/people/, every member's papers are kept.
    works = [w for w in works if not is_preprint(w) and (
        not leads or w["doi"] in leads_works or title_key(w["title"]) in leads_works
        or any(is_author(lead, w["authors"]) for lead in leads))]

    # No authors means OpenAlex had nothing for it (no DOI, or one it doesn't know yet), so there is
    # nothing to show under the title and often no link that opens. A new paper whose DOI OpenAlex
    # hasn't indexed yet is picked up by a later run.
    for w in works:
        if not w["authors"]:
            print(f"Skipped, no authors: {w['title']} ({w['url'] or 'no link'})")
    works = [w for w in works if w["authors"]]
    works.sort(key=lambda w: (w["year"] or 0, w["title"]), reverse=True)

    for w in works:
        del w["arxiv"]
    OUTPUT.write_text(json.dumps(works, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {len(works)} publications to {OUTPUT.relative_to(ROOT)}")


if __name__ == "__main__":
    sys.exit(main())
