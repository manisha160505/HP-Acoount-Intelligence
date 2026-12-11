"""The chunk store: one Vertex AI Vector Search 2.0 collection.

Chunks are stored with their text; Vertex embeds them on insert
(gemini-embedding-001, 768 dimensions). A search runs a meaning search and a
keyword search over the selected accounts, merges them (reciprocal rank
fusion) and re-ranks the merged list with the Vertex ranker.

Settings (environment):
  RAG_GCP_PROJECT   Google Cloud project (required)
  RAG_LOCATION      region of the collection, default asia-southeast1
                    (Vector Search 2.0 is not offered in asia-south1)
  RAG_COLLECTION    collection id, default rag-test

Keyword search matches a document only when it holds EVERY word of the query,
so a whole question ("Does X use Fabrikam StoreBlock?") finds nothing. Callers pass
a keyword query of terms joined with OR (see answer.keyword_query).
"""

import functools
import hashlib
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from google.api_core import exceptions as gexc
from google.cloud import vectorsearch_v1beta as vs

log = logging.getLogger(__name__)

FIELDS = ["chunk_id", "account_id", "account_name", "feature_key", "widget_key",
          "section", "item", "text"]
STORED = [*FIELDS, "content_hash", "source_updated_at"]
EMBEDDING_MODEL = "gemini-embedding-001"
RANKER_MODEL = "semantic-ranker-default@latest"


@dataclass(frozen=True)
class Config:
    project: str
    location: str
    collection: str

    @property
    def parent(self) -> str:
        return f"projects/{self.project}/locations/{self.location}"

    @property
    def name(self) -> str:
        return f"{self.parent}/collections/{self.collection}"


@functools.lru_cache(maxsize=1)
def config() -> Config:
    project = os.environ.get("RAG_GCP_PROJECT", "").strip()
    if not project:
        raise RuntimeError("Set RAG_GCP_PROJECT to the Google Cloud project of the collection.")
    return Config(project=project,
                  location=os.environ.get("RAG_LOCATION", "asia-southeast1").strip(),
                  collection=os.environ.get("RAG_COLLECTION", "rag-test").strip())


_CLIENTS: dict = {}
_CLIENTS_LOCK = threading.Lock()


def _client(kind: str):
    """One client per service for the process, made under a lock: a new client
    pays about 2 s for its connection and sign-in on its first call; a reused
    one 0.2 s."""
    with _CLIENTS_LOCK:
        if kind not in _CLIENTS:
            cls = {"collections": vs.VectorSearchServiceClient,
                   "objects": vs.DataObjectServiceClient,
                   "search": vs.DataObjectSearchServiceClient}[kind]
            _CLIENTS[kind] = cls(client_options={"quota_project_id": config().project})
        return _CLIENTS[kind]


def overview_id(account_id: str) -> str:
    """The Account Overview chunk's id (chunks._id(account_id, "account_overview"))."""
    return "c" + hashlib.sha1(f"{account_id}|account_overview".encode()).hexdigest()[:20]


# --- the collection ------------------------------------------------------------------------

def create() -> str:
    cfg = config()
    props = {f: {"type": "string"} for f in STORED}
    op = _client("collections").create_collection(request=vs.CreateCollectionRequest(
        parent=cfg.parent, collection_id=cfg.collection,
        collection={
            "data_schema": {"type": "object", "properties": props},
            "vector_schema": {"text_embedding": {"dense_vector": {
                "dimensions": 768,
                "vertex_embedding_config": {"model_id": EMBEDDING_MODEL,
                                            "text_template": "{text}",
                                            "task_type": "RETRIEVAL_DOCUMENT"}}}},
        }))
    return op.result(timeout=600).name


def delete() -> None:
    """Delete the collection (its objects first: Vertex refuses otherwise)."""
    remove(list(existing_ids()))
    _client("collections").delete_collection(
        request=vs.DeleteCollectionRequest(name=config().name)).result(timeout=600)


def _objects(flt: dict, fields: list):
    """(object id, data) of every object matching `flt`, page by page."""
    token = ""
    while True:
        page = _client("search").query_data_objects(vs.QueryDataObjectsRequest(
            parent=config().name, filter=flt,
            output_fields=vs.OutputFields(data_fields=fields),
            page_size=1000, page_token=token))
        for obj in page.data_objects if hasattr(page, "data_objects") else page:
            yield obj.name.rsplit("/", 1)[-1], dict(obj.data)
        token = getattr(page, "next_page_token", "")
        if not token:
            return


def existing_ids(account_id: str | None = None) -> dict:
    """chunk_id -> content_hash of every object in the collection, or of one
    account's objects."""
    flt = {"account_id": {"$eq": account_id}} if account_id else {"chunk_id": {"$ne": ""}}
    return {oid: d.get("content_hash", "") for oid, d in _objects(flt, ["chunk_id", "content_hash"])}


def indexed_accounts() -> dict:
    """account_id -> number of chunks held for it."""
    out: dict = {}
    for _oid, d in _objects({"chunk_id": {"$ne": ""}}, ["account_id"]):
        a = d.get("account_id", "")
        out[a] = out.get(a, 0) + 1
    return out


def remove(ids: list) -> int:
    name = config().name
    for i in range(0, len(ids), 500):
        _client("objects").batch_delete_data_objects(vs.BatchDeleteDataObjectsRequest(
            parent=name,
            requests=[{"name": f"{name}/dataObjects/{x}"} for x in ids[i:i + 500]]))
    return len(ids)


def load(chunks: list, batch: int = 100, progress=None) -> int:
    """Insert chunks; ids already present are skipped."""
    name, done, t0 = config().name, 0, time.time()
    client = _client("objects")
    for i in range(0, len(chunks), batch):
        reqs = [{"data_object_id": c["chunk_id"],
                 "data_object": {"data": {k: c.get(k, "") for k in STORED}, "vectors": {}}}
                for c in chunks[i:i + batch]]
        for attempt in range(5):
            try:
                client.batch_create_data_objects(
                    vs.BatchCreateDataObjectsRequest(parent=name, requests=reqs))
                done += len(reqs)
                break
            except gexc.AlreadyExists:
                for r in reqs:     # part of the batch exists: one by one
                    try:
                        client.create_data_object(vs.CreateDataObjectRequest(parent=name, **r))
                        done += 1
                    except gexc.AlreadyExists:
                        pass
                break
            except (gexc.ResourceExhausted, gexc.ServiceUnavailable) as exc:
                if attempt == 4:
                    raise RuntimeError(f"loading chunks {i}-{i + len(reqs)} failed "
                                       f"after 5 tries") from exc
                log.warning("load retry %s: %s", i, type(exc).__name__)
                time.sleep(10 * (attempt + 1))
        if progress:
            progress(min(i + batch, len(chunks)), len(chunks), time.time() - t0)
    return done


def sync(chunks: list, progress=None) -> dict:
    """Make the collection hold exactly `chunks`: remove ids that are gone or
    whose content changed, then insert what is missing."""
    if not chunks:   # an empty list would delete everything in the collection
        raise ValueError("no chunks given; refusing to empty the collection")
    want = {c["chunk_id"]: c for c in chunks}
    have = existing_ids()
    stale = sorted(x for x, h in have.items() if x not in want or want[x]["content_hash"] != h)
    remove(stale)
    keep = set(have) - set(stale)
    missing = [c for cid, c in want.items() if cid not in keep]
    return {"removed": len(stale), "added": load(missing, progress=progress),
            "unchanged": len(keep)}


def sync_account(account_id: str, chunks: list, progress=None) -> dict:
    """Make the collection hold exactly `chunks` for one account: its stale and
    changed chunks removed, the missing ones embedded and added. Other accounts
    are never touched. An empty list removes the account (gone or inactive)."""
    if not account_id:
        raise ValueError("sync_account needs an account id")
    if any(c.get("account_id") != account_id for c in chunks):
        raise ValueError("every chunk must belong to the account being synced")
    want = {c["chunk_id"]: c for c in chunks}
    have = existing_ids(account_id)
    stale = sorted(x for x, h in have.items() if x not in want or want[x]["content_hash"] != h)
    remove(stale)
    keep = set(have) - set(stale)
    missing = [c for cid, c in want.items() if cid not in keep]
    return {"removed": len(stale), "added": load(missing, progress=progress),
            "unchanged": len(keep)}


# --- reading -------------------------------------------------------------------------------

def search(question: str, account_ids, *, keywords: str = "", top_k: int = 30,
           candidates: int = 50, feature_key: str | None = None, rerank: bool = True):
    """Meaning search on `question` plus keyword search on `keywords` (terms
    joined with OR), limited to the accounts (and one feature if given),
    merged and re-ranked. Returns (rows, milliseconds)."""
    if not account_ids:   # no filter would search every account in the collection
        raise ValueError("search needs at least one account id")
    candidates = max(candidates, top_k)   # Vertex: top_k may not exceed the ranker's top_n
    conds = [{"account_id": {"$in": list(account_ids)}}]
    if feature_key:
        conds.append({"feature_key": {"$eq": feature_key}})
    flt = {}
    if conds:
        flt = {"filter": conds[0] if len(conds) == 1 else {"$and": conds}}
    out = vs.OutputFields(data_fields=FIELDS)
    searches = [vs.Search(semantic_search=vs.SemanticSearch(
        search_text=question, search_field="text_embedding", task_type="QUESTION_ANSWERING",
        top_k=candidates, output_fields=out, **flt))]
    if keywords:
        searches.append(vs.Search(text_search=vs.TextSearch(
            search_text=keywords, data_field_names=["text"], top_k=candidates,
            output_fields=out, **flt)))
    ranker = {"rrf": vs.ReciprocalRankFusion(weights=[1.0] * len(searches))}
    if rerank:
        ranker["vertex_ranker"] = vs.VertexRanker(
            model=RANKER_MODEL, top_n=candidates,
            text_record_spec=vs.VertexRanker.TextRecordSpec(
                query=question, title_template="{item}", content_template="{text}"))
    t0 = time.time()
    resp = _client("search").batch_search_data_objects(vs.BatchSearchDataObjectsRequest(
        parent=config().name, searches=searches,
        combine=vs.BatchSearchDataObjectsRequest.CombineResultsOptions(
            ranker=vs.Ranker(**ranker), top_k=top_k, output_fields=out)))
    return _rows(resp), int((time.time() - t0) * 1000)


def keyword_only(keywords: str, account_ids, top_k: int = 10) -> list:
    """Keyword search alone (diagnostics: what the keyword half finds)."""
    if not account_ids:
        raise ValueError("search needs at least one account id")
    flt = {"filter": {"account_id": {"$in": list(account_ids)}}}
    resp = _client("search").search_data_objects(vs.SearchDataObjectsRequest(
        parent=config().name, text_search=vs.TextSearch(
            search_text=keywords, data_field_names=["text"], top_k=top_k,
            output_fields=vs.OutputFields(data_fields=FIELDS), **flt)))
    return [dict(r.data_object.data) for r in resp.results]


def _rows(resp) -> list:
    groups = list(resp.results) if hasattr(resp, "results") else []
    combined = groups[-1] if groups else None
    rows = []
    for r in combined.results if combined is not None else []:
        row = dict(r.data_object.data)
        row["score"] = r.distance
        rows.append(row)
    return rows


def overviews(account_ids) -> list:
    """Each account's Account Overview chunk, read by id (about 0.2 s; a
    filtered query took about 5 s)."""
    client, name = _client("objects"), config().name

    def get(aid):
        try:
            return dict(client.get_data_object(vs.GetDataObjectRequest(
                name=f"{name}/dataObjects/{overview_id(aid)}")).data)
        except gexc.NotFound:
            return None
    ids = list(account_ids)
    with ThreadPoolExecutor(max(1, min(8, len(ids)))) as pool:
        return [r for r in pool.map(get, ids) if r]
