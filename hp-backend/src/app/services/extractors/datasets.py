"""One place that turns a registered dataset into rows.

Every extractor used to carry its own copy of this logic. Seven of them also
carried an absolute path to one developer's machine as a fallback, which is
dead weight anywhere else and violates the account-agnostic rule.

The distinction that matters here is between two situations the old code
collapsed into the same empty list:

  * no file is registered for this dataset  -> legitimately nothing to read
  * a file IS registered but is absent from this machine's disk

Only the metadata lives in MongoDB; the CSV bytes live on local disk
(`account_data.py` writes them there and stores the path). With a shared
database that second case is normal - a teammate's database row points at a
file that only exists on the uploader's machine. Returning `[]` for it made
extractors publish empty widgets over perfectly good stored ones, for
everybody. So it raises instead.
"""

import csv
import functools
import logging
import os

import pandas as pd

from app.database.mongodb import get_db

logger = logging.getLogger(__name__)


class DatasetFileMissing(Exception):
    """A dataset is registered as active but its file is not on this machine."""

    def __init__(self, dataset_key: str, rel_path: str):
        self.dataset_key = dataset_key
        self.rel_path = rel_path
        super().__init__(
            f"dataset '{dataset_key}' is registered but its file is not on this "
            f"machine (expected at '{rel_path}')"
        )


# The google_news columns copied from the article itself. The other columns
# of the monthly refresh's file are its own labels (topic, keywords, signal
# type, confidence, routing, link status) or a model-written summary: none of
# them is something the article said, so they must not count as evidence of
# an account need, nor ground a generated claim (PR review, 3 Dec 2026).
GOOGLE_NEWS_SOURCE_FIELDS = ("event_headline", "news_announcements", "event_date", "publication_date",
                             "source_publisher", "event_url", "company_name")


def without_model_headline(record: dict) -> dict:
    """A google_news row whose headline the refresh had the model write, with
    that headline removed: readers fall back to the article's own sentence
    (news_announcements). Other rows are returned as they are."""
    if isinstance(record, dict) and str(record.get("headline_source") or "").strip().lower() == "model":
        return {**record, "event_headline": ""}
    return record


def source_fields_only(dataset_key: str, record: dict) -> dict:
    """A record reduced to what its source said (google_news only; other
    datasets are returned as they are)."""
    if dataset_key != "google_news" or not isinstance(record, dict):
        return record
    fields = GOOGLE_NEWS_SOURCE_FIELDS
    # A headline the refresh had the model write (the article's own title could
    # not be used) is not article text either.
    if str(record.get("headline_source") or "").strip().lower() == "model":
        fields = tuple(f for f in fields if f != "event_headline")
    return {k: record[k] for k in fields if k in record}


def find_file_path(rel_path: str) -> str | None:
    """Absolute path for a stored relative path, or None if it is not here.

    Ordered by how specific the guess is. The working directory comes first
    because the seeder writes datasets relative to it; the `__file__` walks
    cover being started from somewhere else; `/app` covers the container.

    The four-level walk reaches the BACKEND ROOT, which is where the datasets
    actually live (`hp-backend/data/accounts/...`). It was missing, and the
    other walks stop at `src/`, so the only candidate that ever resolved was
    the CWD one - meaning every entry point had to be started from
    `hp-backend/` or it silently found no files at all. That is not a loud
    failure: `read_dataset_records(strict=False)` treats "not here" as "not
    registered", so a retrieval build started one directory up quietly dropped
    all 8 filings and indexed 7 documents instead of 19.
    """
    if not rel_path:
        return None

    here = os.path.dirname(__file__)
    for candidate in (
        os.path.join(os.getcwd(), rel_path),
        os.path.join("/app", rel_path),
        os.path.abspath(os.path.join(here, "..", "..", "..", "..", rel_path)),
        os.path.abspath(os.path.join(here, "..", "..", "..", rel_path)),
        os.path.abspath(os.path.join(here, "..", "..", rel_path)),
        os.path.abspath(os.path.join(here, "..", rel_path)),
    ):
        if os.path.exists(candidate):
            return candidate
    return None


class DatasetParseError(Exception):
    """A registered file could not be parsed. Raised only inside a regeneration
    run: there, an unreadable file must fail the run and keep the previous
    output, not publish an empty widget over it (audit R6)."""


def _parse(full_path: str, strict: bool = False) -> list[dict]:
    ext = os.path.splitext(full_path)[1].lower()
    try:
        if ext in (".xlsx", ".xls"):
            return pd.read_excel(full_path).fillna("").to_dict(orient="records")
        with open(full_path, encoding="utf-8-sig", errors="replace") as fh:
            return list(csv.DictReader(fh))
    except Exception as exc:
        logger.exception("Could not parse dataset file %s", full_path)
        if strict:
            raise DatasetParseError(os.path.basename(full_path)) from exc
        return []


def _pinned(account_id: str, dataset_key: str):
    """The file rows this dataset is pinned to in the current regeneration run.

    Returns None outside a run (callers keep their existing live lookup). Inside
    one it records the read - so the engine can check it against what the
    producer declares - and returns the rows captured when the run started, so a
    file uploaded mid-run cannot leak into output recorded under the old
    fingerprint. An undeclared dataset has no pinned rows; it is read live and
    the recorded read fails the run's validation instead.
    """
    from app.services.regen import context as run_context

    ctx = run_context.current()
    if ctx is None or ctx.account_id != str(account_id):
        return None
    run_context.note_dataset_read(dataset_key)
    return ctx.pinned_rows.get(dataset_key)


def account_data_as_of(account_id: str) -> dict:
    """When this account's data snapshot was ingested.

    Recommendation Tuning Logic, section E: "The data_as_of_date is the date the
    dataset was ingested / loaded into the engine, not the date the seller
    happens to open the dashboard. For example, if the account data is ingested
    in September 2026 and the dashboard is opened four months later, the UI
    should still show that the recommendation is based on data as of September
    2026."

    Read from `uploaded_at`, never `updated_at`. The latter moves whenever a
    file record is touched - a status change, a re-parse - and on this account
    it reads today while the data itself was loaded on 4 September. Reporting
    that would be exactly the "date the seller happens to open the dashboard"
    the section rules out.

    The headline `as_of` is the most recent active upload: that is the newest
    thing the engine could have reasoned from. `by_dataset` is published beside
    it because the section only promises one shared date "if all data pipelines
    are ingested together", and a caller should be able to see when they were
    not.
    """
    dates: dict = {}
    try:
        rows = get_db()["account_data_files"].find(
            {"account_id": str(account_id), "status": "active"},
            {"dataset_key": 1, "uploaded_at": 1})
    except Exception:
        logger.exception("data as-of: could not read the file records for %s",
                         account_id)
        return {"as_of": None, "by_dataset": {}, "datasets": 0}

    for row in rows:
        key = str(row.get("dataset_key") or "").strip()
        stamp = row.get("uploaded_at")
        if not key or not stamp:
            continue
        day = stamp.date().isoformat() if hasattr(stamp, "date") else str(stamp)[:10]
        # The newest load of a dataset that has been supplied more than once.
        if day > dates.get(key, ""):
            dates[key] = day

    return {
        "as_of": max(dates.values()) if dates else None,
        "by_dataset": dict(sorted(dates.items())),
        "datasets": len(dates),
        "note": ("The date this account's data was loaded into the engine, not "
                 "the date this page was opened."),
    }


def read_dataset_records(account_id: str, dataset_key: str,
                         strict: bool = True) -> list[dict]:
    """Rows for one dataset.

    Returns [] when nothing is registered. Raises DatasetFileMissing when a
    file IS registered and cannot be found locally, unless `strict` is False.

    Inside a regeneration run the pinned rows are read, and every one of them:
    a multi-file dataset (news, filings) used to come back as whichever single
    file `find_one` happened to return, while the run's fingerprint covers all
    of them. Rows are concatenated in content-hash order, so the result is the
    same on every run and every machine.
    """
    pinned = _pinned(account_id, dataset_key)
    if pinned is not None:
        records = []
        for row in pinned:
            rel_path = row.get("file_path", "")
            full_path = find_file_path(rel_path)
            if not full_path:
                raise DatasetFileMissing(dataset_key, rel_path)
            records.extend(_parse(full_path, strict=True))
        return records

    db = get_db()
    file_doc = db["account_data_files"].find_one({
        "account_id": account_id,
        "$or": [{"dataset_key": dataset_key}, {"category": dataset_key}],
        "status": "active",
    })
    if not file_doc:
        return []

    rel_path = file_doc.get("file_path", "")
    full_path = find_file_path(rel_path)
    if not full_path:
        if strict:
            raise DatasetFileMissing(dataset_key, rel_path)
        logger.warning("dataset '%s' registered at '%s' is not on this machine",
                       dataset_key, rel_path)
        return []

    return _parse(full_path)


def read_dataset_rows(account_id: str, dataset_key: str) -> list[list[str]]:
    """Raw CSV rows, header rows included, for a file whose header is not one
    simple row - the HP category intent export has a category row above its
    field row, which DictReader would collapse into duplicate empty keys.

    Decoded as UTF-8 when it is UTF-8, else as Windows-1252, the encoding Excel
    exports on Windows: its em dash (0x97) marks an empty cell in that file and
    must not become a replacement character. Returns [] when nothing is
    registered or the file is not on this machine.

    Inside a regeneration run it reads the first pinned row (content-hash
    order) and raises when that file is missing - this reader serves the one
    single-file dataset whose header is two rows deep.
    """
    pinned = _pinned(account_id, dataset_key)
    if pinned is not None:
        if not pinned:
            return []
        full_path = find_file_path(pinned[0].get("file_path", ""))
        if not full_path:
            raise DatasetFileMissing(dataset_key, pinned[0].get("file_path", ""))
    else:
        db = get_db()
        file_doc = db["account_data_files"].find_one({
            "account_id": account_id,
            "$or": [{"dataset_key": dataset_key}, {"category": dataset_key}],
            "status": "active",
        })
        full_path = find_file_path((file_doc or {}).get("file_path", ""))
    if not full_path:
        return []

    with open(full_path, "rb") as fh:
        raw = fh.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    return list(csv.reader(text.splitlines()))


def dataset_file_paths(account_id: str, dataset_key: str,
                       strict: bool = True) -> list[tuple]:
    """(original_filename, absolute_path) for every active file of a dataset.

    `read_dataset_records` answers a different question - it takes the one
    active file and parses it into rows. Neither half of that fits a filing
    library: there are several active documents at once, and a PDF has no rows.
    So this returns paths and lets the caller decide how to read them.

    Ordered by filename so a corpus built twice from the same library comes out
    in the same order, which keeps document ids and fingerprints stable.
    """
    pinned = _pinned(account_id, dataset_key)
    if pinned is not None:
        file_docs = pinned
        strict = True
    else:
        file_docs = get_db()["account_data_files"].find({
            "account_id": account_id,
            "$or": [{"dataset_key": dataset_key}, {"category": dataset_key}],
            "status": "active",
        })
    found, missing = [], []
    for file_doc in file_docs:
        rel_path = file_doc.get("file_path", "")
        full_path = find_file_path(rel_path)
        if full_path:
            found.append((file_doc.get("original_filename")
                          or os.path.basename(full_path), full_path))
        else:
            missing.append(rel_path)

    if missing:
        if strict:
            raise DatasetFileMissing(dataset_key, missing[0])
        logger.warning("dataset '%s': %d registered file(s) are not on this "
                       "machine", dataset_key, len(missing))

    return sorted(found)


def account_display_name(account_id: str, firmo_row: dict | None = None) -> str:
    """The name to show for this account, and to write into generated prose.

    Client decision DEC-052: the name on screen is the one in column B of the
    220-account audit sheet, never a vendor's. The loader writes that name to
    the account record, so the record is authoritative and is read first.

    Every feature read the firmographics `Company Name` first instead, which is
    whatever the data provider returned for the domain - "Epson America Inc."
    for SEIKO EPSON CORPORATION - JP, "All Nippon Airways Co." for ANA HOLDINGS.
    The audit sheet exists precisely because those names differ; preferring them
    put the vendor's answer on the page.

    Firmographics remains the fallback, for an account created before the sheet
    or loaded by hand.
    """
    from bson import ObjectId

    name = ""
    try:
        if ObjectId.is_valid(str(account_id)):
            doc = get_db()["accounts"].find_one({"_id": ObjectId(account_id)})
            name = str((doc or {}).get("name") or "").strip()
    except Exception:
        logger.exception("account_display_name: account lookup failed for %s",
                         account_id)

    if name:
        return name

    row = firmo_row
    if row is None:
        rows = read_dataset_records(account_id, "firmographics", strict=False)
        row = rows[0] if rows else {}
    return str((row or {}).get("Company Name")
               or (row or {}).get("company_name")
               or (row or {}).get("Name") or "").strip()


def account_domain(account_id: str) -> str:
    """The account's domain, or "" when genuinely unknown.

    The `accounts` collection has a `domain` field that nothing populates - an
    account document holds only name, status and timestamps. Anything reading it
    directly gets `None` and concludes the account has no domain, which is how
    the HP Category Intent scores came to report "no domain on file" while
    firmographics held `astra.co.id` and the category file held a matching row
    for it. The scores were present and simply never matched.

    So the account record is consulted first - it is the right place for this to
    live if it is ever filled in - and firmographics is the fallback, which is
    where every other feature already reads a domain from.

    Returns bare lowercase host: "https://www.Astra.co.id/about" -> "astra.co.id".
    """
    from bson import ObjectId

    db = get_db()
    if ObjectId.is_valid(str(account_id)):
        record = db["accounts"].find_one(
            {"_id": ObjectId(str(account_id))}, {"domain": 1}) or {}
        if str(record.get("domain") or "").strip():
            return _bare_host(record["domain"])

    rows = read_dataset_records(account_id, "firmographics", strict=False)
    if rows:
        row = rows[0]
        for field in ("Company Domain", "Website", "company_domain", "website"):
            if str(row.get(field) or "").strip():
                return _bare_host(row[field])
    return ""


def _bare_host(value) -> str:
    """Strip scheme, path, port and a leading www."""
    import re

    host = " ".join(str(value or "").split()).lower()
    host = re.sub(r"^[a-z]+://", "", host)
    host = host.split("/")[0].split(":")[0].rstrip(".")
    return host[4:] if host.startswith("www.") else host


def missing_local_datasets(account_id: str) -> list[str]:
    """Datasets registered active for this account whose file is not here."""
    db = get_db()
    missing = []
    for doc in db["account_data_files"].find(
            {"account_id": account_id, "status": "active"},
            {"dataset_key": 1, "category": 1, "file_path": 1}):
        key = doc.get("dataset_key") or doc.get("category") or "?"
        if not find_file_path(doc.get("file_path", "")):
            missing.append(key)
    return sorted(set(missing))


def requires_local_datasets(*dataset_keys: str):
    """Abort an extractor when the files it reads are not on this machine.

    Checked before the extractor runs, not during, so a run can never write
    some widgets and then bail - it either has its inputs or it does nothing.

    The extractor names its own datasets at the decoration site rather than
    looking them up in FEATURE_MAPPINGS, because that module lives in the API
    layer and importing it here would invert the dependency.
    """
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(account_id: str, *args, **kwargs):
            db = get_db()
            absent = []
            for key in dataset_keys:
                doc = db["account_data_files"].find_one({
                    "account_id": account_id,
                    "$or": [{"dataset_key": key}, {"category": key}],
                    "status": "active",
                }, {"file_path": 1})
                if doc and not find_file_path(doc.get("file_path", "")):
                    absent.append(key)

            if absent:
                from app.services.regen import context as run_context
                if run_context.current() is not None:
                    # Inside a regeneration run, returning [] would read as a
                    # successful run that published nothing. Raising makes the
                    # engine release the job for a machine that has the file.
                    raise DatasetFileMissing(absent[0], "")
                logger.error(
                    "%s skipped for account %s: %s registered but not on this "
                    "machine. Stored widgets left untouched rather than "
                    "overwritten with empty data.",
                    fn.__name__, account_id, ", ".join(absent),
                )
                return []
            return fn(account_id, *args, **kwargs)
        return wrapper
    return decorator
