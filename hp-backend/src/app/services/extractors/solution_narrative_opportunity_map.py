import hashlib
import json
import logging
import re
from datetime import UTC, datetime

from bson import ObjectId

from app.core.llm import generate_gpt4o_json_completion
from app.database.mongodb import get_db
from app.observability import pipeline
from app.services.extractors import recent_news_signals as news_feed
from app.services.extractors.datasets import (
    account_display_name,
    account_domain,
    find_file_path,
    read_dataset_records,
    read_dataset_rows,
    requires_local_datasets,
    without_model_headline,
)
from app.services.extractors.grounding import (
    HP_PRODUCT_LINES,
    GroundingReport,
    build_corpus,
    check_text,
    filter_enum_list,
    strip_unsourced_urls,
)
from app.services.extractors.intent_demand_signals import (
    _carries_buying_signal,
    _match_provider_account,
    _parse_category_file,
)
from app.services.extractors.recent_news_signals import extract_recent_news_signals
from app.services.extractors.tech_versions import spellings, superseded
from app.services.hp import (
    case_studies as cs,
    evidence_tier,
    intent_topic_map as tm,
    rulebook as rb,
    time_windows,
)
from app.services.hp.guardrails import tier_language_faults
from app.services.regen import (
    context as run_context,
    manifest as regen_manifest,
    store as widget_store,
)

logger = logging.getLogger(__name__)

def _find_file_path(rel_path: str) -> str | None:
    """Shared implementation - see datasets.py."""
    return find_file_path(rel_path)

def _read_dataset_records(account_id: str, dataset_key: str) -> list[dict]:
    """Rows for one dataset. Shared implementation - see datasets.py.

    Non-strict: requires_local_datasets on the entry point below has already
    established that this account's files are present, so a miss here means the
    dataset simply is not registered for this account.
    """
    return read_dataset_records(account_id, dataset_key, strict=False)

# ==============================================================================
# OPPORTUNITY SCORING AND EVIDENCE DISCIPLINE
#
# Every table below describes HP's product lines or a fixed scoring band.
# Nothing here is specific to any account: vendors, contacts, industries and
# figures are all read from the uploaded files at runtime.
# ==============================================================================

NL = chr(10)

# 19 - each play now carries an HP case study as its proof point, chosen from
#      the HP lines the play itself names. A card cached before the corpus
#      existed has an empty slot and must be rebuilt rather than reused.
# 20 - a customer cited by a higher-priority surface is not repeated here where
#      the corpus offers an equally good alternative.
# 21 - the Rulebook's service plays are published alongside the hardware ones.
# 22 - instructions aimed at whoever writes the copy no longer appear on a
#      service play as a caveat for the seller to confirm.
# 23 - service plays carry an entry path: the roster contacts who own that
#      opportunity type, and a next step composed from the rule's own offering
#      and the evidence that matched it, quoted in the account's own spelling.
# 25 - a prohibition appears once, under the warning, instead of also
#      inside the quoted text above it.
# 26 - a rule whose own text says the rulebook holds no detail about the
#      offering qualifies a recommendation rather than being one.
# 27 - routing is a path rather than a gate, so a rule fires on its own
#      evidence; Part B only; one play per opportunity type; and a
#      market-blocked family is never offered.
#
# Service plays are built by `services/hp/rulebook.py` rather than by the
# prompt, so a change to that module does not move any other input to the
# fingerprint. Bumping this is what makes a matcher change rebuild them.
# 29 - the client's Critical/High/Medium/Low priority table. The logic landed
#      without this bump, so every account kept serving the cached pre-table
#      plays: the version is part of the cache fingerprint, so unchanged version
#      means unchanged fingerprint means the new code never runs.
# 30 - proof on the service plays (client's F10 "keep default"), and the
#      case-study ranking reordered to the client's 25 Sep keys: use case
#      first, then industry. Both change what a stored play carries, so the
#      version moves with them or the cache serves the old plays.
# 31 - a 3D route (the fifth of the client's own five), v4's 80-160 word band
#      on the play narrative, and the HP Category Intent file's research themes
#      added to the corpus so the strongest intent signal can reach a play.
# 32 - the client's relevance ladder: an offering "may be relevant" on one
#      source of evidence and "is relevant" only on two, enforced on the prose
#      rather than only stated in the prompt.
# 33 - generated prose names the account from the audit sheet (DEC-052).
# 34 - 27 Sep feedback: quantified_impact and entry_path leave the brief with
#      the boxes that showed them, and a version this account's own export has
#      superseded may not carry a play or appear in its prose.
# 35 - a model number is not a version: the first cut of that rule read Office
#      365 as older than Office 2016 and a Catalyst 6500 as an older 6503.
# Not bumped for the 8 Oct news-only triggers (see NEWS_ONLY_TRIGGER_LIMIT): the
# prompt and evidence change only for an account with no tech stack and no
# intent (6 of 220), whose evidence fingerprint changes anyway; a bump would
# rerun the model on the other 214 for identical output. Regenerate those six.
OPPORTUNITY_PROMPT_VERSION = 35
MAX_PLAYS = 5

# Raw news headlines offered as triggers normally, and the cap on gated Live
# Signals items when the account has nothing else (no tech stack, no intent).
NEWS_TRIGGER_LIMIT = 10
NEWS_ONLY_TRIGGER_LIMIT = 30

# HP_ABX_v3_final defines NO numeric opportunity score for this feature. Plays
# are ordered by how many of its three checks they meet, with trigger recency as
# the tie-break. Any weighted score here would be invented, so there is none.
SPEC_CHECKS = ("verified_evidence", "timing_trigger", "hp_fit")

# Priority, per the client's table (Sep 2026). The SEA Limited reference
# application shows only these four tags, so the three per-check tags are no
# longer published - the checks themselves still run and still order the plays,
# they are just not surfaced as tags of their own.
#
# The table turns on two questions the checks already answer:
#
#   Is a specific initiative directly evidenced?   -> verified_evidence
#   Does an independent second signal support it?  -> timing_trigger
#
#   Critical  a specific initiative AND an independent supporting signal
#   High      a specific initiative, but no second independent signal
#   Medium    no specific initiative, but relevant signals indicate potential
#   Low       contextual or indirect evidence only
#
# Medium and Low are separated by whether any account signal actually attaches
# to this play: a play with signals but no confirmed initiative is Medium, and
# one resting on context alone is Low.
PRIORITY_CRITICAL = "Critical"
PRIORITY_HIGH = "High"
PRIORITY_MEDIUM = "Medium"
PRIORITY_LOW = "Low"

# Highest first - the display order, and the sort key's ranking.
PRIORITY_ORDER = (PRIORITY_CRITICAL, PRIORITY_HIGH, PRIORITY_MEDIUM, PRIORITY_LOW)


def _priority_for(has_initiative: bool, has_supporting_signal: bool,
                  has_any_signal: bool) -> str:
    """The play's priority tag, by the client's table.

    `has_initiative` is a directly evidenced account initiative or activity.
    `has_supporting_signal` is a second, independent signal for the same
    opportunity. `has_any_signal` is whether anything at all attaches to this
    play, which is what separates Medium from Low.
    """
    if has_initiative:
        return PRIORITY_CRITICAL if has_supporting_signal else PRIORITY_HIGH
    return PRIORITY_MEDIUM if has_any_signal else PRIORITY_LOW

# The spec's exact wording when no official HP proof point can be sourced.
# Client ruling, 24 Sep: when there is nothing to show, leave the section out
# and write nothing. Set to None rather than deleted, so the field still exists
# for anything reading the payload and the wording returns by restoring the
# string if the client changes position (the decision is still with Sahaj).
NO_PROOF_POINT = None

# What a play carries when the model will not return a timing note. It used to
# be a Python sentence ("No timing signal for this play appears in this
# account's data - confirm ..."), which is gap wording the client must never
# see (21 Oct). Now nothing is shown - the UI hides an empty field - and the
# reason stays internal, in the run's `dropped` notes. None rather than deleted,
# like NO_PROOF_POINT, so the field still exists for anything reading it.
DEFAULT_TIMING_NOTE = None

# How many rewrites a play gets for a prose fault before it is published anyway.
MAX_PROSE_REWRITES = 2

# v4's word band for an Opportunity Map play, measured across the sentences a
# seller actually reads as one narrative: what HP does, the argument bridging
# the evidence to it, the timing caveat and the owner angle. The title, proof
# point and CTA are labels and links rather than narrative, so they are not
# counted.
PLAY_MIN_WORDS = 80
PLAY_MAX_WORDS = 160
PLAY_NARRATIVE_FIELDS = ("hp_capability", "inference", "timing_note", "owner_angle")

# Used to title a discovery area, so it never inherits the model's sales title.
PLAY_DISPLAY_NAMES = {
    "workstation": "Z by HP Workstations",
    "poly": "Poly Collaboration",
    "pc": "HP Elite / Pro PCs",
    "print": "HP Enterprise Print / MPS",
    "daas": "HP Anyware / DaaS",
    # Added 25 Sep. The client's logic deck names five routes - 3D Printing,
    # Workstations, PC/Devices, Print, Poly - and 3D was the only one with no
    # play. DEC-039 settles that a route is evidence-led: the absence of a
    # Rulebook 3D rule does not block a recommendation the account evidence
    # supports, and 63 of the 89 case studies are 3D.
    "3d": "HP Multi Jet Fusion (3D)",
}

# Recency bands, matching the D1 scale already used by Live Signals.
RECENCY_BANDS = [(30, 10.0), (90, 8.0), (180, 6.0), (270, 4.0), (365, 2.0)]

PLAY_RESOURCE_URLS = {
    "workstation": "https://www.hp.com/us-en/workstations.html",
    "poly": "https://www.hp.com/us-en/poly.html",
    "pc": "https://www.hp.com/us-en/laptops.html",
    "print": "https://www.hp.com/us-en/services/workforce-solutions/document-printing/managed-print-services.html",
    "daas": "https://www.hp.com/us-en/services/workforce-solutions/workforce-computing/managed-device-services.html",
    "security": "https://www.hpwolf.com/",
    "3d": "https://www.hp.com/us-en/printers/3d-printers.html",
}
DEFAULT_RESOURCE_URL = "https://www.hp.com/us-en/services/workforce-solutions/learning-hub.html"

# Which roles plausibly own each play family. Matched on word boundaries against
# the contact's title, and against the normalised department.
PLAY_OWNER_TITLE_TOKENS = {
    "workstation": ["engineering", "technology development", "business intelligence",
                    "analytics", "design", "product development", "architect", "research"],
    "poly": ["collaboration", "communications", "applications", "end user",
             "workplace", "operations"],
    "pc": ["end user", "procurement", "information technology", "service", "operations"],
    "print": ["procurement", "facilities", "administration", "general affairs", "operations"],
    "daas": ["information technology", "procurement", "infrastructure", "cloud", "operations"],
    "3d": ["engineering", "product development", "manufacturing", "production",
           "design", "research", "operations", "supply chain"],
}
PLAY_OWNER_DEPARTMENTS = {
    "workstation": ["Engineering & Technical", "Information Technology"],
    "poly": ["Information Technology", "Operations"],
    "pc": ["Information Technology", "Operations"],
    "print": ["Operations", "Information Technology", "Finance"],
    "daas": ["Information Technology", "Engineering & Technical"],
    "3d": ["Engineering & Technical", "Operations"],
}

# Who owns each of the rulebook's eight opportunity types, in the same
# vocabulary `_match_play_contacts` already uses for the five product plays.
#
# Authored here rather than derived: the rulebook says which HP offering fits a
# signal and says nothing about who at an account would own it. Keyed on the
# opportunity type rather than the rule, because all twenty Care Pack rules
# reach the same people and a per-rule table would be twenty ways of saying
# "IT service owners".
#
# Matching still only ever returns people already on this account's roster -
# `_match_play_contacts` scores real contacts and invents nobody.
OPPORTUNITY_OWNER_TITLE_TOKENS = {
    "workforce experience": ["end user", "service", "workplace", "employee",
                             "information technology", "operations", "support"],
    "security": ["security", "risk", "compliance", "governance",
                 "information technology", "infrastructure"],
    "support and care pack": ["service", "support", "operations", "procurement",
                              "information technology", "maintenance"],
    "lifecycle and sustainability": ["sustainability", "procurement", "asset",
                                     "general affairs", "operations", "finance"],
    "deployment and configuration": ["infrastructure", "information technology",
                                     "operations", "procurement", "end user",
                                     "deployment"],
    "poly support": ["collaboration", "communications", "end user", "workplace",
                     "operations"],
    "print and scan": ["procurement", "facilities", "administration",
                       "general affairs", "operations"],
    "enterprise ai": ["data", "analytics", "business intelligence",
                      "technology development", "architect", "innovation"],
}
OPPORTUNITY_OWNER_DEPARTMENTS = {
    "workforce experience": ["Information Technology", "Operations"],
    "security": ["Information Technology", "Operations"],
    "support and care pack": ["Information Technology", "Operations"],
    "lifecycle and sustainability": ["Operations", "Finance",
                                     "Information Technology"],
    "deployment and configuration": ["Information Technology", "Operations"],
    "poly support": ["Information Technology", "Operations"],
    "print and scan": ["Operations", "Information Technology", "Finance"],
    "enterprise ai": ["Information Technology", "Engineering & Technical"],
}


# Signal vocabulary per play family. At least one cited evidence quote must
# contain one of these, or the trigger -> implication -> solution chain does not
# hold and the play is not generated. Product semantics, not account data.
PLAY_SIGNAL_TOKENS = {
    "workstation": ["design", "engineering", "cad", "simulation", "modeling", "modelling",
                    "3d", "rendering", "research and development", "analytics",
                    "data insights", "machine learning", "artificial intelligence",
                    "ai", "product development", "autocad", "catia", "solidworks"],
    "poly": ["collaboration", "meeting", "conferencing", "video", "remote", "hybrid",
             "flexible working", "communication", "communications", "workplace", "teams"],
    "pc": ["workforce", "employee", "workplace", "flexible working", "device", "laptop",
           "desktop", "endpoint", "productivity", "windows", "refresh"],
    "print": ["print", "printing", "document", "documents", "paper", "scanning",
              "records", "archive", "mfp", "workflow", "workflows"],
    # Device MANAGEMENT vocabulary only. "cloud" matched Adobe Creative Cloud and
    # Atlassian Cloud, which say nothing about managing a device estate; a bare
    # "fleet" or "asset" is worse on this account, where the intent file carries
    # vehicle-fleet maintenance and financial asset tokenisation.
    "daas": ["intune", "workspace one", "airwatch", "jamf", "manageengine", "sccm",
             "ivanti", "tanium", "azure ad", "okta", "device management",
             "endpoint management", "device lifecycle", "mobile device", "mdm",
             "uem", "it asset management", "endpoint"],
    # Additive manufacturing only. "3d" alone is deliberately absent: it also
    # reads 3D rendering and 3D modelling, which are workstation work, and the
    # workstation family already claims those.
    "3d": ["3d printing", "3d printer", "3d printers", "additive manufacturing",
           "multi jet fusion", "prototyping", "prototype", "tooling", "jigs",
           "fixtures", "end-use parts", "rapid prototyping"],
}

# Phrases that disqualify a corpus item for a play even when a token matched.
# Astra is an automotive conglomerate: "fleet maintenance software" is vehicles,
# "asset tokenization" is finance, "ai chips" is silicon. None is an IT estate.
PLAY_EXCLUDE_TOKENS = {
    "daas": ["vehicle", "vehicles", "fleet maintenance", "tokenization",
             "tokenisation", "ai chips"],
    "pc": ["vehicle", "vehicles", "server"],
    "workstation": ["vehicle", "vehicles"],
}

# Which HP category in the category intent file governs each play's timing.
# The intent hierarchy is: the category file decides whether a category has a
# buying signal at all; Bombora topics only support a signal the file already
# carries. A play whose governing category says No Signal cannot take its timing
# from a Bombora topic, however high that topic scores.
#
# daas has no category of its own in the file - it is a way of buying PCs, not
# an HP category - so it inherits PC's verdict. A play mapped to None here is
# ungoverned and keeps the old behaviour.
PLAY_PRIMARY_CATEGORY = {
    "workstation": tm.CAT_WORKSTATION,
    "poly": tm.CAT_POLY,
    "pc": tm.CAT_PC,
    "print": tm.CAT_PRINT,
    "daas": tm.CAT_PC,
    "3d": tm.CAT_3D,
}


def _play_relevance_fault(verified: list, texts) -> tuple:
    """(tier, rung, faults) for a play's prose under the client's ladder.

    The tier is computed from the play's OWN verified evidence - the same
    independent-pipeline count section C uses everywhere else - so a play
    resting on one dataset cannot word an offering as settled. Firmographics
    and contacts describe the account rather than evidencing a need, so they do
    not corroborate; that is `evidence_tier`'s rule, not a new one here.
    """
    tier = evidence_tier.tier_for(verified or [], hp_addressable=True)
    rung = evidence_tier.relevance_for(tier["tier"])
    faults = []
    for text in texts:
        faults.extend(tier_language_faults(text, tier["tier"]))
    return tier, rung, faults


def _play_shape_fault(play: dict, play_key: str, eligible_keys) -> str | None:
    """Why one model play cannot be read at all, or None.

    Only the families the prompt offered: an invented key has no signal
    vocabulary, so the HP-fit check would wave it through and publish it as a
    High/Critical opportunity. And a wrong-typed field drops this play alone -
    iterating a number raised and took the whole Opportunity Map down.
    """
    if play_key not in PLAY_SIGNAL_TOKENS or play_key not in eligible_keys:
        return "not one of the eligible play families offered"
    for field in ("account_evidence", "hp_products"):
        value = play.get(field)
        if value not in (None, "") and not isinstance(value, list):
            return "%s is not a list" % field
    return None


def _play_length_fault(play: dict) -> tuple:
    """(word count, rewrite note) for a play narrative outside v4's band.

    The note is None when the play is inside 80-160 words, or when it has no
    narrative at all - an empty play is a different fault, already handled.
    """
    words = sum(len(str(play.get(f) or "").split()) for f in PLAY_NARRATIVE_FIELDS)
    if not words or PLAY_MIN_WORDS <= words <= PLAY_MAX_WORDS:
        return words, None
    fix = ("Expand the inference - that is where the argument goes."
           if words < PLAY_MIN_WORDS
           else "Tighten it; do not drop a field to get there.")
    return words, ("the narrative for this play ran to %d words. hp_capability, "
                   "inference, timing_note and owner_angle together must total "
                   "between %d and %d words. %s"
                   % (words, PLAY_MIN_WORDS, PLAY_MAX_WORDS, fix))


def _intent_timing_gate(category_file: dict, account_match_ok: bool) -> tuple[dict, dict]:
    """Which HP categories may let a Bombora topic act as a timing trigger.

    Returns (allowed_by_category, report). A category is allowed when the
    category file gives it a buying stage - the intent widget's own test,
    imported rather than restated so the two can never drift apart. That test
    also consults the keyword gate, which is empty by client instruction, so in
    practice the buying stage alone decides.

    Two deliberate exemptions, both because silence is not the same as a denial:

      * No category file on record - the account has never been scored, which is
        not the file saying "No Signal". Topics keep their trigger role and the
        report says the gate was not applied, so a reader can see it.
      * A file that does not cover this account (mismatch/unverified) - same
        reasoning, and the domain check below already removes foreign topics.
    """
    report = {"applied": False, "reason": None, "allowed": [], "blocked": []}

    if not account_match_ok:
        report["reason"] = ("The intent export does not match this account's domain, so no "
                            "Bombora topic is treated as a timing trigger.")
        report["applied"] = True
        return {}, report

    if category_file.get("status") != "matched":
        report["reason"] = (
            "No HP Category Intent file covers this account, so category intent cannot "
            "confirm or deny a buying signal. Bombora topics keep their timing role and "
            "the resulting plays are unconfirmed by category intent.")
        return {}, report

    report["applied"] = True
    allowed = {}
    for name, entry in (category_file.get("categories") or {}).items():
        if _carries_buying_signal(entry):
            allowed[name] = entry
            report["allowed"].append(f"{name} ({entry.get('score')}/100, {entry.get('stage')})")
        elif entry.get("quality_flags"):
            terms = ", ".join(f"'{f['term']}'" for f in entry["quality_flags"])
            report["blocked"].append(f"{name} rests on noisy keyword {terms}")
        else:
            report["blocked"].append(
                f"{name} carries no buying stage in the category file")

    report["reason"] = (
        "Bombora topics may carry timing only for categories the HP Category Intent file "
        "gives a buying stage: "
        + ("; ".join(report["allowed"]) if report["allowed"] else "none qualify")
        + (". Blocked: " + "; ".join(report["blocked"]) if report["blocked"] else "."))
    return allowed, report


def _topic_governing_categories(topic: str) -> set:
    """HP categories a Bombora topic could speak for.

    Uses the same conservative dictionary as the intent widget. A topic the
    dictionary maps to no HP category governs none, so it cannot be gated on one
    and stays context - it was never evidence of a specific category's timing.
    """
    mapped = tm.map_topic(topic).get("hp_category")
    return {mapped} if mapped else set()


# Language that claims a buying moment the evidence cannot establish. Wrong
# whatever the subject.
OVERCLAIM_ALWAYS = [
    "now is the perfect time", "perfect time", "perfect fit", "the right time to",
    "is ready to", "are ready to", "guarantees", "ensures", "fully compatible",
    "must have", "ideal time",
]

# Wrong only when predicated on THIS ACCOUNT. "Their operations require advanced
# engineering capability" is an unsupported claim about Astra; "design workloads
# that require high-performance computing" describes a class of work and is fine.
# Banning the bare word deleted a valid play three runs in a row.
OVERCLAIM_IF_ABOUT_ACCOUNT = [
    "require", "requires", "required", "needs", "need to", "will need",
]

# Markers that a sentence is talking about the account rather than a workload,
# a product class or the seller.
ACCOUNT_SUBJECT_MARKERS = [
    "their", "they", "the account", "the company", "the organisation",
    "the organization", "the business", "the client", "the customer",
]


NO_CONTACT_NOTE = "No matching contact identified in supplied data."


def _token_present(token: str, text: str) -> bool:
    """Word-boundary containment. A plain substring test matches 'it' inside
    'quality' and 'digital', which produces nonsense matches."""
    if not token or not text:
        return False
    return re.search(r"(?<![a-z0-9])" + re.escape(token.lower()) + r"(?![a-z0-9])",
                     text.lower()) is not None


def _norm_text(s: str) -> str:
    """Whitespace- and case-insensitive form, for verbatim quote checking."""
    return " ".join(str(s or "").split()).lower()


def _has_overclaim(text: str, company_name: str = "") -> list[str]:
    """Overclaiming terms in generated prose.

    Checked per sentence: a mention of the account in one sentence must not
    condemn an unrelated sentence elsewhere in the same paragraph.
    """
    found: list[str] = []
    company_tokens = [w for w in _norm_text(company_name).split() if len(w) > 3]

    for sentence in re.split(r"[.;]", str(text or "")):
        s = _norm_text(sentence)
        if not s:
            continue

        for term in OVERCLAIM_ALWAYS:
            if term in s and term not in found:
                found.append(term)

        about_account = (
            any(m in s for m in ACCOUNT_SUBJECT_MARKERS)
            or any(tok in s for tok in company_tokens)
        )
        if about_account:
            for term in OVERCLAIM_IF_ABOUT_ACCOUNT:
                if _token_present(term, s) and term not in found:
                    found.append(term)

    return sorted(found)


def _recency_score(event_dt, now) -> float:
    if not event_dt:
        return 0.0
    age = (now - event_dt).days
    if age < 0:
        return 0.0
    for limit, score in RECENCY_BANDS:
        if age <= limit:
            return score
    return 0.0


# Plays whose scale is a function of the employee population rather than of a
# specialist team. Product semantics, not account data.
POPULATION_PLAYS = ("pc", "daas", "poly", "print")

# PLAY_SIGNAL_TOKENS is deliberately broad - it answers "does this evidence touch
# the area at all". Naming the estate needs product-level precision, or "windows"
# drags in Windows Server 2008 and "analytics" drags in Google Analytics.
PLAY_ESTATE_TOKENS = {
    "pc": ["microsoft windows os", "windows 10", "windows 11", "macos", "apple ios",
           "chromeos", "elitebook", "probook", "thinkpad", "latitude", "macbook"],
    "workstation": ["autocad", "autodesk", "catia", "solidworks", "blender",
                    "inventor", "3ds max", "maya", "ansys", "revit"],
    "poly": ["microsoft teams", "zoom", "webex", "g suite", "google workspace",
             "slack", "google meet", "microsoft office 365"],
    "print": ["canon", "epson", "xerox", "ricoh", "brother", "kyocera",
              "lexmark", "papercut", "konica"],
    "daas": ["intune", "workspace one", "airwatch", "jamf", "manageengine",
             "sccm", "ivanti", "tanium", "microsoft azure ad mfa", "okta"],
}
# Never counted as part of a client-device estate.
ESTATE_EXCLUDE = ("server", "datacenter", "data center")


def _build_scale_statement(play_key: str, verified: list[dict], corpus: list[dict],
                           firmo_row: dict, stack: list[str]) -> dict | None:
    """A qualitative scale statement for the play, assembled from named source
    fields only.

    HP_ABX_v3_final: "If a number cannot be reproduced from saved inputs and a
    clear formula, remove the number and keep the impact qualitative." There is
    no HP impact formula here, so this states the scale of the opportunity from
    the account's own record instead of projecting a saving.

    Returns the statement plus the field-by-field basis, or None when no source
    field carries anything.
    """
    fragments: list[str] = []
    basis: list[str] = []

    # -- population, from firmographics -------------------------------------
    employees = str(firmo_row.get("Number Of Employees Range") or "").strip()
    if employees and play_key in POPULATION_PLAYS:
        fragments.append(f"{employees} employee estate")
        basis.append(f"firmographics -> Number Of Employees Range ({employees})")

    # -- estate, from technographics ----------------------------------------
    tokens = PLAY_ESTATE_TOKENS.get(play_key, [])
    # Word boundaries, not substrings: "g suite" is inside "Adobe Digital
    # Marketing Suite" and "windows" is inside "Windows Server 2008".
    detected = [s for s in stack
                if any(_token_present(t, _norm_text(s)) for t in tokens)
                and not any(_token_present(x, _norm_text(s)) for x in ESTATE_EXCLUDE)]
    detected = list(dict.fromkeys(detected))
    if detected:
        shown = ", ".join(detected[:4])
        fragments.append(f"{shown} detected in the technology stack")
        basis.append(f"technographics -> Full Tech Stack ({len(stack)} items; "
                     f"{shown} detected)")
    elif stack:
        # Absence is absence from THIS export, never a claim about the account.
        fragments.append(f"no vendor for this area appears among the {len(stack)} "
                         f"technologies in this account's technographics export")
        basis.append(f"technographics -> Full Tech Stack ({len(stack)} items; "
                     f"no vendor for this area detected)")

    # -- demand, from the intent topics this play cites -----------------------
    intent_hits = [(v.get("composite_score"), v["quote"]) for v in verified
                   if v.get("composite_score")]
    if intent_hits:
        score, topic = max(intent_hits, key=lambda x: x[0])
        fragments.append(f'research interest in "{topic}" at composite {score:.0f}')
        basis.append(f'intent_score -> Topic "{topic}" (Composite Score {score:.0f})')

    # -- investment, from a news headline this play cites ---------------------
    for v in verified:
        if v.get("kind") == "trigger" and re.search(r"\d", v["quote"]) and v.get("dt"):
            fragments.append(f'reported in "{v["quote"]}"')
            basis.append(f'{v["dataset"]} -> {v["field"]} ("{v["quote"]}")')
            break

    if not fragments:
        return None

    return {
        "statement": "; ".join(fragments) + ".",
        "calculation_basis": "Composed from " + "; ".join(basis) + ".",
        "fields_used": len(basis),
    }


def _match_contacts(tokens: list, depts: list, contacts: list[dict]) -> list[dict]:
    """Real contacts from this account's own roster who plausibly own a topic.
    Never invents a persona."""
    scored = []
    for c in contacts:
        title = str(c.get("title") or "")
        dept = str(c.get("normalized_department") or "")
        title_hit = any(_token_present(t, title) for t in tokens)
        dept_hit = dept in depts
        if not (title_hit or dept_hit):
            continue
        rank = (2 if title_hit else 0) + (1 if dept_hit else 0)
        scored.append((rank, c.get("stakeholder_score") or 0, c))
    scored.sort(key=lambda x: (-x[0], -x[1]))

    out = []
    for _rank, _s, c in scored[:2]:
        why = (f"{c.get('influence_type') or 'Contact'} in {c.get('normalized_department')}"
               f" whose title matches this play's remit.")
        out.append({
            "contact_id": c.get("contact_id"),
            "name": c.get("full_name"),
            "title": c.get("title"),
            "influence_type": c.get("influence_type"),
            "why": why,
        })
    return out


def _match_play_contacts(play_key: str, contacts: list[dict]) -> list[dict]:
    """Owners of one of the five product plays."""
    return _match_contacts(PLAY_OWNER_TITLE_TOKENS.get(play_key, []),
                           PLAY_OWNER_DEPARTMENTS.get(play_key, []), contacts)


def _match_opportunity_contacts(opportunity_type: str, contacts: list[dict]) -> list[dict]:
    """Owners of one of the rulebook's eight opportunity types."""
    key = _norm_text(opportunity_type)
    return _match_contacts(OPPORTUNITY_OWNER_TITLE_TOKENS.get(key, []),
                           OPPORTUNITY_OWNER_DEPARTMENTS.get(key, []), contacts)


def _service_plays(db, corpus: list, country: str, roster: list) -> tuple:
    """The HP services this account's own evidence earns, from the Rulebook.

    Kept entirely separate from the five hardware plays above, and deliberately
    so on three counts:

    1. **Nothing can regress.** The rulebook's 95 service rules have no
       representation in this feature today, so service plays either appear
       beside the existing ones or nothing changes. Threading them through the
       existing prompt would put the working five at risk for no gain.

    2. **The text is approved, not generated.** A rule's `System action` is
       what HP permits a seller to say about that offering; C 03 is "Use exact
       facts" and C 05 is "optional means optional". Passing it through the
       model to be reworded is the one thing that could turn an approved
       sentence into an unapproved one, so it is carried verbatim and no model
       is involved in building these at all.

    3. **C 02 forbids the alternative.** "The engine must not reopen the
       original HP files": the facts come from the matched rule and nowhere
       else.

    Returns `(plays, notes)` - notes being the rules that fired but were
    withheld, and any family blocked in this market, both published so a
    partly-empty section is explicable rather than looking broken.
    """
    book = rb.load(db)
    if not book.get("rules"):
        return [], []

    routes = rb.route(book, corpus)
    # Part B only. Part A chooses a hardware product, which is what the four
    # product plays above already do from this same corpus - offering both
    # would put two recommendations about the same laptop on one page. Part A
    # belongs in the Technographic Map's recommendation chain, where the
    # deck-backed hardware logic already lives.
    matches = [m for m in rb.candidates(book, corpus, routes, country)
               if m["rule"].get("part") == "B"]
    chosen = rb.select(matches)
    # Family -> the opportunity type it belongs to. Built from the whole
    # routing table, not only the rows that fired: the mapping is static in the
    # document, and deriving it from fired rows alone left every family that
    # reached us through its own rules labelled with its raw code ("WOLF"
    # rather than "Security") and, worse, with no target buyers, because the
    # owner lookup is keyed on the opportunity type.
    route_of = {}
    for row in book.get("routing") or []:
        for family in row.get("families") or []:
            route_of.setdefault(family, row["opportunity_type"])

    def build(match: dict, rank: str) -> dict:
        facts = rb.facts_for(match)

        # The strongest thing a service play can say, and the rule itself asks
        # for it: WXP 07 ends "Mention only the integration that matches the
        # account evidence." Listing all six integration routes when the
        # account runs two of them makes the seller do the narrowing that HP
        # already told us to do.
        #
        # A term the rule NAMES and the account HAS is a direct hit. A term
        # that only came from the observable-terms list is indicative - it says
        # the account is in the right territory, not that HP named it - and the
        # two are labelled differently rather than blended, because the first
        # is far stronger and a seller should be able to tell them apart.
        rule_text = _norm_text(" ".join(
            [match["rule"].get("signal_text") or ""] + (facts["allowed_facts"] or [])))
        named, indicative = [], []
        for term in match["matched_terms"]:
            (named if _token_present(term, rule_text) else indicative).append(term)

        opportunity = route_of.get(match["family"], match["family"])
        owners = _match_opportunity_contacts(opportunity, roster)

        return {
            "play_key": _norm_text(match["rule_label"]).replace(" ", "-"),
            "rule_label": match["rule_label"],
            "source": "rulebook",
            "selection": rank,
            "opportunity_type": route_of.get(match["family"], match["family"]),
            "family": match["family"],
            "title": match["offering"],
            "hp_products": [match["offering"]] if match["offering"] else [],
            # What the seller may say, as the rule's own sentences with the
            # prohibitions lifted out. The card shows this rather than the raw
            # System action, which contains both and made every negative clause
            # appear twice - once in the quote and once in the warning below it.
            #
            # Still verbatim, and still the reason this feature is worth wiring
            # at all: the product plays label their capability line "general HP
            # capability" because a model wrote it. These are HP's sentences.
            "hp_capability": " ".join(facts["allowed_facts"]),
            # The whole action, unpartitioned, for audit. Not rendered.
            "system_action": facts["system_action"],
            "allowed_facts": facts["allowed_facts"],
            "prohibitions": facts["prohibitions"],
            # C 07's second branch, on the card rather than in a log.
            "unverified_conditions": facts["unverified_conditions"],
            "account_evidence": [
                {k: v for k, v in corpus[i].items() if k != "dt"}
                for i in match["evidence_indices"][:6]],
            "evidence_count": len(match["evidence_indices"]),
            "matched_terms": match["matched_terms"],
            # What this account runs that the rule itself names.
            "named_in_rule": named,
            # What put the account in the right territory without the rule
            # naming it.
            "indicative_only": indicative,
            "provenance": facts["provenance"],
            # The same entry path the product plays carry, so a service play is
            # something a seller can act on rather than a rulebook readout.
            #
            # The next step is composed in Python from the rule's own offering
            # and the evidence that matched it. It is deliberately a question
            # about what the account already runs, not a pitch: the rule that
            # produced it says in its own words "Existing use shows possible
            # fit, not buying intent", and C 01 says HP material cannot
            # establish a need.
            # Timeline and next step are gone with the box that showed them
            # (client, 27 Sep). The owners stay - they are this account's own
            # contact rows, matched in Python.
            "entry_path": {
                "target_contacts": owners,
                "target_buyers_source": "prospect_contacts" if owners else "no_match",
                "no_contact_note": None if owners else NO_CONTACT_NOTE,
            },
        }

    plays = []
    if chosen["primary"]:
        plays.append(build(chosen["primary"], "primary"))
    plays.extend(build(m, "secondary") for m in chosen["secondary"])

    notes = [
        "%s withheld: %s" % (m["rule_label"], m["withheld_because"])
        for m in chosen.get("withheld") or []]
    if chosen["primary"] is None and chosen.get("reason"):
        notes.append("no service play: %s" % chosen["reason"])

    # A family the market blocks is named rather than left silently absent. HP
    # IQ is the live case: Version 1.0 is a United States, English-only launch,
    # so for a non-US account its twelve rules can never fire and a seller
    # should be told why instead of wondering where HP IQ went.
    iq = rb.iq_availability(book, country)
    if iq["available"] is False:
        notes.append("HP IQ not offered: %s" % iq["reason"])

    return plays, notes


def _opportunity_fingerprint(corpus_items: list[str], contact_ids: list[str],
                             case_studies_version: str = "",
                             cited_above: set | None = None,
                             rulebook_version: str = "") -> str:
    payload = {
        "prompt_version": OPPORTUNITY_PROMPT_VERSION,
        "evidence": sorted(corpus_items),
        "contacts": sorted(contact_ids),
        # A play stores its proof point, so reloading the case-study corpus has
        # to rebuild the plays that cite it. The account's own evidence does not
        # change when HP's corpus is corrected.
        "case_studies_version": case_studies_version,
        # Which studies the Objection Playbook has claimed. A play avoids those
        # where it can, so a playbook that re-allocates leaves these plays
        # citing a customer that is now taken - this rebuilds them instead.
        "cited_above": sorted(cited_above or ()),
        # Service plays are stored on this widget, so reloading the rulebook
        # has to rebuild them.
        "rulebook_version": rulebook_version,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def generate_opportunity_map_plays_with_gpt4o(account_id: str) -> dict:  # noqa: PLR0912, PLR0915 - branch-heavy extractor predates the lint gate
    db = get_db()
    now = datetime.now(UTC)

    account_doc = None
    if ObjectId.is_valid(account_id):
        account_doc = db["accounts"].find_one({"_id": ObjectId(account_id)})
    company_name = account_doc.get("name", "Target Account") if account_doc else "Target Account"

    firmo_records = _read_dataset_records(account_id, "firmographics")
    techno_records = _read_dataset_records(account_id, "technographics")
    intent_records = _read_dataset_records(account_id, "intent_score")
    # Last 12 months only (client, 6 Oct) - the Live Signals window and rule.
    gnews_records = time_windows.recent_news(_read_dataset_records(account_id, "google_news"))
    events_records = time_windows.recent_news(_read_dataset_records(account_id, "news_events"))

    # Step 1 of the intent flow. Read here, not only in the intent widget,
    # because this feature decides which plays claim a buying moment and must
    # not take that from a Bombora topic the category file does not stand behind.
    domain = account_domain(account_id)
    category_file = _parse_category_file(
        read_dataset_rows(account_id, "hp_category_intent"), domain)
    topics_meta_records = _read_dataset_records(account_id, "intent_topics")

    pipeline.step("datasets", "", firmographics=len(firmo_records or []),
                  technographics=len(techno_records or []),
                  intent=len(intent_records or []),
                  intent_topics=len(topics_meta_records or []),
                  hp_category_intent=len((category_file or {}).get("categories") or {}),
                  news=len(gnews_records or []) + len(events_records or []))

    account_match, _observation = _match_provider_account(topics_meta_records, domain)
    # A mismatch means the export belongs to another company. The intent widget
    # already drops those topics; this feature reads the raw rows, so the same
    # check has to be made here or foreign topics would still drive plays.
    account_match_ok = account_match["status"] != "mismatch"
    allowed_categories, intent_gate = _intent_timing_gate(category_file, account_match_ok)

    inst_doc = db["account_instructions"].find_one({"account_id": account_id})
    guard_doc = db["account_guardrails"].find_one({"account_id": account_id})
    instructions_text = inst_doc.get("instructions_text", "").strip() if inst_doc else ""
    guardrails_text = guard_doc.get("guardrails_text", "").strip() if guard_doc else ""

    # ---- deterministic evidence corpus -------------------------------------
    # Every quote the model returns is checked against this. Anything it cannot
    # match is dropped rather than published.
    corpus: list[dict] = []

    bus_desc = ""
    industry_val = employees_val = revenue_val = "N/A"
    if firmo_records:
        f = firmo_records[0]
        c_name = account_display_name(account_id, f)
        if c_name:
            company_name = c_name
        bus_desc = str(f.get("Business Description") or "").strip()
        industry_val = str(f.get("Linkedin Industry Category")
                           or f.get("Naics Description") or "N/A").strip()
        employees_val = str(f.get("Number Of Employees Range") or "N/A").strip()
        revenue_val = str(f.get("Yearly Revenue Range") or "N/A").strip()
        if bus_desc:
            corpus.append({"text": bus_desc, "dataset": "firmographics",
                           "field": "Business Description", "kind": "context"})
        for label, val in (("Number Of Employees Range", employees_val),
                           ("Yearly Revenue Range", revenue_val)):
            if val and val != "N/A":
                corpus.append({"text": val, "dataset": "firmographics", "field": label,
                               "kind": "context"})

    full_tech_stack = []
    if techno_records:
        raw_stack = str(techno_records[0].get("Full Tech Stack") or "").strip()
        full_tech_stack = [s.strip() for s in raw_stack.split(",") if s.strip()]
        for item in full_tech_stack:
            corpus.append({"text": item, "dataset": "technographics",
                           "field": "Full Tech Stack", "kind": "context"})

    intent_rows = []
    for r in intent_records:
        name = str(r.get("Topic") or "").strip()
        try:
            score = float(str(r.get("Composite Score") or 0).strip())
        except (TypeError, ValueError):
            score = 0.0
        if name:
            intent_rows.append({"topic": name, "score": score})
    intent_rows.sort(key=lambda x: -x["score"])

    # A Bombora topic becomes a TIMING TRIGGER only where the HP Category Intent
    # file gives its category a buying signal. Where it does not, the topic is
    # still real research and stays in the corpus as CONTEXT: it may be cited as
    # evidence, but it can no longer make a play look urgent. This is the point
    # where the intent hierarchy is actually enforced - everything downstream
    # reads `kind`.
    for r in intent_rows[:10]:
        governing = _topic_governing_categories(r["topic"])
        if not intent_gate["applied"]:
            kind, why = "trigger", None          # gate not applicable - see report
        elif not account_match_ok:
            # Stated separately from the category reasons below: nothing is wrong
            # with the topic, it simply belongs to another company's export.
            kind, why = "context", "the intent export does not match this account's domain"
        elif not governing:
            # The dictionary maps this topic to no HP category, so no category
            # vouches for it. It was never evidence of a specific line's timing.
            kind, why = "context", "maps to no HP category"
        elif governing & allowed_categories.keys():
            kind, why = "trigger", None
        else:
            kind = "context"
            why = ("category intent reports no buying signal for "
                   + ", ".join(sorted(governing)))
        r["kind"], r["demoted_reason"] = kind, why
        item = {"text": r["topic"], "dataset": "intent_score", "field": "Topic",
                "composite_score": r["score"], "kind": kind}
        if why:
            item["demoted_reason"] = why
        corpus.append(item)

    # The HP Category Intent file's own research themes, as corpus evidence.
    #
    # They were parsed above for the timing gate and then thrown away, so the
    # strongest intent signal an account has could not reach a play. On the
    # pilot account the 3D category scores 34 - its highest - on "product
    # development", "industrial adoption" and "tooling/fixtures", and none of
    # those three words existed anywhere in the corpus. Adding the 3D play
    # family without this would have been inert.
    #
    # `kind` follows the same gate as a Bombora topic: a theme is a timing
    # trigger only where the category file gives its own category a buying
    # signal. These are the file's own themes for that category, so the
    # category vouches for them by construction.
    for _cat_name, _cat_row in (category_file.get("categories") or {}).items():
        if not isinstance(_cat_row, dict):
            continue
        _allowed = _cat_name in allowed_categories if intent_gate["applied"] else True
        for _theme in (_cat_row.get("topics_researched") or []):
            _text_val = str(_theme or "").strip()
            if not _text_val:
                continue
            _item = {"text": _text_val, "dataset": "hp_category_intent",
                     "field": "Topics Researched", "hp_category": _cat_name,
                     "composite_score": _cat_row.get("score"),
                     "kind": "trigger" if _allowed else "context"}
            if not _allowed:
                _item["demoted_reason"] = (
                    "category intent reports no buying signal for %s" % _cat_name)
            corpus.append(_item)

    # A headline the refresh had the model write is not evidence (Live Signals
    # review): the article's own sentence stands in for it.
    gnews_text = [without_model_headline(r) for r in gnews_records]
    news_triggers, seen = [], set()
    for row in gnews_text + events_records:
        headline = str(row.get("event_headline") or row.get("news_announcements")
                       or row.get("summary") or row.get("title") or "").strip()
        if not headline or headline.lower() in seen:
            continue
        seen.add(headline.lower())
        raw_date = str(row.get("event_date") or row.get("effective_date")
                       or row.get("found_at") or "").strip()
        dt = None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d"):
            try:
                dt = datetime.strptime(raw_date[:10], fmt).replace(tzinfo=UTC)
                break
            except (ValueError, TypeError):
                continue
        news_triggers.append({
            "headline": headline, "date": raw_date, "dt": dt,
            "url": str(row.get("event_url") or "").strip(),
        })
    news_triggers.sort(key=lambda t: t["dt"] or datetime.min.replace(tzinfo=UTC),
                       reverse=True)

    # Client, 8 Oct: with no technology stack and no Bombora intent there is
    # almost nothing for a play to match (MINISTRY OF NATIONAL DEFENSE - KR came
    # out empty), so "use relevant data from Live Signals". The Live Signals
    # widget cannot be read here - Live Signals reads this feature, so that
    # would be a cycle in the regeneration graph - so the same raw news goes
    # through Live Signals' own gate (12 months, dated, not future) and dedupe,
    # and every surviving signal is used, headline AND evidence sentence,
    # instead of ten raw headlines.
    news_limit = NEWS_TRIGGER_LIMIT
    if not full_tech_stack and not intent_rows:
        gated, _ = news_feed._apply_gate(
            news_feed._normalize_signals(gnews_text, events_records), now)
        live = news_feed._dedupe(gated)[:NEWS_ONLY_TRIGGER_LIMIT]
        if live:
            news_triggers = [{
                "headline": s["headline"],
                "evidence": s.get("evidence_sentence") or "",
                "date": s["event_date"], "dt": s["_event_dt"],
                "url": s.get("source_url") or "", "dataset": s["dataset"],
            } for s in live]
            news_limit = len(news_triggers)
            pipeline.step("news_only", "%d gated Live Signals news item(s) used: "
                          "no tech stack and no intent" % news_limit)

    for t in news_triggers[:news_limit]:
        corpus.append({"text": t["headline"],
                       "dataset": t.get("dataset") or "google_news / news_events",
                       "field": "event_headline", "date": t["date"], "dt": t["dt"],
                       "url": t["url"], "kind": "trigger"})
        if t.get("evidence"):
            corpus.append({"text": t["evidence"], "dataset": t["dataset"],
                           "field": "evidence_sentence", "date": t["date"],
                           "dt": t["dt"], "url": t["url"], "kind": "trigger"})

    # Only demand a trigger citation when the account actually has triggers to
    # cite - an account with no news or intent data must not be blanked out.
    has_any_trigger_available = any(c.get("kind") == "trigger" for c in corpus)  # noqa: F841 - dead assignment - see the audit note; kept until the intent is confirmed

    # Grounding corpus: every cell of every dataset this feature reads. Used to
    # reject a number, URL or product name the account's own data never carried.
    ground = build_corpus({
        "firmographics": firmo_records,
        "technographics": techno_records,
        "intent_score": intent_records,
        "google_news": gnews_records,
        "news_events": events_records,
    })
    report = GroundingReport(ground, [
        "title", "hp_capability", "inference",
        "proof_point", "source_url", "hp_products",
    ])

    # ---- the account's real roster, for entry paths -------------------------
    grid = widget_store.get(account_id, "stakeholder_contacts_grid", db=db)
    roster = ((grid or {}).get("data") or {}).get("contacts") or []

    fingerprint = _opportunity_fingerprint(
        [c["text"] for c in corpus], [str(c.get("contact_id")) for c in roster],
        cs.knowledge_version(db),
        cs.cited_above(db, account_id, cs.SURFACE_OPPORTUNITIES),
        rb.knowledge_version(db)) + regen_manifest.cache_suffix()
    # The suffix also carries the account's instructions and guardrails, which
    # reach the prompt but were never part of this fingerprint.

    existing = widget_store.get(account_id, "opportunity_narrative_plays", db=db)
    if (existing and existing.get("status") == "available"
            and existing.get("generation_quality") != "degraded"
            and existing.get("data", {}).get("evidence_fingerprint") == fingerprint):
        pipeline.cache_hit("opportunity_narrative_plays")
        widget_store.keep(account_id, "opportunity_narrative_plays")
        return existing

    # ---- versions this account's own export has already moved past ----------
    #
    # The client, 27 Sep, on a card built around Windows 7: "Win 7 went into EOL
    # Jan 2020, unlikely. I think this would have been Win 10, can we please
    # double check on this." The export does say Windows 7 - and says Windows 10
    # in the same cell. Where the file names two versions of one product, only
    # the newer one may carry a play.
    superseded_tech = superseded(
        name.strip()
        for c in corpus if c["dataset"] == "technographics"
        for name in str(c.get("text") or "").split(",")
    )
    if superseded_tech:
        pipeline.step("technology", "%d superseded version(s) not usable as evidence: %s"
                      % (len(superseded_tech), ", ".join(sorted(superseded_tech))))

    # ---- which plays the evidence can actually support -----------------------
    play_menu = {}
    for pk, tokens in PLAY_SIGNAL_TOKENS.items():
        excludes = PLAY_EXCLUDE_TOKENS.get(pk, [])
        hits = [c for c in corpus
                if any(_token_present(tok, _norm_text(c["text"])) for tok in tokens)
                and not any(_token_present(x, _norm_text(c["text"])) for x in excludes)]
        has_timing_trigger = any(h.get("kind") == "trigger" for h in hits)
        # Second gate, at the play rather than the topic. A news event is a
        # timing trigger in its own right and is not gated - dated news reports
        # something that happened. This only withholds timing a play would be
        # taking from Bombora research the category file does not stand behind,
        # which a topic mapped to no HP category can otherwise still supply.
        governing = PLAY_PRIMARY_CATEGORY.get(pk)
        category_blocks_timing = (
            intent_gate["applied"] and governing is not None
            and governing not in allowed_categories)
        if category_blocks_timing:
            has_news_trigger = any(h.get("kind") == "trigger"
                                   and h.get("dataset") != "intent_score" for h in hits)
            has_timing_trigger = has_news_trigger
        # Evidence of ANY kind makes a play eligible. Whether it also carries a
        # timing trigger is check 2's job, and failing that demotes rather than
        # deletes - gating eligibility on it would drop the play instead.
        play_menu[pk] = {
            "eligible": bool(hits),
            "has_timing_trigger": has_timing_trigger,
            "governing_category": governing,
            "category_blocks_timing": category_blocks_timing,
            "items": hits[:6],
        }

    # Resolved here, before the prompt, so the model can write to the function
    # that owns the topic instead of ending the chain at a product.
    play_contacts = {pk: _match_play_contacts(pk, roster) for pk in play_menu}

    menu_lines = []
    for pk, info in play_menu.items():
        if not info["eligible"]:
            menu_lines.append(f"- {pk.upper()}: NO SUPPORTING EVIDENCE - do not propose this play.")
            continue
        quotes = "; ".join(f'"{h["text"][:110]}"' for h in info["items"])
        line = f"- {pk.upper()}: evidence you may cite -> {quotes}"
        owners = play_contacts.get(pk) or []
        if owners:
            who = "; ".join(f'{c["name"]} ({c["title"]})' for c in owners)
            line += NL + f"    topic owners at this account: {who}"
        if not info["has_timing_trigger"]:
            line += NL + ("    NO TIMING SIGNAL for this play - write its inference as "
                          "exploratory and say so plainly.")
            if info["category_blocks_timing"]:
                # Named, so the model writes the real reason instead of implying
                # the account simply has no research on the topic.
                line += NL + (
                    f"    HP category intent reports no buying signal for "
                    f"{info['governing_category']}. Any intent topic listed above is "
                    f"research interest only - do NOT present it as a buying moment.")
        menu_lines.append(line)

    eligible_keys = [k for k, v in play_menu.items() if v["eligible"]]

    # ---- prompt -------------------------------------------------------------
    # Demotion is marked on the topic itself: the model reads this list directly,
    # and an unmarked score here would invite exactly the buying-moment reading
    # the gate exists to prevent.
    intent_lines = [
        f"- {r['topic']} (Composite Score: {r['score']:.0f})"
        + (f" [RESEARCH INTEREST ONLY - {r['demoted_reason']}; not a timing signal]"
           if r.get("demoted_reason") else "")
        for r in intent_rows[:10]]
    news_lines = [f"- {t['headline']} ({t['date'] or 'undated'})"
                  + (f" | {t['evidence']}" if t.get("evidence") else "")
                  + (f" | URL: {t['url']}" if t["url"] else " | URL: none")
                  for t in news_triggers[:news_limit]]

    system_prompt = f"""You are an expert ABM strategist for HP Inc. ("HP"). You identify HP hardware and solution opportunity plays for {company_name}.

ACCOUNT OVERVIEW:
- Company: {company_name}
- Industry: {industry_val}
- Revenue Range: {revenue_val}
- Employee Count Range: {employees_val}
- Business Description: {bus_desc if bus_desc else 'N/A'}

INSTALLED TECHNOLOGY STACK ({len(full_tech_stack)} items):
{', '.join(full_tech_stack[:40]) if full_tech_stack else 'None detected in the supplied exports.'}

INTENT RESEARCH SURGES:
{chr(10).join(intent_lines) if intent_lines else 'None detected.'}

NEWS AND TRIGGER EVENTS:
{chr(10).join(news_lines) if news_lines else 'None detected.'}

ACCOUNT-SPECIFIC CUSTOM INSTRUCTIONS:
{instructions_text if instructions_text else 'None provided.'}

ACCOUNT-SPECIFIC MANDATORY GUARDRAILS:
{guardrails_text if guardrails_text else 'None provided.'}

THE ONE RULE THAT MATTERS: KEEP THE THREE KINDS OF STATEMENT APART.
  ACCOUNT EVIDENCE  - a fact about {company_name} that is written above. Nothing else qualifies.
  HP CAPABILITY     - what an HP product does. True of HP everywhere, not a fact about this account.
  INFERENCE         - your bridge from one to the other. Always hedged.
Never present an HP capability, a product-compatibility claim, or a general business assumption as account evidence. "Their operations require advanced engineering capability" is NOT evidence - nothing above says it. "<a product named in the TECHNOLOGY STACK above> appears in the installed technology stack" IS evidence. Quote the data, do not characterise the business.

EVIDENCE MUST INCLUDE A SIGNAL. The Business Description and the technology stack are CONTEXT. The INTENT RESEARCH SURGES and the NEWS AND TRIGGER EVENTS are SIGNALS. Every play must quote AT LEAST ONE signal, and should also quote context. A play built only on the company description is context with no trigger and will be rejected.

EVIDENCE AVAILABLE PER PLAY - computed from the data above, before you were asked. Propose ONLY the plays marked eligible, and cite from their listed evidence:
{chr(10).join(menu_lines)}

SECURITY TOOLING IS NOT PROOF OF A MANAGEMENT PROBLEM. Endpoint protection, MFA and identity products establish that the account has a security posture. They do NOT establish that device lifecycle management is inefficient, costly or painful. Where a play's evidence is security tooling, say what it does establish and what it does not, then frame the management angle as something to explore.
  GOOD: "indicates an established focus on endpoint security and secure access; combined with the 10,001+ employee estate this may warrant exploring whether device lifecycle management could be simplified".
  BAD: "suggests a focus on efficient device management" - the evidence does not say that.

WHERE A PLAY HAS NO TIMING SIGNAL: its evidence block above is marked NO TIMING SIGNAL. Do NOT imply timing for it and do NOT reach for an unrelated intent topic to manufacture one. Write its inference as exploratory: state what the estate evidence shows, say plainly that this account's data carries no timing signal for it, and name what a seller would need to confirm. "Worth exploring, subject to confirming X" is the correct register. "Now is the time", "the window is open", "immediate" and "urgent" are failures.

WHERE TOPIC OWNERS ARE LISTED for a play, close the chain onto that function: say what the named remit would be weighing, so the seller knows whose problem this is. Use the titles exactly as given. Never invent a name or a title, never say what a person thinks, wants or has decided - the owner is the audience for the play, not a source for it.

THE MIDDLE STEP MUST BE EVIDENCED. It is not enough that a signal exists and an HP product exists. At least one quoted signal must be ABOUT something the play speaks to - design and analytics workloads for workstations, meetings and collaboration for Poly, the employee device fleet for PCs, documents and printing for Print/MPS, device lifecycle management for DaaS. Stacking unrelated signals ("invests in property", "competes in electric vehicles") behind a product is the failure this rule exists to stop.

ELIGIBILITY - generate a play ONLY when this chain holds:
  a named signal that appears above -> a business implication -> an HP solution
Return UP TO 5 plays. Returning 3 well-evidenced plays is BETTER than 5 with one invented. If a product family has no honest chain, leave it out entirely. Do not pad.

FIELDS:
- "play_key": one of workstation | poly | pc | print | daas | 3d
- "title": the play name.
- "account_evidence": a list of 1-4 items, each {{"quote": "...", "statement": "..."}}.
    "quote" MUST be copied VERBATIM from the ACCOUNT OVERVIEW, TECHNOLOGY STACK, INTENT SURGES or NEWS above - an exact substring. It is checked against the source data and any item whose quote cannot be found is DELETED.
    "statement" is your one-line reading of that quote. It must not add any fact the quote does not carry.
- "hp_capability": 1-2 sentences on what the HP line does. This is HP product capability, not an account fact. Do not mention {company_name} in this field.
- "inference": 2-3 hedged sentences bridging the evidence to the capability. This is where the opportunity argument goes.
  RELEVANCE WORDING (the client's own ladder, and it is checked): where this play rests on ONE source of evidence, an HP offering "MAY BE RELEVANT to this opportunity" - never "is relevant", "is a strong fit" or anything that settles it. Only a play corroborated by TWO independent sources may say an offering "is relevant". A play resting on account context alone must not recommend an offering at all.
  LENGTH: hp_capability, inference, timing_note and owner_angle together must total BETWEEN 80 AND 160 WORDS. The inference carries most of that.
- "hp_products": HP product names.
- "proof_point" and "source_url": copied EXACTLY from the NEWS list above, or null. Never invent a URL.
- "timing_note": REQUIRED for any play whose evidence block is marked NO TIMING SIGNAL, otherwise null. One sentence naming what a seller would need to confirm before timing this, e.g. "no refresh cycle, budget window or project is visible in this account's data - confirm the current device refresh schedule before positioning". Never imply timing here.
- "owner_angle": REQUIRED whenever topic owners are listed for the play, otherwise null. One sentence on what that named remit would be weighing. Use the title exactly as given. Never say what the person thinks, wants or has decided.

LANGUAGE - these are failures, not style preferences:
- Never write "require", "will need", "is ready to", "needs", "now is the perfect time", "perfect", "ideal" or "fully compatible" about this account.
- Use "may indicate", "could create an opportunity", "suggests", "is worth exploring".
- Never claim a procurement window is open unless something above says so.

Output JSON:
{{"opportunity_plays": [{{"play_key": "...", "title": "...", "account_evidence": [{{"quote": "...", "statement": "..."}}], "hp_capability": "...", "inference": "...", "hp_products": ["..."], "proof_point": "...", "source_url": null, "timing_note": null, "owner_angle": null}}]}}
"""

    user_prompt = (
        f"Return one opportunity play for each of these play_key values, and no others: "
        f"{', '.join(eligible_keys) if eligible_keys else 'none'}. "
        f"Cite only the evidence listed for that play. Omit any play whose chain does not hold."
    )

    if not eligible_keys:
        logger.warning("opportunity map: no play family has supporting evidence for %s",
                       company_name)

    cleaned_plays: list[dict] = []
    dropped: list[str] = []
    retry_notes: dict = {}
    language_attempts: dict = {}
    # The retry asks the model to fix one fault, and it answers with a slimmer
    # object - dropping fields the first pass had already got right. Keep the
    # first answer so those fields survive the correction.
    first_pass_raw: dict = {}

    # PLR0912 added 25 Sep with v4's word band. The band is one more validation
    # in a chain of identical ones - each checks a field, books a rewrite and
    # continues - and it pushed the count from 40 to 41. Its message-building is
    # already extracted to `_play_length_fault`; extracting the chain itself is
    # a refactor of this whole loop and is not worth the risk for a word count.
    def _process(raw_plays) -> None:  # noqa: PLR0915 - long extractor predates the lint gate
        """One validation pass. Appends survivors to cleaned_plays and records
        why anything else was rejected."""
        if not isinstance(raw_plays, list):
            return
        done = {c["play_key"] for c in cleaned_plays}
        for p in raw_plays:
            if not isinstance(p, dict):
                continue
            if str(p.get("play_key") or "").strip().lower() in done:
                continue

            pk_early = str(p.get("play_key") or "").strip().lower()
            prior = first_pass_raw.get(pk_early)
            if prior:
                # Retry values win; anything it omitted falls back to this play's
                # own earlier answer.
                p = {**prior, **p}
            elif pk_early:
                first_pass_raw[pk_early] = p
            play_key = str(p.get("play_key") or "").strip().lower()
            title = str(p.get("title") or "").strip()
            if not play_key or not title:
                continue
            shape_fault = _play_shape_fault(p, play_key, eligible_keys)
            if shape_fault:
                dropped.append(f"{play_key}: {shape_fault} - play dropped")
                continue

            # --- validate every evidence quote against the source corpus ----
            verified = []
            for item in (p.get("account_evidence") or []):
                if not isinstance(item, dict):
                    continue
                quote = str(item.get("quote") or "").strip()
                if not quote:
                    continue
                # A quote may be a comma-joined group of stack items; match each
                # part so a real citation is not thrown away on formatting.
                parts = [x.strip() for x in quote.split(",") if x.strip()] or [quote]
                matched_parts, match = [], None
                for part in parts:
                    # Intent lines are shown to the model with a "(Composite Score: N)"
                    # suffix that is not part of the stored topic - strip it back off.
                    part = re.sub(r"\s*\(composite score:[^)]*\)\s*$", "", part, flags=re.I).strip()
                    # The model sometimes prefixes a quote with the prompt's own
                    # section heading. That heading is ours, not the account's
                    # data, so it must not be stored as a verbatim quote.
                    part = re.sub(
                        r"^(installed technology stack|intent research surges|"
                        r"news and trigger events|account overview|business description)"
                        r"\s*(\([^)]*\))?\s*:\s*", "", part, flags=re.I).strip()
                    np = _norm_text(part)
                    if not np:
                        continue
                    # Bidirectional: the quote may be a fragment of a long cell, or a
                    # cell may be a fragment of a longer quoted line. The reverse
                    # direction needs a length floor and a word boundary - the tech
                    # stack contains one-letter entries like "C" and "R", which would
                    # otherwise match almost any sentence.
                    hits = []
                    for c in corpus:
                        ct = _norm_text(c["text"])
                        if not ct:
                            continue
                        if np in ct or (len(ct) >= 6 and _token_present(ct, np)):
                            hits.append((len(ct), c))
                    # Prefer the most specific (longest) matching cell.
                    hit = max(hits, key=lambda x: x[0])[1] if hits else None
                    if hit:
                        matched_parts.append(part)
                        # Prefer a trigger-class source when one of the parts is a trigger.
                        if match is None or (hit.get("kind") == "trigger"
                                             and match.get("kind") != "trigger"):
                            match = hit
                if not match:
                    dropped.append(f"{play_key}: unverified quote {quote[:60]!r}")
                    continue

                # Real, in the file, and superseded by a newer version of the
                # same product in that same file. It is not evidence of what
                # the account runs today, so it cannot carry a play.
                stale = [t for t in superseded_tech
                         if any(_token_present(sp, _norm_text(quote))
                                for sp in spellings(t))]
                if stale:
                    dropped.append("%s: %s is superseded in this account's own "
                                   "export - quote not used" % (play_key, stale[0]))
                    retry_notes.setdefault(play_key, (
                        "you cited %s. This account's own technology export also lists a "
                        "NEWER version of the same product, so the older one says nothing "
                        "about what they run today. Cite the newest version, or other "
                        "evidence." % ", ".join(sorted(stale))))
                    continue

                verified.append({
                    "quote": ", ".join(matched_parts),
                    "statement": str(item.get("statement") or "").strip(),
                    "dataset": match["dataset"],
                    "field": match["field"],
                    "kind": match.get("kind", "context"),
                    "composite_score": match.get("composite_score"),
                    "dt": match.get("dt"),
                })

            if not verified:
                dropped.append(f"{play_key}: no verifiable evidence - play dropped")
                continue

            # The chain is "a named SIGNAL -> implication -> HP solution". A
            # business description is context, not a signal, so a play carrying
            # only context has no trigger and does not qualify.
            # Check 2 - a current timing trigger. Failing it demotes the play,
            # it does not delete it: "a partial tile may be retained only if
            # missing fields are explicitly marked".
            has_trigger = any(v.get("kind") == "trigger" for v in verified)
            # Only ask for a trigger when this play's own eligible evidence
            # actually contains one. Asking otherwise is an instruction to
            # fabricate a timing signal.
            if (not has_trigger
                    and play_menu.get(play_key, {}).get("has_timing_trigger")):
                retry_notes.setdefault(play_key, (
                    "you cited only context (business description or technology stack). "
                    "Cite at least one INTENT SURGE or NEWS EVENT from this play's listed evidence"))

            # The middle step of the chain must be evidenced, not asserted: at
            # least one cited quote has to be topically about something this
            # play speaks to. "Invests in low-cost apartments" does not make a
            # printing case, however many such quotes are stacked up.
            # Check 3 - HP fit. Also demotes rather than deletes.
            signal_tokens = PLAY_SIGNAL_TOKENS.get(play_key, [])
            play_excludes = PLAY_EXCLUDE_TOKENS.get(play_key, [])
            # An excluded quote cannot carry the fit check for this play.
            fit_quotes = [v["quote"] for v in verified
                          if not any(_token_present(x, _norm_text(v["quote"]))
                                     for x in play_excludes)]
            evidence_blob = _norm_text(" ".join(fit_quotes))
            hp_fit = bool(signal_tokens) and any(_token_present(tok, evidence_blob)
                                                 for tok in signal_tokens)
            if signal_tokens and not hp_fit:
                dropped.append(f"{play_key}: cited evidence is not topically connected "
                               f"to this play - retained below, marked")

            # --- overclaim guard on the generated prose ---------------------
            prose = " ".join([str(p.get("inference") or ""),
                              " ".join(v["statement"] for v in verified)])
            overclaims = _has_overclaim(prose, company_name)
            if overclaims:
                # First and second attempts go back for a rewrite. After that the
                # play is published anyway with the fault recorded: a wording
                # problem is a far weaker reason to withhold a play than a failed
                # evidence check, and silently deleting one was losing valid
                # opportunities.
                if language_attempts.get(play_key, 0) < 2:
                    language_attempts[play_key] = language_attempts.get(play_key, 0) + 1
                    dropped.append(f"{play_key}: overclaim {overclaims} - sent for rewrite")
                    retry_notes[play_key] = (
                        "you used the banned words " + ", ".join(sorted(set(overclaims)))
                        + " - rewrite with calibrated language")
                    continue
                language_warning = overclaims
                dropped.append(f"{play_key}: overclaim {overclaims} - retained with a "
                               f"language warning after {language_attempts[play_key]} rewrites")
                logger.warning("opportunity map: %s kept despite overclaim terms %s",
                               play_key, overclaims)
            else:
                language_warning = None

            # --- deterministic priority --------------------------------------
            cited_dts = [v["dt"] for v in verified if v.get("dt")]
            newest = max(cited_dts) if cited_dts else None
            cited_intent = [v["composite_score"] for v in verified if v.get("composite_score")]  # noqa: F841 - dead assignment - see the audit note; kept until the intent is confirmed

            contacts = play_contacts.get(play_key) or []
            scale = _build_scale_statement(
                play_key, verified, corpus,
                firmo_records[0] if firmo_records else {}, full_tech_stack)

            checks = {
                "verified_evidence": bool(verified),
                "timing_trigger": bool(has_trigger),
                "hp_fit": bool(hp_fit) if signal_tokens else True,
            }
            checks_met = sum(1 for v in checks.values() if v)
            recency = _recency_score(newest, now)

            # The client's priority table. `verified` is this play's directly
            # evidenced account activity; a timing trigger is the independent
            # second signal that raises High to Critical.
            priority = _priority_for(
                has_initiative=bool(verified),
                has_supporting_signal=bool(has_trigger),
                has_any_signal=bool(verified or has_trigger or signal_tokens),
            )

            timing_note = str(p.get("timing_note") or "").strip() or None
            owner_angle = str(p.get("owner_angle") or "").strip() or None

            # A play with no timing signal must say what would need confirming,
            # rather than quietly reading as though timing were established.
            if not has_trigger and not timing_note:
                if language_attempts.get(play_key, 0) < MAX_PROSE_REWRITES:
                    language_attempts[play_key] = language_attempts.get(play_key, 0) + 1
                    dropped.append(f"{play_key}: no timing signal and no timing_note - sent for rewrite")
                    retry_notes.setdefault(play_key, (
                        "this play has NO TIMING SIGNAL in its evidence. Return a "
                        "timing_note naming what a seller would need to confirm, and keep "
                        "the inference exploratory"))
                    continue
                # Evidence and fit are sound; only the prose is missing. Publish
                # without a timing note rather than deleting the play; the
                # reason is kept here, not on the card.
                timing_note = DEFAULT_TIMING_NOTE
                dropped.append(f"{play_key}: no timing_note returned after "
                               f"{language_attempts[play_key]} rewrites - published "
                               f"without one")
                logger.warning("opportunity map: %s published without a timing note",
                               play_key)

            # Where a real owner was resolved, the chain must reach them.
            if (play_contacts.get(play_key) or []) and not owner_angle:
                if language_attempts.get(play_key, 0) < MAX_PROSE_REWRITES:
                    language_attempts[play_key] = language_attempts.get(play_key, 0) + 1
                    dropped.append(f"{play_key}: owners resolved but no owner_angle - sent for rewrite")
                    retry_notes.setdefault(play_key, (
                        "topic owners were listed for this play. Return an owner_angle "
                        "saying what that named remit would be weighing"))
                    continue
                # The contacts are still on the record and still render; only the
                # sentence about them is absent. That is not worth losing a play.
                dropped.append(f"{play_key}: no owner_angle returned after "
                               f"{language_attempts[play_key]} rewrites - published without it")

            # v4's 80-160 word band for the play narrative. Checked here, with
            # the other prose faults, so a short or bloated play is rewritten
            # once rather than published and measured later. A play that is
            # still out of band after its rewrites is published anyway: the
            # evidence and the fit are sound, and losing the play over its
            # length would be the worse outcome.
            play_words, length_note = _play_length_fault(p)
            if length_note:
                if language_attempts.get(play_key, 0) < MAX_PROSE_REWRITES:
                    language_attempts[play_key] = language_attempts.get(play_key, 0) + 1
                    dropped.append("%s: narrative is %d words; the brief is %d-%d "
                                   "- sent for rewrite"
                                   % (play_key, play_words, PLAY_MIN_WORDS, PLAY_MAX_WORDS))
                    retry_notes.setdefault(play_key, length_note)
                    continue
                dropped.append("%s: still %d words after %d rewrites - published as is"
                               % (play_key, play_words, language_attempts[play_key]))

            # ---- grounding gate ------------------------------------------------
            proof_point = str(p.get("proof_point") or "").strip() or None
            source_url = str(p.get("source_url") or "").strip() or None
            capability = str(p.get("hp_capability") or "").strip()
            inference = str(p.get("inference") or "").strip()

            # Dropping the quote is not enough: the first fix left the evidence
            # citing Windows 10 while the inference still opened on "a mix of
            # legacy systems (Windows 7)". The prose is checked for the same
            # names, and a play that leads on a version its own account has
            # already moved past goes back for a rewrite.
            prose_blob = _norm_text(" ".join((title, capability, inference,
                                              timing_note or "", owner_angle or "")))
            stale_prose = [t for t in superseded_tech
                           if any(_token_present(sp, prose_blob)
                                  for sp in spellings(t))]
            if stale_prose:
                if language_attempts.get(play_key, 0) < MAX_PROSE_REWRITES:
                    language_attempts[play_key] = language_attempts.get(play_key, 0) + 1
                    dropped.append("%s: prose names %s, superseded in this account's "
                                   "own export - sent for rewrite"
                                   % (play_key, stale_prose[0]))
                    retry_notes[play_key] = (
                        "do not mention %s anywhere - not in the title, the capability, "
                        "the inference or any note. This account's own technology export "
                        "lists a NEWER version of that same product, so the older one "
                        "says nothing about what they run today. Write the play from the "
                        "newest version, and do not contrast the two."
                        % ", ".join(sorted(stale_prose)))
                    continue
                dropped.append("%s: still names %s after %d rewrites - published as is"
                               % (play_key, stale_prose[0], language_attempts[play_key]))

            # The client's relevance ladder, before the grounding gate: a play
            # on one pipeline may say an offering "may be relevant", never "is
            # relevant", and a play on context alone may not recommend at all.
            play_tier, play_rung, relevance_faults = _play_relevance_fault(
                verified, (capability, inference))
            if relevance_faults:
                if language_attempts.get(play_key, 0) < MAX_PROSE_REWRITES:
                    language_attempts[play_key] = language_attempts.get(play_key, 0) + 1
                    dropped.append("%s: %s - sent for rewrite"
                                   % (play_key, relevance_faults[0]))
                    retry_notes.setdefault(play_key, (
                        "this play's evidence reaches %s. An HP offering here %s. "
                        "Rewrite hp_capability and inference to that wording and no "
                        "stronger." % (play_tier["tier"],
                                       evidence_tier.RELEVANCE_WORDING[play_rung] % "the offering")))
                    continue
                dropped.append("%s: still overclaims after %d rewrites - published as is"
                               % (play_key, language_attempts[play_key]))

            bad_nums, bad_urls = check_text(
                ground, report, play_key,
                title, capability, inference, proof_point or "", source_url or "",
                timing_note or "", owner_angle or "")

            if bad_nums:
                dropped.append(f"{play_key}: unsourced number(s) {bad_nums} - sent for rewrite")
                retry_notes[play_key] = (
                    "you used the number(s) " + ", ".join(bad_nums)
                    + " which appear nowhere in this account's data - remove them or "
                      "quote a figure that does appear")
                continue

            if bad_urls:
                # A link the uploads never carried is stripped rather than shown.
                dropped.append(f"{play_key}: unsourced URL(s) {bad_urls} - stripped")
                if source_url and source_url in bad_urls:
                    source_url = None
                proof_point = strip_unsourced_urls(ground, proof_point) if proof_point else None
                capability = strip_unsourced_urls(ground, capability)
                inference = strip_unsourced_urls(ground, inference)

            # HP product names are an allow-list, never free text.
            products, bad_products = filter_enum_list(p.get("hp_products"), HP_PRODUCT_LINES)
            if bad_products:
                report.enum_rejected.extend(f"{play_key}: {b}" for b in bad_products)
                dropped.append(f"{play_key}: product(s) outside the HP line list {bad_products} - dropped")

            cleaned_plays.append({
                "play_key": play_key,
                "category_label": play_key.upper(),
                "title": title,
                "priority": priority,
                # checks/checks_met still drive ordering and remain in the
                # payload as the audit trail behind the tag. They are no longer
                # published as tags of their own: the SEA Limited reference
                # application shows priority alone.
                "checks": checks,
                "checks_met": checks_met,
                "trigger_recency": recency,
                "hp_proof_point": None,
                "hp_proof_point_note": NO_PROOF_POINT,
                "hp_proof_point_detail": None,
                "account_evidence": [{k: v for k, v in item.items() if k != "dt"}
                                     for item in verified],
                "hp_capability": capability,
                "inference": inference,
                "timing_note": timing_note,
                "owner_angle": owner_angle,
                "language_warning": language_warning,
                "hp_products": products,
                "hp_resource_url": PLAY_RESOURCE_URLS.get(play_key, DEFAULT_RESOURCE_URL),
                # Composed in Python from named fields; the model never sees or
                # supplies these, so they cannot drift.
                "scale_statement": (scale or {}).get("statement"),
                "calculation_basis": (scale or {}).get("calculation_basis"),
                "scale_fields_used": (scale or {}).get("fields_used", 0),
                "proof_point": proof_point,
                "source_url": source_url,
                # The client, 27 Sep: "Delete the Quantified Impact and
                # Supporting Signal section and timeline entire box with Target
                # buyers and Next steps." The timeline and the call to action
                # were model prose and are gone with the box. The contacts stay:
                # they are matched in Python from this account's own contact
                # rows, the Discovery Areas still list them as "Who to ask",
                # and the feature-mapping contract pins the field by name.
                "entry_path": {
                    "target_contacts": contacts,
                    "target_buyers_source": "prospect_contacts" if contacts else "no_match",
                    "no_contact_note": None if contacts else NO_CONTACT_NOTE,
                },
            })

    if dropped:
        # Always report why a play did not survive - the failure path returns the
        # previous document, which would otherwise discard these reasons.
        logger.warning("opportunity map: dropped %d item(s): %s", len(dropped), dropped)
        pipeline.guardrail(len(dropped), "see the WARNING lines above")

    def _plays_in(answer):
        """The answer's play list, noting a readable but schema-wrong answer as a
        failed call. The JSON helper already counted None; `{}`, a missing key,
        a non-list or a list with no play object in it scored as a success
        there, and must not let an empty map replace a good one. An empty list
        is a legitimate "no chain holds" and is not a failure."""
        raw = answer.get("opportunity_plays") if isinstance(answer, dict) else None
        if answer is not None and eligible_keys and (
                not isinstance(raw, list)
                or (raw and not any(isinstance(x, dict) for x in raw))):
            run_context.note_llm(failed=True)
        return raw

    llm_res = generate_gpt4o_json_completion(system_prompt, user_prompt)
    _process(_plays_in(llm_res))

    # One bounded retry for plays rejected purely for language. The model is told
    # exactly which words it used, rather than being asked again blindly.
    for _round in range(2):
        if not retry_notes:
            break
        faults = NL.join(f"- {k.upper()}: {v}" for k, v in sorted(retry_notes.items()))
        retry_system = system_prompt + (
            NL + NL + "RETRY - YOUR PREVIOUS ANSWER WAS REJECTED." + NL
            + "Each play below was discarded for the stated reason. Fix exactly that, "
              "and return the COMPLETE play object for it - every field - carrying "
              "the parts that were already correct through unchanged." + NL
            + faults + NL
            + "Keep the same evidence where it was accepted. Use calibrated language "
              "(\"may indicate\", \"could create an opportunity\", \"suggests\", "
              "\"is worth exploring\") and never a banned word."
        )
        retry_user = ("Return JSON containing only these plays: "
                      + ", ".join(sorted(retry_notes)) + ".")
        retry_notes = {}
        retry_res = generate_gpt4o_json_completion(retry_system, retry_user)
        _process(_plays_in(retry_res))

    # "Compare narrative rankings for duplicate plays: combine two tiles that use
    # the same trigger, need and HP solution." Same trigger set + same play
    # family is that condition; the survivor keeps both tiles' evidence.
    merged: list[dict] = []
    for play in cleaned_plays:
        triggers = tuple(sorted(_norm_text(v["quote"]) for v in play["account_evidence"]
                                if v.get("kind") == "trigger"))
        key = (play["play_key"], triggers)
        twin = next((m for m in merged if m["_merge_key"] == key), None)
        if twin:
            seen_q = {_norm_text(v["quote"]) for v in twin["account_evidence"]}
            for v in play["account_evidence"]:
                if _norm_text(v["quote"]) not in seen_q:
                    twin["account_evidence"].append(v)
            twin["merged_from"] = twin.get("merged_from", 1) + 1
            dropped.append(f'{play["play_key"]}: merged into an earlier tile with the '
                           f'same trigger and solution')
            continue
        play["_merge_key"] = key
        merged.append(play)
    for m in merged:
        m.pop("_merge_key", None)
    cleaned_plays = merged

    # Spec ordering: all three checks first, then those missing one, tie-broken
    # by how current the cited trigger is.
    # NOTE: this was written as `{...} | {... discovery_areas} if False else {...}`.
    # The `if False` made the first arm unreachable, which is the only reason the
    # undefined name `discovery_areas` never raised. Collapsed here to the arm
    # that actually executes - behaviour is unchanged. If the union was the real
    # intent, `discovery_areas` needs defining and the condition needs replacing.
    published = {p["play_key"] for p in cleaned_plays}
    withheld = sorted({d.split(":")[0].strip() for d in dropped} - published)
    if withheld:
        logger.warning("opportunity map: %d play(s) withheld entirely: %s",
                       len(withheld), withheld)

    # Priority first, since that is now what the card shows; checks_met still
    # separates plays inside a band, and trigger recency breaks the remaining
    # ties as before.
    cleaned_plays.sort(key=lambda x: (PRIORITY_ORDER.index(x["priority"]),
                                      -x["checks_met"],
                                      -x.get("trigger_recency", 0.0)))
    cleaned_plays = cleaned_plays[:MAX_PLAYS]

    # A play that fails the HP-fit check is not an HP opportunity. It is retained
    # as a discovery area - what we can see, what is missing, what to confirm -
    # with the sales narrative stripped, because the evidence has not earned one.
    discovery_areas: list[dict] = []
    opportunities: list[dict] = []
    for play in cleaned_plays:
        if play["checks"].get("hp_fit", True):
            opportunities.append(play)
            continue
        entry = dict(play)
        # The offering's name alone. It used to carry " - no supporting
        # evidence in this account's data", gap wording the client must never
        # see (21 Oct); being listed under Discovery areas already says it.
        entry["title"] = PLAY_DISPLAY_NAMES.get(play["play_key"], play["play_key"].upper())
        # `hp_proof_point` is listed even though proof points are attached after
        # this split: a discovery area has no HP narrative for a case study to
        # support, and the day the order changes this is what keeps that true.
        for field in ("inference", "hp_capability", "hp_resource_url",
                      "owner_angle", "proof_point", "source_url", "hp_proof_point",
                      "hp_proof_point_note", "hp_proof_point_detail"):
            entry[field] = None
        entry["hp_products"] = []
        discovery_areas.append(entry)
        dropped.append(f'{play["play_key"]}: fails the HP-fit check - moved to '
                       f'discovery areas, sales narrative removed')
    cleaned_plays = opportunities
    pipeline.step("plays", "%d opportunity, %d discovery area(s)"
                  % (len(opportunities), len(discovery_areas)))

    # One HP case study per play, attached in Python after the split so that a
    # play demoted to a discovery area never spends one.
    #
    # The study is chosen from the play's own `hp_products` - the HP lines it
    # already argues for, validated against the enum above - so a proof point
    # can only ever support the offering the play names. The model neither
    # writes nor sees it: it is forbidden from naming a customer outside this
    # account's evidence, which is right for prose it invents and would rule
    # out every case study.
    #
    # It is deliberately NOT passed through `check_text`. That gate verifies
    # against THIS account's uploads and drops a number it cannot find; a case
    # study's figures belong to another company entirely and were verified at
    # load time against their own source.
    # No customer is cited on two plays, nor on a play the Objection Playbook
    # already cites: several HP lines share one corpus line, so the same story
    # would otherwise fill several cards across the account.
    corpus_industry = cs.normalise_industry(industry_val)
    elsewhere = cs.cited_above(db, account_id, cs.SURFACE_OPPORTUNITIES)
    here: set = set()
    for play in cleaned_plays:
        lines = []
        for product in play.get("hp_products") or []:
            lines.extend(line for line in cs.lines_for_hp_line(product)
                         if line not in lines)
        point = cs.allocate(db, lines, industry=corpus_industry,
                            signals=cs.signals_for_opportunity(
                                play.get("title"), play.get("opportunity_type")),
                            taken=elsewhere, used_here=here)
        if point:
            # Same shape as the Objection Playbook stores: the sentence to read,
            # and the record behind it for the customer, industry and link. One
            # shape means one way to render a proof point.
            play["hp_proof_point"] = point["text"]
            play["hp_proof_point_note"] = None
            play["hp_proof_point_detail"] = point
            if point.get("study_id"):
                here.add(point["study_id"])

    # The Rulebook's service plays. Built from the same corpus the hardware
    # plays reason over, so a seller can see both came from the same evidence.
    account_country = ""
    if firmo_records:
        account_country = str(firmo_records[0].get("Country Name")
                              or firmo_records[0].get("Country") or "").strip()
    try:
        service_plays, service_notes = _service_plays(
            db, corpus, account_country, roster)
    except Exception:
        # A rulebook that is missing or half-loaded must not take the feature
        # down with it; the hardware plays are older and stand alone.
        logger.exception("opportunity map: service plays failed")
        service_plays, service_notes = [], []

    # Proof on the service plays too. The client answered "keep default" (yes)
    # to F10 on 24 Sep; until now only the hardware plays carried a study, so a
    # WXP or Care Pack play showed a recommendation with nothing behind it.
    # They allocate after the hardware plays and share `here`, so the same
    # customer is never cited twice in one Opportunity Map.
    for splay in service_plays:
        s_lines: list = []
        for product in (splay.get("hp_products") or [splay.get("offering")]):
            s_lines.extend(line for line in cs.lines_for_product_text(str(product or ""))
                           if line not in s_lines)
        if not s_lines:
            continue
        s_point = cs.allocate(db, s_lines, industry=corpus_industry,
                              signals=cs.signals_for_opportunity(
                                  splay.get("title"), splay.get("opportunity_type")),
                              taken=elsewhere, used_here=here)
        if s_point:
            splay["hp_proof_point"] = s_point["text"]
            splay["hp_proof_point_detail"] = s_point
            if s_point.get("study_id"):
                here.add(s_point["study_id"])

    if cleaned_plays or discovery_areas or service_plays:
        plays_payload = {
            "account_id": account_id,
            "feature_key": "solution_narrative_opportunity_map",
            "widget_key": "opportunity_narrative_plays",
            "data_classification": "inferred",
            "status": "available",
            "data": {
                "evidence_fingerprint": fingerprint,
                "total_plays_count": len(cleaned_plays),
                "opportunity_plays": cleaned_plays,
                "discovery_count": len(discovery_areas),
                "discovery_areas": discovery_areas,
                "dropped": dropped,
                # Rulebook-backed HP services, chosen in Python and carrying
                # HP's own approved wording. Separate from `opportunity_plays`
                # because they are a different kind of thing: those are a
                # model's reading of the account, these are a rule the account
                # matched.
                "service_plays": service_plays,
                "service_play_count": len(service_plays),
                "service_notes": service_notes,
                "rulebook_version": rb.knowledge_version(db),
                "grounding_report": report.as_dict(),
                # Why each play was or was not allowed to claim a buying moment.
                # Published rather than logged: a play that reads as exploratory
                # should be traceable to the category verdict that made it so.
                "intent_timing_gate": intent_gate,
            },
            "source_datasets": ["firmographics", "technographics", "intent_score",
                                "hp_category_intent", "intent_topics",
                                "google_news", "news_events", "prospect_contacts"],
            "extracted_at": now,
            "updated_at": now,
        }
    else:
        # Legacy paths keep the previous plays; under the engine a model
        # failure is already kept from replacing them, and otherwise "no play
        # met the threshold" is the truthful result for these inputs.
        if (run_context.current() is None and existing
                and existing.get("status") == "available"):
            pipeline.cache_hit("opportunity_narrative_plays", "kept - this run produced nothing to replace it")
            return existing
        plays_payload = {
            "account_id": account_id,
            "feature_key": "solution_narrative_opportunity_map",
            "widget_key": "opportunity_narrative_plays",
            "data_classification": "inferred",
            "status": "pending",
            "data": {
                "evidence_fingerprint": None,
                "total_plays_count": 0,
                "opportunity_plays": [],
                "dropped": dropped,
                # Internal reason only (data_gaps; the client UI hides it).
                "notice": ("No opportunity play met the evidence threshold, or the model "
                           "returned no usable play. No plays are invented."),
            },
            "source_datasets": ["firmographics", "technographics", "intent_score",
                                "google_news", "news_events", "prospect_contacts"],
            "extracted_at": now,
            "updated_at": now,
        }

    widget_store.put(account_id, "opportunity_narrative_plays", plays_payload, db=db)
    return plays_payload


@requires_local_datasets(
    "firmographics", "google_news", "intent_score", "news_events", "prospect_contacts", "technographics",
)
@pipeline.feature("solution_narrative_opportunity_map")
def extract_solution_narrative_opportunity_map(account_id: str,
                                               parts=("core", "triggers")) -> list[dict]:
    """The Opportunity Map. `parts` selects what is published: the regeneration
    engine runs the context card + plays ("core") and the trigger signals
    ("triggers") as two producers, because the triggers are a copy of the news
    feed and news reads the plays."""
    db = get_db()
    now = datetime.now(UTC)

    firmo_records = _read_dataset_records(account_id, "firmographics")
    techno_records = _read_dataset_records(account_id, "technographics")
    intent_records = _read_dataset_records(account_id, "intent_score")

    results = []

    # 1. Widget: opportunity_context_card
    bus_desc = ""
    if firmo_records and len(firmo_records) > 0:
        bus_desc = (str(firmo_records[0].get("Business Description") or "")).strip()

    tech_stack_items = []
    if techno_records and len(techno_records) > 0:
        raw_stack = (str(techno_records[0].get("Full Tech Stack") or "")).strip()
        if raw_stack:
            tech_stack_items = [s.strip() for s in raw_stack.split(",") if s.strip()]

    top_intent_topics = []
    for r in intent_records:
        t_name = (str(r.get("Topic") or "")).strip()
        c_score_raw = (str(r.get("Composite Score") or "0")).strip()
        try:
            c_score = int(float(c_score_raw))
        except (ValueError, TypeError):
            c_score = 0

        if t_name:
            top_intent_topics.append({
                "topic_name": t_name,
                "composite_score": c_score
            })

    top_intent_topics.sort(key=lambda x: x["composite_score"], reverse=True)

    has_context = bool(bus_desc or tech_stack_items or top_intent_topics)

    if has_context:
        context_payload = {
            "account_id": account_id,
            "feature_key": "solution_narrative_opportunity_map",
            "widget_key": "opportunity_context_card",
            "data_classification": "deterministic",
            "status": "available",
            "data": {
                "business_description": bus_desc,
                "full_tech_stack_sample": tech_stack_items,
                "total_tech_items_count": len(tech_stack_items),
                "top_intent_topics": top_intent_topics[:10],
                "total_intent_topics_count": len(top_intent_topics)
            },
            "source_datasets": ["firmographics", "technographics", "intent_score"],
            "extracted_at": now,
            "updated_at": now
        }
    else:
        context_payload = {
            "account_id": account_id,
            "feature_key": "solution_narrative_opportunity_map",
            "widget_key": "opportunity_context_card",
            "data_classification": "deterministic",
            "status": "empty",
            "data": {},
            "source_datasets": ["firmographics", "technographics", "intent_score"],
            "extracted_at": now,
            "updated_at": now
        }

    if "core" in parts:
        widget_store.put(account_id, "opportunity_context_card", context_payload, db=db)
        results.append(context_payload)

    # 2. Widget: opportunity_trigger_signals - a copy of the published news feed.
    #
    # The legacy paths regenerate News first and copy its result. Under the
    # engine News is its own producer that commits before this one runs, so the
    # committed feed is read instead - running it here would write another
    # producer's widgets.
    news_signals = []
    if "triggers" in parts:
        if run_context.current() is not None:
            feed = widget_store.get(account_id, "news_signals_feed", db=db) or {}
            if feed.get("status") == "available":
                news_signals = (feed.get("data") or {}).get("signals", [])
        else:
            news_res = extract_recent_news_signals(account_id)
            news_signals = news_res[0]["data"].get("signals", []) if (news_res and news_res[0]["status"] == "available") else []

    triggers_payload = _triggers_payload(account_id, news_signals, now)

    if "triggers" in parts:
        widget_store.put(account_id, "opportunity_trigger_signals", triggers_payload, db=db)
        results.append(triggers_payload)

    # 3. Widget: opportunity_narrative_plays
    # Cached inside the generator on a fingerprint of the evidence set, so this
    # costs no model call unless the uploaded data changed.
    if "core" in parts:
        results.append(generate_opportunity_map_plays_with_gpt4o(account_id))

    return results


def _triggers_payload(account_id: str, news_signals: list, now) -> dict:
    """The trigger-signals widget: the published news feed's signals, as is."""
    if news_signals:
        return {
            "account_id": account_id,
            "feature_key": "solution_narrative_opportunity_map",
            "widget_key": "opportunity_trigger_signals",
            "data_classification": "deterministic",
            "status": "available",
            "data": {
                "total_trigger_count": len(news_signals),
                "triggers": news_signals
            },
            "source_datasets": ["google_news", "news_events"],
            "extracted_at": now,
            "updated_at": now
        }
    return {
        "account_id": account_id,
        "feature_key": "solution_narrative_opportunity_map",
        "widget_key": "opportunity_trigger_signals",
        "data_classification": "deterministic",
        "status": "empty",
        "data": {},
        "source_datasets": ["google_news", "news_events"],
        "extracted_at": now,
        "updated_at": now
    }


@pipeline.feature("solution_narrative_opportunity_map")
def publish_trigger_signals(account_id: str) -> dict:
    """The regeneration engine's `opp_triggers` producer.

    Reads only the committed news feed - no dataset - so it can run the moment
    News commits, without regenerating the rest of the Opportunity Map.
    """
    feed = widget_store.get(account_id, "news_signals_feed") or {}
    signals = ((feed.get("data") or {}).get("signals", [])
               if feed.get("status") == "available" else [])
    payload = _triggers_payload(account_id, signals, datetime.now(UTC))
    widget_store.put(account_id, "opportunity_trigger_signals", payload)
    return payload
