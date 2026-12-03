from typing import Literal

from pydantic import BaseModel

DATASET_REGISTRY = {
    "firmographics": {
        "display_name": "Firmographics",
        "type": "single_file_csv",
        "canonical_filename": "firmographics.csv",
        "allowed_extensions": [".csv"]
    },
    "company_hierarchy": {
        "display_name": "Company Hierarchy",
        "type": "single_file_csv",
        "canonical_filename": "company_hierarchy.csv",
        "allowed_extensions": [".csv"]
    },
    "subsidiaries": {
        "display_name": "Subsidiaries",
        "type": "single_file_csv",
        "canonical_filename": "subsidiaries.csv",
        "allowed_extensions": [".csv"]
    },
    "funding": {
        "display_name": "Funding",
        "type": "single_file_csv",
        "canonical_filename": "funding.csv",
        "allowed_extensions": [".csv"]
    },
    "technographics": {
        "display_name": "Technographics",
        "type": "single_file_csv",
        "canonical_filename": "technographics.csv",
        "allowed_extensions": [".csv"]
    },
    # Explorium's per-technology detail for the same estate. Named by the
    # client (27 Sep) as a source to read where Technographics is thin, which
    # it is on 13 of the 220 accounts.
    "tech_breakdown": {
        "display_name": "Technology Breakdown",
        "type": "single_file_csv",
        "canonical_filename": "tech_breakdown.csv",
        "allowed_extensions": [".csv"]
    },
    "webstack": {
        "display_name": "Webstack",
        "type": "single_file_csv",
        "canonical_filename": "webstack.csv",
        "allowed_extensions": [".csv"]
    },
    "workforce_trends": {
        "display_name": "Workforce Trends",
        "type": "single_file_csv",
        "canonical_filename": "workforce_trends.csv",
        "allowed_extensions": [".csv"]
    },
    "company_ratings": {
        "display_name": "Company Ratings",
        "type": "single_file_csv",
        "canonical_filename": "company_ratings.csv",
        "allowed_extensions": [".csv"]
    },
    "website_traffic": {
        "display_name": "Website Traffic",
        "type": "single_file_csv",
        "canonical_filename": "website_traffic.csv",
        "allowed_extensions": [".csv"]
    },
    "social_media": {
        "display_name": "Social Media",
        "type": "single_file_csv",
        "canonical_filename": "social_media.csv",
        "allowed_extensions": [".csv"]
    },
    # Both of these are Bombora exports, and the name has to say so. The
    # admin screen lists a dataset with no file as "Not provided: Intent
    # Score, Intent Topics", which reads as "this account has no intent" -
    # and on 44 accounts that is wrong. They have no Bombora, and the HP
    # category intent file (`hp_category_intent`, a separate key, present on
    # 218 of 220) is driving the feature perfectly well. Naming the source
    # turns a verdict on the account into a note about one supplier.
    "intent_topics": {
        "display_name": "Intent Topics (Bombora)",
        "type": "single_file_csv",
        "canonical_filename": "intent_topics.csv",
        "allowed_extensions": [".csv"]
    },
    "intent_score": {
        "display_name": "Intent Score (Bombora)",
        "type": "single_file_csv",
        "canonical_filename": "intent_score.csv",
        "allowed_extensions": [".csv"]
    },
    "hp_category_intent": {
        "display_name": "HP Category Intent",
        "type": "single_file_csv",
        "canonical_filename": "hp_category_intent.csv",
        "allowed_extensions": [".csv"]
    },
    "news_events": {
        "display_name": "News & Events",
        "type": "multi_file",
        "allowed_extensions": [".csv"]
    },
    "prospect_contacts": {
        "display_name": "Prospect Contacts",
        "type": "single_file_csv",
        "canonical_filename": "prospect_contacts.csv",
        "allowed_extensions": [".csv"]
    },
    # The client's buying committee for the account: one row per target
    # persona, naming the contact who fills it or stating that none was found.
    # An unfilled row is evidence of a gap, not a person - nothing downstream
    # may turn it into one.
    "company_personas": {
        "display_name": "Company Personas",
        "type": "single_file_csv",
        "canonical_filename": "company_personas.csv",
        "allowed_extensions": [".csv"]
    },
    "company": {
        "display_name": "Company",
        "type": "single_file_csv",
        "canonical_filename": "company.csv",
        "allowed_extensions": [".csv"]
    },
    "extended_company": {
        "display_name": "Extended Company",
        "type": "single_file_csv",
        "canonical_filename": "extended_company.csv",
        "allowed_extensions": [".csv"]
    },
    "job_openings": {
        "display_name": "Job Openings",
        "type": "single_file_csv",
        "canonical_filename": "job_openings.csv",
        "allowed_extensions": [".csv"]
    },
    "technology_detections": {
        "display_name": "Technology Detections",
        "type": "single_file_csv",
        "canonical_filename": "technology_detections.csv",
        "allowed_extensions": [".csv"]
    },
    "news_events_additional": {
        "display_name": "News & Events (Additional)",
        "type": "multi_file",
        "allowed_extensions": [".csv"]
    },
    "connections": {
        "display_name": "Connections",
        "type": "single_file_csv",
        "canonical_filename": "connections.csv",
        "allowed_extensions": [".csv"]
    },
    "subpages": {
        "display_name": "Subpages",
        "type": "single_file_csv",
        "canonical_filename": "subpages.csv",
        "allowed_extensions": [".csv"]
    },
    "similar_companies": {
        "display_name": "Similar Companies",
        "type": "single_file_csv",
        "canonical_filename": "similar_companies.csv",
        "allowed_extensions": [".csv"]
    },
    "google_news": {
        "display_name": "Google News",
        "type": "multi_file",
        "allowed_extensions": [".xlsx", ".xls", ".csv"]
    },
    # The only dataset that is not a table. These are the account's filed
    # documents - annual reports, exchange filings, monthly market reports -
    # and they are where reported financial figures actually come from. Every
    # other dataset carries a band or a category; this one carries the number a
    # company published, with the period and unit printed beside it.
    #
    # Multi-file because a filing history is several documents, and because
    # replacing one of them must not disturb the rest. Rows do not apply: it is
    # measured in pages, and `services/retrieval/pdf.py` does the reading.
    #
    # The one CSV allowed here is the filings list, `_filings_index.csv`: the
    # client's filings are filings 1.csv plus PredictLeads sec_filings (opens_1
    # answer 10), and the split writes both into that one list, in filings
    # 1.csv's columns, with a PDF of each PredictLeads filing's text beside the
    # downloaded PDFs. The Executive Dashboard lists it; the PDF reader skips it.
    # The filings index: one value per headline metric and period, chosen
    # across all of an account's filing PDFs by scripts/filings_to_csv.py. The
    # Key Metrics cards read it (services/dashboard/filings_financials.py).
    "filings_financials": {
        "display_name": "Filings Financials (index)",
        "type": "single_file_csv",
        "canonical_filename": "filings_financials.csv",
        "allowed_extensions": [".csv"]
    },
    "compliance_filings": {
        "display_name": "Compliance Filings",
        "type": "multi_file",
        "allowed_extensions": [".pdf", ".csv"]
    }
}

class AccountDataFileResponse(BaseModel):
    id: str
    account_id: str
    dataset_key: str
    display_name: str
    original_filename: str
    stored_filename: str
    file_path: str
    file_size: int
    row_count: int
    # The stored bytes' hash. Declared here, or FastAPI drops it from the
    # reply: the Live Signals loader compares it to tell whether an upload it
    # lost the answer to was stored (files uploaded before it was recorded
    # have none).
    content_sha256: str | None = None
    status: Literal['active', 'replaced', 'archived', 'deleted']
    uploaded_at: str
    updated_at: str
    # What the upload set off in the regeneration engine: the nodes queued and
    # the features they belong to. Regeneration runs in the background - the
    # upload no longer waits on it.
    regeneration: dict | None = None
