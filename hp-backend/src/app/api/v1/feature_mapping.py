from fastapi import APIRouter, Depends, HTTPException, status

from app.core.deps import require_super_admin
from app.schemas.account_data import DATASET_REGISTRY
from app.schemas.feature_mapping import (
    FeatureMappingResponse,
    ReverseDependencyResponse,
)

router = APIRouter(prefix="/features", tags=["Feature & Sourcing Mapping (Admin Only)"])

FEATURE_MAPPINGS = {
    "executive_dashboard": {
        "feature_key": "executive_dashboard",
        "display_name": "Executive Dashboard",
        "purpose": "Executive summary of target company identity, size, financial health, corporate hierarchy, and hiring velocity",
        # compliance_filings drives regeneration for this feature. It was read
        # by the code but declared by no feature, and `_features_for_dataset`
        # builds the regeneration list from exactly this key - so uploading a
        # filing rebuilt nothing. The client's file-usage mapping names this
        # feature as one of the five it feeds.
        #
        # prospect_contacts was here for the summary card's
        # `stakeholders_mapped_count`. The client dropped Quick Stats on 27 Sep
        # ("most figures are empty - let's drop this all together"), the count
        # went with it, and nothing this feature writes reads contacts now.
        # filings_financials: the filings index behind the Key Metrics cards.
        "dependent_datasets": ["firmographics", "company_hierarchy", "subsidiaries",
                               "job_openings", "compliance_filings", "filings_financials"],
        "mapped_fields": [
            {
                "field_key": "company_name",
                "display_name": "Company Name",
                "purpose": "Account identity (AccountData.identity.name)",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Company Name",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "domain",
                "display_name": "Company Domain / Website",
                "purpose": "Domain and web address",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Company Domain, Website",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "business_description",
                "display_name": "Business Description",
                "purpose": "Primary business summary",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Business Description",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "industry_classification",
                "display_name": "Industry Classification",
                "purpose": "NAICS, SIC, and LinkedIn industry tags",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Naics, Naics Description, Sic Code, Sic Code Description, Linkedin Industry Category",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "hq_location",
                "display_name": "HQ Location",
                "purpose": "Registered country, region, city, street, and zip code",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Country Name, Region Name, City Name, Street, Zip Code",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "employee_count",
                "display_name": "Employee Count",
                "purpose": "Total workforce range",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Number Of Employees Range",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "revenue",
                "display_name": "Revenue Range",
                "purpose": "Yearly revenue range",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Yearly Revenue Range",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "company_hierarchy",
                "display_name": "Company Hierarchy",
                "purpose": "Parent company (client, 5 Oct): column E, Ultimate Parent Name, as supplied - unless it is the account itself (Ultimate Parent Id = Business Id, or the account's own name). Otherwise column C, Parent Company Name, under the same test. Parents held for client review are not shown. With neither, nothing is shown",
                "dataset_key": "company_hierarchy",
                "source_sheet": "2_Company_Hierarchy",
                "source_column": "Ultimate Parent Name (E); Parent Company Name (C) when E names no other company",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "subsidiaries",
                "display_name": "Subsidiaries",
                "purpose": "Subsidiary names as supplied, in file order (client, 5 Oct). Blanks, repeats, the account's own name and its parent are left out. Hidden when there are none",
                "dataset_key": "subsidiaries",
                "source_sheet": "2_Subsidiaries",
                "source_column": "Subsidiary Name (column A)",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "hiring_velocity",
                "display_name": "Job Postings (last 12 months)",
                "purpose": "Read from the Hiring Signals job postings tile (hiring_postings_summary): job postings after the country check, first seen in the 12 months to the PredictLeads pull date, open and closed. This page computes no count of its own",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "account_country_code, location, first_seen_at (filtered row count)",
                "data_type": "DETERMINISTIC"
            }
        ]
    },
    "recent_news_signals": {
        "feature_key": "recent_news_signals",
        "display_name": "Recent News Signals",
        "purpose": "Live event signals, leadership changes, M&A, financing, and recent expansion events",
        # compliance_filings drives regeneration for this feature. It was read
        # by the code but declared by no feature, and `_features_for_dataset`
        # builds the regeneration list from exactly this key - so uploading a
        # filing rebuilt nothing. The client's file-usage mapping names this
        # feature as one of the five it feeds.
        "dependent_datasets": ["google_news", "news_events", "compliance_filings"],
        "mapped_fields": [
            {
                "field_key": "event_headline",
                "display_name": "Event Headline (LiveSignal.title)",
                "purpose": "Article headline or event title",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data (Primary) / news_events (Add-on)",
                "source_column": "title, summary, article_sentence",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "event_date",
                "display_name": "Event Date (LiveSignal.date)",
                "purpose": "Publication date or effective event date",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data (Primary) / news_events (Add-on)",
                "source_column": "pubDate, effective_date, found_at",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "event_type",
                "display_name": "Event Type (LiveSignal.type)",
                "purpose": "Event category tag (Hiring, Financial, Technology, Strategic, Competitive)",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data (Primary) / news_events (Add-on)",
                "source_column": "category, event, financing_type",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "source_url",
                "display_name": "Source URL (LiveSignal.sourceUrl)",
                "purpose": "Link to original news source. google_news only - news_events carries no URL column, so those signals show no link rather than a fabricated one",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data (Primary) / news_events (Add-on)",
                "source_column": "event_url",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "evidence_sentence",
                "display_name": "Evidence Sentence (verbatim)",
                "purpose": "The exact sentence supporting the event, stored byte-identical to the source cell and never rewritten",
                "dataset_key": "news_events",
                "source_sheet": "news_events / google_news_rss_data",
                "source_column": "article_sentence, news_announcements",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "publication_date",
                "display_name": "Publication Date (distinct from event date)",
                "purpose": "When the item was published or found, kept separate from when the event occurred",
                "dataset_key": "news_events",
                "source_sheet": "news_events / google_news",
                "source_column": "found_at, publication_date",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "source_publisher",
                "display_name": "Publisher",
                "purpose": "The outlet that published the item. Google News headlines carry the outlet as a trailing ' - Publisher', so the name is split off the headline structurally and the cleaned title is what the card shows. Falls back to the source_publisher column when no suffix is present; source_publisher_derived records which of the two applied. news_events carries no publisher column, so its signals show none rather than a guessed one",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data",
                "source_column": "event_headline (trailing suffix), else source_publisher",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "source_confidence",
                "display_name": "Source Confidence",
                "purpose": "The exporter's own confidence in the extraction; feeds the D5 source-reliability dimension",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data / news_events",
                "source_column": "relevance_confidence, confidence",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "supporting_source_count",
                "display_name": "Supporting Sources",
                "purpose": "Number of rows merged into one card by deduplication; every merged URL and publisher is preserved",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data",
                "source_column": "coverage_depth_events_per_account_last_12mo",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "confidence",
                "display_name": "Weighted Relevance Score and Tier",
                "purpose": "25% recency + 30% HP relevance + 20% strategic impact + 15% actionability + 10% source reliability. Computed in Python from the five model-supplied dimension scores; tier S >= 8.0, A >= 6.0, B >= 4.0, C >= 2.0",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data / news_events",
                "source_column": "All signal fields above",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "sales_angle",
                "display_name": "D1-D5 Dimension Scores and Sales Angle",
                "purpose": "The five relevance dimension scores with rationales, and the implication for an HP seller. Synthesized from the signal's own headline and evidence plus account context; introduces no fact absent from that evidence",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "INFERRED / SYNTHESIZED"
            },
            {
                "field_key": "hp_play",
                "display_name": "HP Product Line",
                "purpose": "The single HP line the signal most supports, chosen by the model from a fixed enum (Z by HP Workstations, HP Elite / Pro PCs, HP Wolf Security, Poly Collaboration, HP Enterprise Print / MPS, HP Anyware / DaaS) or left null. Anything outside the enum is discarded rather than stored, so no product name is ever invented",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "INFERRED / SYNTHESIZED"
            }
        ]
    },
    "stakeholder_map": {
        "feature_key": "stakeholder_map",
        "display_name": "Stakeholder Map",
        "purpose": "Org chart mapping, key IT decision makers, contacts, and influence levels",
        # The contact grid is prospect_contacts only, but the AI talking points
        # are generated against the account context as well, so a change to any
        # of these must retrigger the feature.
        "dependent_datasets": ["prospect_contacts", "company_personas", "firmographics",
                               "technographics", "intent_score", "google_news",
                               "news_events"],
        "mapped_fields": [
            {
                "field_key": "client_target_role",
                "display_name": "Client Target Role (buying committee)",
                "purpose": "One of the client's 32 target roles for this account, and whether a contact was found for it. An unfilled role is reported as a gap, never filled in from a similar title.",
                "dataset_key": "company_personas",
                "source_sheet": "Persona coverage",
                "source_column": "target_persona, buying_committee_angle, contact_name, contact_status",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "full_name",
                "display_name": "Full Name (ExtendedStakeholder.name)",
                "purpose": "Contact full name",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Full Name",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "title",
                "display_name": "Title (ExtendedStakeholder.title)",
                "purpose": "Job title / role",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Title",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "department",
                "display_name": "Department (ExtendedStakeholder.department)",
                "purpose": "Organizational department",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Department",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "seniority",
                "display_name": "Seniority (ExtendedStakeholder.seniority)",
                "purpose": "Seniority level (C-Level, VP, Director, Manager)",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Seniority",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "email",
                "display_name": "Email & Status (ExtendedStakeholder.email)",
                "purpose": "Verified email address and verification status",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Email, Email Status",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "phone",
                "display_name": "Phone (ExtendedStakeholder.phone)",
                "purpose": "Contact phone number",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Phone",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "linkedin_url",
                "display_name": "LinkedIn URL (ExtendedStakeholder.linkedinUrl)",
                "purpose": "LinkedIn profile link",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Linkedin Url",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "buying_committee_persona",
                "display_name": "Buying Committee Persona",
                "purpose": "Uploaded buying-committee classification; primary input to influence type",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Prospect buying_committee_personas",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "seniority_band",
                "display_name": "Seniority Band (derived)",
                "purpose": "Job level normalised to C-Suite / VP / Director / Manager / Individual Contributor; scored 100/75/50/25/10",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Prospect job_level_main",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "normalized_department",
                "display_name": "Normalised Department (derived)",
                "purpose": "Source A labels and Apollo slugs mapped onto one department set",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Prospect job_department_main",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "influence_type",
                "display_name": "Influence Type (derived)",
                "purpose": "Decision Maker / Budget Holder / Technical Evaluator / Influencer, resolved by an ordered cascade: procurement title terms, then C-suite, then hands-on technical title terms, then a senior title inside IT or Engineering. The buying-committee persona column is used LAST and is GATED, not taken at face value - it labels most of a roster a Decision Maker, so a 'Business Decision Maker' tag never confers IT authority and an 'IT Decision Maker' tag applies only inside IT, Engineering or Executive. A clearly non-IT title (HR, tax, legal, comms) blocks promotion even when the department column says otherwise. influence_source records the deciding branch. Scored 100/85/60/50",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Prospect buying_committee_personas, Prospect job_title, Prospect job_level_main, Prospect job_department_main",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "hp_relevance_band",
                "display_name": "HP Relevance (derived)",
                "purpose": "Title, department and skills matched against HP product lines; 100/70/40/20 tiers, banded High >=70, Medium 40-69, Lower <40",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Prospect job_title, Prospect job_department_main, Prospect skills",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "data_completeness",
                "display_name": "Data Completeness (derived)",
                "purpose": "Which contact fields are populated: base 20, LinkedIn +15, email +20, verified email +10, phone +20, profile data +15",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Email, Email Status, Contact mobile_phone, Prospect linkedin, Prospect skills, Prospect experience",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "priority",
                "display_name": "Priority (derived)",
                "purpose": "High for C-Suite/VP in a high-priority department, Medium for other bands there, otherwise Low. Scored 100/50/10",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Prospect job_department_main, Prospect job_level_main",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "stakeholder_score",
                "display_name": "Stakeholder Score (derived)",
                "purpose": "25% seniority + 25% HP relevance + 20% influence + 15% data completeness + 15% priority. Drives Priority Contact selection, which orders the contacts Content Studio may name. Not shown to a reader",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "All fields above",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "how_to_open",
                "display_name": "Opening Angle, HP Play Focus, Decision Power, Pain Points",
                "purpose": "Synthesized per-contact opener and role-based authority note, grounded in the contact's own record plus account-level evidence. Omitted where evidence does not support the claim",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "INFERRED / SYNTHESIZED"
            }
        ]
    },
    "solution_narrative_opportunity_map": {
        "feature_key": "solution_narrative_opportunity_map",
        "display_name": "Solution Narrative / Opportunity Map",
        "purpose": "Maps customer triggers and tech environment to HP business outcomes and product opportunities",
        # compliance_filings drives regeneration for this feature. It was read
        # by the code but declared by no feature, and `_features_for_dataset`
        # builds the regeneration list from exactly this key - so uploading a
        # filing rebuilt nothing. The client's file-usage mapping names this
        # feature as one of the five it feeds.
        "dependent_datasets": ["firmographics", "technographics", "intent_score", "google_news", "news_events", "prospect_contacts",
                               "compliance_filings"],
        "mapped_fields": [
            {
                "field_key": "account_evidence",
                "display_name": "Account Evidence (verbatim)",
                "purpose": "Per play, the supplied cells the play is built on. Each item carries the verbatim quote plus the dataset and column it came from, and is re-verified against the source data in Python - anything that cannot be matched is deleted rather than published. Items are classed 'trigger' (intent_score / news) or 'context' (firmographics / technographics); a play with no trigger is not generated",
                "dataset_key": "firmographics, technographics, intent_score, google_news, news_events",
                "source_sheet": "1_Firmographics, 4_Technographics, 11_intent_score, Google News RSS, news_events",
                "source_column": "Business Description, Full Tech Stack, Topic, event_headline",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "hp_capability",
                "display_name": "HP Capability",
                "purpose": "What the HP product line does. General product capability, true of HP everywhere - never a finding about this account, and rendered in its own block so it cannot read as account evidence",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "INFERRED / SYNTHESIZED"
            },
            {
                "field_key": "priority",
                "display_name": "Play Priority",
                "purpose": "Critical / High / Medium / Low, by the client's priority table (Sep 2026). Critical is a directly evidenced account initiative plus an independent supporting signal; High is the initiative without that second signal; Medium is relevant signals indicating potential but no confirmed initiative; Low is contextual or indirect evidence only. The per-check tags (verified evidence, timing trigger, HP fit) are no longer published - the SEA Limited reference application shows priority alone - but the checks still run, still order the plays and remain in the payload as the audit trail. No numeric opportunity score is computed: HP_ABX_v3_final defines none. The model never supplies any of this",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "scale_statement",
                "display_name": "Quantified Impact (derived)",
                "purpose": "A qualitative statement of the opportunity's scale, composed in Python from named source fields only - employee range, the technologies detected for that play's area, the highest intent composite the play cites, and a verified news figure where one is cited. calculation_basis lists every field used so the statement can be re-derived by hand. HP_ABX_v3_final requires numeric impact to recalculate from stored inputs and a formula; no HP impact formula exists here, so the impact is kept qualitative as the spec directs. The model is never asked for it and cannot alter it",
                "dataset_key": "firmographics, technographics, intent_score, google_news",
                "source_sheet": "1_Firmographics, 4_Technographics, 11_intent_score, Google News RSS",
                "source_column": "Number Of Employees Range, Full Tech Stack, Topic / Composite Score, event_headline",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "target_contacts",
                "display_name": "Entry Path Contacts",
                "purpose": "Real contacts from this account's own roster whose title or department matches the play's remit, resolved on word boundaries against stakeholder_contacts_grid. Where none matches the card says so explicitly - a buyer persona is never invented",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Prospect job_title, Prospect job_department_main",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "narrative_context",
                "display_name": "Business Outcome Context",
                "purpose": "Company context for outcome framing",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Business Description",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "technology_stack",
                "display_name": "Technology Stack Context",
                "purpose": "Current technology stack for solution framing",
                "dataset_key": "technographics",
                "source_sheet": "4_Technographics",
                "source_column": "Full Tech Stack",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "intent_topic",
                "display_name": "Intent Topic Relevance",
                "purpose": "Research topics for opportunity alignment",
                "dataset_key": "intent_score",
                "source_sheet": "11_intent_score",
                "source_column": "Topic, Composite Score",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "trigger_signal",
                "display_name": "Trigger Signal (OpportunityPlay.triggerSignal)",
                "purpose": "Live event trigger driving the opportunity",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data (Primary) / news_events (Add-on)",
                "source_column": "title, summary",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "business_outcome",
                "display_name": "Quantified Business Outcome & Products",
                "purpose": "Synthesized HP value proposition and recommended product portfolio",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "INFERRED / SYNTHESIZED"
            }
        ]
    },
    "tech_landscape": {
        "feature_key": "tech_landscape",
        "display_name": "Technographic Map",
        "purpose": "Comprehensive mapping of installed hardware, software, cloud, security, and web technologies",
        "dependent_datasets": ["technographics", "technology_detections", "webstack",
                               "tech_breakdown", "hp_category_intent"],
        "mapped_fields": [
            {
                "field_key": "technology_category",
                "display_name": "Technology Category (DeviceEstateEntry.category)",
                "purpose": "Software/hardware domain category",
                "dataset_key": "technographics",
                "source_sheet": "4_Technographics (Primary) / technology_detections (Ref)",
                "source_column": "Category, department_onet_codes",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "vendor_product",
                "display_name": "Vendor / Product (DeviceEstateEntry.vendor, product)",
                "purpose": "Installed vendor name and product",
                "dataset_key": "technographics",
                "source_sheet": "4_Technographics (Primary) / technology_detections (Ref)",
                "source_column": "Full Tech Stack, vendor",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "detection_confidence",
                "display_name": "Detection Confidence (TechStackEntry.confidence)",
                "purpose": "Confidence score of detection",
                "dataset_key": "technology_detections",
                "source_sheet": "technology_detections",
                "source_column": "score",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "first_last_seen",
                "display_name": "First / Last Seen Date",
                "purpose": "Recency dates for technology detection",
                "dataset_key": "technology_detections",
                "source_sheet": "technology_detections",
                "source_column": "first_seen_at, last_seen_at",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "website_tech",
                "display_name": "Website Tech Stack",
                "purpose": "CMS, SSL, Web Server, Hosting, CDN, Framework, Analytics",
                "dataset_key": "webstack",
                "source_sheet": "5_Tech_Breakdown (merged into webstack)",
                "source_column": "Tech Breakdown - Cms, - Ssl, - Web Server, - Hosting, - Cdn, - Framework, - Analytics",
                "data_type": "DETERMINISTIC"
            }
        ]
    },
    "objection_playbook": {
        "feature_key": "objection_playbook",
        "display_name": "Objection Playbook",
        "purpose": "Anticipated competitor objections, reframes, proof points, and counter-questions",
        "dependent_datasets": ["technographics", "tech_breakdown", "firmographics",
                               "prospect_contacts"],
        "mapped_fields": [
            {
                "field_key": "incumbent_technology",
                "display_name": "Incumbent Technology Context",
                "purpose": "Competitor technologies in place for weakness framing",
                "dataset_key": "technographics",
                "source_sheet": "4_Technographics",
                "source_column": "Full Tech Stack, category columns",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "company_description",
                "display_name": "Company Description Context",
                "purpose": "Account business model for objection context",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Business Description",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "evidence",
                "display_name": "Per-Area Technographics Evidence",
                "purpose": "For each HP contest area, the verbatim technographics cells naming a competing vendor, with the column each came from. Built in Python and never rewritten by the model. Where an area names no vendor the string says so explicitly - that records only what this export reports and is never treated as evidence that no such vendor, capability or process exists at the account",
                "dataset_key": "technographics",
                "source_sheet": "4_Technographics",
                "source_column": "Full Tech Stack, category columns",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "evidence_website_fallback",
                "display_name": "Per-Area Website Technology Evidence (fallback)",
                "purpose": "Used only when 4_Technographics holds no data for the account: every technology the website breakdown names (page metadata columns skipped), matched against the same vendor tokens. The evidence string names tech_breakdown and technology_evidence_source records which source a card used. Website technology says nothing about the device, print or security estate. With neither source, no card is written",
                "dataset_key": "tech_breakdown",
                "source_sheet": "5_Tech_Breakdown",
                "source_column": "all category columns",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "likely_raiser",
                "display_name": "Topic Owner",
                "purpose": "Who at this account would own the subject an objection touches. Resolved against prospect_contacts job titles and departments on word boundaries; falls back to the HP contest area name when no contact clearly owns it. likely_raiser_source records which applied. This names a topic owner, never someone who has raised the objection",
                "dataset_key": "prospect_contacts",
                "source_sheet": "3_Prospects",
                "source_column": "Prospect job_title, Prospect job_department_main",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "objection_synthesis",
                "display_name": "Objection, Reframe & Counter Question",
                "purpose": "Anticipated buyer push-back a seller should prepare for, the HP reframe, and the next question to ask. Hypothetical by construction - not statements made by any contact, and never attributed to a person. Grounded strictly in that area's own technographics evidence plus the firmographics Business Description; introduces no vendor, product or fact absent from them",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "INFERRED / SYNTHESIZED"
            }
        ]
    },
    "content_studio": {
        "feature_key": "content_studio",
        "display_name": "Content Studio",
        "purpose": "Generates personalized sales collateral, emails, and pitch decks tailored to target personas",
        "dependent_datasets": ["prospect_contacts", "company_personas", "job_openings",
                               "firmographics"],
        "mapped_fields": [
            {
                "field_key": "client_target_role",
                "display_name": "Client Target Role (buying committee)",
                "purpose": "Target personas come from the client's own buying committee before any generic archetype; a role with no contact is offered as a role and never given a name.",
                "dataset_key": "company_personas",
                "source_sheet": "Persona coverage",
                "source_column": "target_persona, buying_committee_angle, contact_name, contact_status",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "named_persona",
                "display_name": "Named Persona Contact",
                "purpose": "Target contact title and department",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Title, Department",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "role_type_proxy",
                "display_name": "Role-Type Persona Proxy",
                "purpose": "Fallback persona constructed from open hiring roles",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "title, normalized_title, seniority",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "company_context",
                "display_name": "Company Context for Personalization",
                "purpose": "Industry and business description context",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Business Description, industry fields",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "generated_content",
                "display_name": "Generated Content Collateral",
                "purpose": "Synthesized personalized sales messaging and assets",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "INFERRED / SYNTHESIZED"
            }
        ]
    },
    "strategy_chat": {
        "feature_key": "strategy_chat",
        "display_name": "Strategy Chat",
        "purpose": "Interactive account strategy Q&A grounded in full cached account snapshot",
        # compliance_filings drives regeneration for this feature. It was read
        # by the code but declared by no feature, and `_features_for_dataset`
        # builds the regeneration list from exactly this key - so uploading a
        # filing rebuilt nothing. The client's file-usage mapping names this
        # feature as one of the five it feeds.
        #
        # prospect_contacts: `stakeholders_count` is read from the Stakeholder
        # Map grid, which a contacts upload republishes. This feature sits after
        # stakeholder_map in this dict, and `_features_for_dataset` runs them in
        # dict order, so it reads the new grid rather than the old one.
        "dependent_datasets": ["firmographics", "company_hierarchy", "technographics", "webstack", "job_openings", "google_news", "news_events", "intent_score", "technology_detections",
                               "prospect_contacts", "compliance_filings"],
        "mapped_fields": [
            {
                "field_key": "firmographics_context",
                "display_name": "Firmographics Context",
                "purpose": "Company identity, size, revenue, location",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "All firmographic fields",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "hierarchy_context",
                "display_name": "Hierarchy Context",
                "purpose": "Corporate structure",
                "dataset_key": "company_hierarchy",
                "source_sheet": "2_Company_Hierarchy",
                "source_column": "Parent Company Name, Ultimate Parent Name",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "tech_context",
                "display_name": "Technographics Context",
                "purpose": "Full tech stack",
                "dataset_key": "technographics",
                "source_sheet": "4_Technographics",
                "source_column": "Full Tech Stack",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "webstack_context",
                "display_name": "Webstack Context",
                "purpose": "Web infrastructure stack",
                "dataset_key": "webstack",
                "source_sheet": "5_Tech_Breakdown (merged into webstack)",
                "source_column": "Tech Breakdown - Cms, - Ssl, - Web Server, - Hosting, - Cdn, - Framework, - Analytics",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "hiring_context",
                "display_name": "Hiring & Job Openings Context",
                "purpose": "Open roles and hiring priorities",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "title, normalized_title, seniority",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "event_context",
                "display_name": "News & Events Context",
                "purpose": "Recent news and company events",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data (Primary) / news_events (Add-on)",
                "source_column": "title, summary, pubDate",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "intent_context",
                "display_name": "Intent Context",
                "purpose": "Intent research scores",
                "dataset_key": "intent_score",
                "source_sheet": "11_intent_score",
                "source_column": "Topic, Composite Score",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "tech_detections_ref",
                "display_name": "Technology Detections Reference",
                "purpose": "Detected tech signals",
                "dataset_key": "technology_detections",
                "source_sheet": "technology_detections",
                "source_column": "vendor, score",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "chat_response",
                "display_name": "Synthesized Strategy Answer",
                "purpose": "LLM response grounded in account snapshot",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "INFERRED / SYNTHESIZED"
            }
        ]
    },
    "message_evaluator": {
        "feature_key": "message_evaluator",
        "display_name": "Message Evaluator",
        "purpose": "Evaluates sales outreach messages against target persona requirements and guardrails",
        "dependent_datasets": ["prospect_contacts", "company_personas", "job_openings"],
        "mapped_fields": [
            {
                "field_key": "client_target_role",
                "display_name": "Client Target Role (buying committee)",
                "purpose": "Persona targets fall back to the client's target roles before the hiring proxy, so a role the client asked for outranks one inferred from job postings.",
                "dataset_key": "company_personas",
                "source_sheet": "Persona coverage",
                "source_column": "target_persona, buying_committee_angle, contact_name, contact_status",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "named_persona",
                "display_name": "Named Persona Target",
                "purpose": "Target contact title, department, and seniority",
                "dataset_key": "prospect_contacts",
                "source_sheet": "14_Prospect_Contacts",
                "source_column": "Title, Department, Seniority",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "role_type_proxy",
                "display_name": "Role-Type Persona Proxy",
                "purpose": "Fallback persona constructed from open hiring roles",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "title, normalized_title, seniority",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "evaluation_score",
                "display_name": "Evaluated Messaging Score & Feedback",
                "purpose": "Synthesized message effectiveness score and guardrail check",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "INFERRED / SYNTHESIZED"
            }
        ]
    },
    "content_messaging": {
        "feature_key": "content_messaging",
        "display_name": "Content Messaging",
        "purpose": "Constructs core messaging pillars (challenge, benefit, proof points) tailored to the account",
        # compliance_filings drives regeneration for this feature. It was read
        # by the code but declared by no feature, and `_features_for_dataset`
        # builds the regeneration list from exactly this key - so uploading a
        # filing rebuilt nothing. The client's file-usage mapping names this
        # feature as one of the five it feeds.
        "dependent_datasets": ["firmographics", "technographics", "intent_score", "google_news", "news_events",
                               "compliance_filings"],
        "mapped_fields": [
            {
                "field_key": "business_description",
                "display_name": "Business Description Context",
                "purpose": "Pillar framing context",
                "dataset_key": "firmographics",
                "source_sheet": "1_Firmographics",
                "source_column": "Business Description",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "technology_stack",
                "display_name": "Technology Stack Context",
                "purpose": "Challenge and benefit framing context",
                "dataset_key": "technographics",
                "source_sheet": "4_Technographics",
                "source_column": "Full Tech Stack",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "intent_topic",
                "display_name": "Intent Topic Relevance",
                "purpose": "Proof point relevance context",
                "dataset_key": "intent_score",
                "source_sheet": "11_intent_score",
                "source_column": "Topic, Composite Score",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "news_event_proof",
                "display_name": "News Event Proof Points",
                "purpose": "Live event evidence for messaging proof points",
                "dataset_key": "google_news",
                "source_sheet": "google_news_rss_data (Primary) / news_events (Add-on)",
                "source_column": "title, summary",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "generated_pillars",
                "display_name": "Generated Messaging Pillars",
                "purpose": "Synthesized value propositions and proof point pillars",
                "dataset_key": None,
                "source_sheet": None,
                "source_column": None,
                "data_type": "INFERRED / SYNTHESIZED"
            }
        ]
    },
    "intent_demand_signals": {
        "feature_key": "intent_demand_signals",
        "display_name": "Intent & Demand Signals",
        "purpose": "HP category intent scores (primary), the Bombora signals that support each category with their exact scores, the account technologies that confirm them, and the Hiring Signals section (Hiring_Signals_Rule_Set_Final.docx)",
        # technographics and webstack are Explorium sheets 4 and 5, read directly
        # to confirm which supporting signals are backed by technology in use.
        "dependent_datasets": ["hp_category_intent", "intent_score", "intent_topics", "job_openings",
                               "technographics", "webstack"],
        "mapped_fields": [
            {
                "field_key": "hp_category_score",
                "display_name": "HP Category Intent Score (Step 1, primary score)",
                "purpose": "Per HP category (PCs, Workstations, Poly, Printers, 3D Printers): Intent Score, Intent Trend, Buying Stage and Research Volume, shown as received on the graph and cards. The primary HP category is simply the highest-scoring one",
                "dataset_key": "hp_category_intent",
                "source_sheet": "Intent Data (Wide)",
                "source_column": "Intent Score (/100), Intent Trend, Buying Stage, Research Volume",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "hp_category_context",
                "display_name": "Category Topics, Keywords, Geo & Window",
                "purpose": "Topics Researched, Keywords Matched, Related Technologies, Geo Source and First / Latest Intent Date per category, as received. The row is matched to the account by Domain",
                "dataset_key": "hp_category_intent",
                "source_sheet": "Intent Data (Wide)",
                "source_column": "Topics Researched, Keywords Matched, Related Technologies, Geo Source, First Intent Date, Latest Intent Date",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "supporting_topics",
                "display_name": "Supporting Intent Signals (Step 2)",
                "purpose": "Bombora topics grouped into the signal families that support each category (e.g. GPT / LLMs, AI chips / GPU, data analytics, vector databases, AI / machine learning for Workstation), each with its exact 11_intent_score score. Context only - they never change the category score",
                "dataset_key": "intent_score",
                "source_sheet": "11_intent_score",
                "source_column": "Topic, Composite Score",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "topic_name",
                "display_name": "Topic Name (IntentTopic.topic)",
                "purpose": "Research topic name",
                "dataset_key": "intent_score",
                "source_sheet": "11_intent_score",
                "source_column": "Topic",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "composite_score",
                "display_name": "Composite Intent Score (IntentTopic.compositeScore)",
                "purpose": "Composite research surge score",
                "dataset_key": "intent_score",
                "source_sheet": "11_intent_score",
                "source_column": "Composite Score",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "intent_level",
                "display_name": "Level of Intent / Category Tier",
                "purpose": "Intent category tier",
                "dataset_key": "intent_topics",
                "source_sheet": "10_Intent_Topics",
                "source_column": "Level Of Intent",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "provider_domain",
                "display_name": "Account / Domain Match",
                "purpose": "The intent export's company domain, checked against the account's domain. A different domain is a mismatch and its topics are not attached to the account",
                "dataset_key": "intent_topics",
                "source_sheet": "10_Intent_Topics",
                "source_column": "Company Website",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "observation_date",
                "display_name": "Observation Date",
                "purpose": "Bombora Date Stamp for the export, shown as received. The export does not state its window length",
                "dataset_key": "intent_topics",
                "source_sheet": "10_Intent_Topics",
                "source_column": "Date Stamp",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "topic_theme",
                "display_name": "Theme / HP Category per Topic",
                "purpose": "Each topic mapped to a broad theme and, only where the topic names one, an HP category, by the versioned dictionary in services/hp/intent_topic_map.py. Ambiguous and near-miss topics stay Other / Unmapped and are flagged for review",
                "dataset_key": "intent_score",
                "source_sheet": "11_intent_score",
                "source_column": "Topic",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "theme_summary",
                "display_name": "Theme / HP Category Max & Average",
                "purpose": "Max = highest Composite Score in the group; Average = sum of Composite Scores / number of included topics. Excluded topics never enter the aggregate. Trend is shown only against a prior window from the same provider and scoring definition",
                "dataset_key": "intent_score",
                "source_sheet": "11_intent_score",
                "source_column": "Composite Score",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "supporting_evidence",
                "display_name": "Confirming Technologies (Steps 3-4)",
                "purpose": "Technologies in the account's own stack that confirm a supporting signal (e.g. PyTorch, Keras for AI / machine learning), each with the sheet and column it came from. A signal with no confirming technology is shown as research only; intent never creates a recommendation on its own",
                "dataset_key": "technographics, webstack",
                "source_sheet": "4_Technographics, 5_Webstack",
                "source_column": "Category columns / Full Tech Stack; Technologies Used By Company Website",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "job_selection",
                "display_name": "Jobs Linked to the Account",
                "purpose": "A job belongs to the account on domain + company name + country code. A job whose location names another country is dropped; a blank location, or one naming no country, is kept. Two-code rows (MY; SG, JP; TH) go to the account the location names. Location is never shown",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "company_domain, company_name, account_country_code, location",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "job_window",
                "display_name": "Last 12 Months",
                "purpose": "Only jobs first seen in the 12 months to the PredictLeads pull date (18 Sep 2026); a job with no first_seen_at is dropped. Open and closed postings both count",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "first_seen_at",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "job_postings",
                "display_name": "Job Postings Tile",
                "purpose": "Count of the selected jobs, labelled Last 12 months",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "row count",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "hybrid_pct",
                "display_name": "Hybrid Roles Tile",
                "purpose": "Share of the selected jobs whose contract types contain hybrid, remote or work from home; hidden when 0",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "contract_types",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "onet_family",
                "display_name": "What They're Hiring For",
                "purpose": "Jobs per O*NET job family; the six largest, the rest (and jobs with no family) as Other",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "onet_data.family",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "tags",
                "display_name": "Tech Named in Job Ads",
                "purpose": "How many jobs mention each tag, top 30, without the company's own name or non-tech tags (Internship, Contractor, Business Development, Customer success, Marketing Campaigns, Advertising, Social Media)",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "tags",
                "data_type": "DETERMINISTIC"
            },
            {
                "field_key": "hiring_theme",
                "display_name": "Hiring Signals for HP",
                "purpose": "Each job's O*NET code mapped to one of nine HP themes by the rule set table (first match wins); one card per theme with jobs, showing up to five titles most frequent first and the theme's HP product, service and solution",
                "dataset_key": "job_openings",
                "source_sheet": "job_openings",
                "source_column": "onet_data.code, title",
                "data_type": "DETERMINISTIC"
            }
        ]
    }
}

@router.get("", response_model=list[FeatureMappingResponse])
def list_features_mapping(current_user: dict = Depends(require_super_admin)):
    return list(FEATURE_MAPPINGS.values())

@router.get("/dependencies/reverse", response_model=list[ReverseDependencyResponse])
def list_reverse_dependencies(current_user: dict = Depends(require_super_admin)):
    result = []
    for key, info in DATASET_REGISTRY.items():
        mapped_feats = []
        for feat_key, feat_info in FEATURE_MAPPINGS.items():
            if key in feat_info["dependent_datasets"]:
                mapped_feats.append(feat_key)

        result.append({
            "dataset_key": key,
            "display_name": info["display_name"],
            "mapped_features": mapped_feats,
            "is_mapped": len(mapped_feats) > 0
        })
    return result

@router.get("/{feature_key}", response_model=FeatureMappingResponse)
def get_feature_mapping(feature_key: str, current_user: dict = Depends(require_super_admin)):
    key_clean = feature_key.strip().lower()
    if key_clean not in FEATURE_MAPPINGS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Feature '{feature_key}' not found in registry."
        )
    return FEATURE_MAPPINGS[key_clean]
