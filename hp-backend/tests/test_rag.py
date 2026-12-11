"""The multi-account chat's pure parts: chunking, the keyword query, citation
handling, the portfolio summary and the answer checks. No cloud calls."""

import pytest

pytest.importorskip("google.genai")
pytest.importorskip("google.cloud.vectorsearch_v1beta")

from app.services.rag import answer, chunks, facts, store


def _w(key, data, name=None):
    return {"widget_key": key, "widget_name": name or key, "status": "available", "data": data}


def _account(name="ACME CORP - SG", aid="a1", score=70, publishable=True):
    urgency = {"score": score if publishable else None, "publishable": publishable,
               "available": publishable, "coverage_percent": 90 if publishable else 50,
               "coverage_minimum": 60, "max_score": 100,
               "formula": "Urgency = (HP Solution Intent x 25%)",
               "drivers": [{"label": "HP Solution Intent", "value": 40, "weight": 0.25,
                            "rationale_lines": ["Weight 25.0% of the total.", "Intent: 40"]}]}
    if not publishable:
        urgency |= {"withheld_score": 44, "exact_score": 44.0,
                    "weighted_contributions": {"HP Solution Intent": 10}}
    features = {
        "executive_dashboard": [
            _w("exec_urgency_score", urgency, "Urgency & Opportunity Score"),
            _w("exec_key_metrics", {"ceo": {"name": "Jane Roe", "title": "CEO"},
                                    "revenue": "1B-10B"}),
        ],
        "solution_narrative_opportunity_map": [_w("opportunity_narrative_plays", {
            "opportunity_plays": [
                {"title": "Print Modernisation", "priority": "Critical",
                 "hp_products": ["HP Enterprise Print / MPS"]},
                {"title": "Device as a Service", "priority": "High",
                 "hp_products": ["HP Anyware / DaaS"]},
            ]})],
        "stakeholder_map": [_w("stakeholder_contacts_grid", {"contacts": [
            {"id": "p1", "name": "Sam Lee", "title": "Chief Information Security Officer"},
            {"id": "p2", "name": "Kim Ng", "title": "Head of IT"},
            {"id": "p3", "name": "Lu Wei", "title": "Procurement Manager"},
        ]}, "Prospect Contacts")],
    }
    return {"id": aid, "name": name}, features


# --- chunks --------------------------------------------------------------------------------

def test_overview_chunk_first_with_fixed_id_and_dashboard_order():
    acc, feats = _account()
    out = chunks.account_chunks(acc, feats)
    first = out[0]
    assert first["widget_key"] == "account_overview"
    assert first["chunk_id"] == store.overview_id("a1")
    assert "urgency score: 70 / 100" in first["text"]
    assert first["text"].index("play #1: Print Modernisation") < first["text"].index(
        "play #2: Device as a Service")


def test_every_chunk_names_its_account_and_ids_are_unique_and_stable():
    acc, feats = _account()
    a, b = chunks.account_chunks(acc, feats), chunks.account_chunks(acc, feats)
    assert [c["chunk_id"] for c in a] == [c["chunk_id"] for c in b]
    assert len({c["chunk_id"] for c in a}) == len(a)
    assert all(c["text"].startswith("Account: ACME CORP - SG | Section:") for c in a)
    people = [c for c in a if "Sam Lee" in c["text"]]
    assert people and all("Chief Information Security Officer" in c["text"] for c in people)


def test_unpublished_urgency_score_never_reaches_a_chunk():
    acc, feats = _account(publishable=False)
    text = "\n".join(c["text"] for c in chunks.account_chunks(acc, feats))
    assert "44" not in text
    assert "withheld_score" not in text and "exact_score" not in text
    assert text.count(chunks.NOT_SCORED) >= 2   # the overview and the widget chunk
    # no formula or weights left to rebuild the score from
    assert "Urgency = " not in text and "weight: 0.25" not in text and "Weight 25.0%" not in text
    assert "Intent: 40" in text


# --- keyword query -------------------------------------------------------------------------

def test_keyword_query_joins_terms_with_or_and_drops_noise():
    q = answer.keyword_query("Does Contoso Freight use Fabrikam StoreBlock?",
                             ["Fabrikam StoreBlock", "Contoso Freight"], ["CONTOSO FREIGHT - AU"])
    assert q.split(" OR ")[0] == '"Fabrikam StoreBlock"'
    terms = q.split(" OR ")
    for word in ("Fabrikam", "StoreBlock"):
        assert word in terms
    for noise in ("Does", "use", "Contoso", "Freight", '"Contoso Freight"'):
        assert noise not in terms


def test_keyword_query_drops_country_words_and_dedupes():
    q = answer.keyword_query("Who handles security at the Japanese accounts?",
                             ["security", "Security", "CISO"], ["ACME KK - JP"])
    assert q == "security OR CISO"


# --- citations -----------------------------------------------------------------------------

def test_split_and_cap_citations():
    assert answer.split_citations("a [E3, E5] b [E4; 6]") == "a [E3][E5] b [E4][E6]"
    capped = answer.cap_citations("A [E1][E2][E3][E4][E5]. B [E1][E1][E2]")
    assert capped == "A [E1][E2][E3]. B [E1][E2]"


def test_sources_renumbered_in_order_of_first_use():
    ev = [{"account_name": f"ACC{i}", "section": "S", "item": f"I{i}", "feature_key": "f"}
          for i in range(1, 4)]
    shown, sources = answer.with_sources("x [E3]. y [E1][E3].", ev)
    assert shown.startswith("x [1]. y [2][1].")
    assert [s["item"] for s in sources] == ["I3", "I1"]
    assert "Sources\n1. ACC3 > S > I3\n2. ACC1 > S > I1" in shown


# --- portfolio and checks ------------------------------------------------------------------

def _overview(name, aid, score=None, play="Print"):
    acc, feats = _account(name, aid, score or 0, publishable=score is not None)
    feats["solution_narrative_opportunity_map"][0]["data"]["opportunity_plays"][0]["title"] = play
    return chunks.digest_chunk(acc, feats) | {"account_id": aid}


def _facts(name, aid, score=None, play="Print", intent=None):
    _acc, feats = _account(name, aid, score or 0, publishable=score is not None)
    feats["solution_narrative_opportunity_map"][0]["data"]["opportunity_plays"][0]["title"] = play
    f = facts.from_features(name, feats)
    f["intent"] = intent or {}
    return f


def test_portfolio_ranks_scored_accounts_and_lists_unscored_apart():
    p = answer.portfolio([_facts("LOW - SG", "1", 56), _facts("NONE - JP", "2"),
                          _facts("HIGH - AU", "3", 69, play="PCs")])
    text = p["text"]
    assert text.index("1. HIGH - AU: 69 / 100") < text.index("2. LOW - SG: 56 / 100")
    assert "Not scored - score UNKNOWN, not low" in text and "NONE - JP" in text
    assert "NONE - JP: 0" not in text
    assert "HIGH - AU: PCs (priority Critical" in text
    assert answer.portfolio([_facts("ONE - SG", "1", 50)]) is None


def test_check_flags_wrong_account_figures_and_priorities():
    ev = [_overview("ACME CORP - SG", "1", 70), _overview("BETA LTD - AU", "2", 60)]
    problems = answer.check(
        "Acme Corp has an urgency score of 70 [E1].\n"
        "Beta has an urgency score of 60 today [E1].\n"
        "Acme Corp has an urgency score of 75 [E1].\n"
        "Device as a Service is a Critical priority for Acme Corp [E1].", ev)["problems"]
    kinds = [p[0] for p in problems]
    assert "account mismatch" in kinds                              # Beta's fact cites Acme
    assert "figure not in cited evidence: 75" in kinds
    assert any(k.startswith("priority mismatch: device as a service") for k in kinds)
    assert not any("70" in k for k in kinds)


def test_check_skips_structure_and_accepts_the_portfolio_for_any_account():
    ev = [_overview("ACME CORP - SG", "1", 70), _overview("BETA LTD - AU", "2", 60)]
    ev.insert(0, answer.portfolio([_facts("ACME CORP - SG", "1", 70),
                                   _facts("BETA LTD - AU", "2", 60)]))
    problems = answer.check("### ACME CORP\n**Why:**\nBeta Ltd ranks second at 60 [E1].",
                            ev)["problems"]
    assert problems == []


def test_priority_check_ignores_ordinary_words_and_two_play_sentences():
    ev = [_overview("ACME CORP - SG", "1", 70)]
    ok = ("Print Modernisation has high intent and fits.\n"
          "Print Modernisation (Critical) pairs with Device as a Service.")
    assert answer.check_priorities(ok, ev) == []


def test_portfolio_counts_number_one_plays_by_hp_products():
    text = answer.portfolio([_facts("A - SG", "1", 60, play="P1"),
                             _facts("B - AU", "2", 50, play="P2"),
                             _facts("C - JP", "3")])["text"]
    assert "#1 plays counted by HP products (of 3 accounts):" in text
    assert "HP Enterprise Print / MPS: 3 of 3 (100%)" in text


def test_canned_replies_cover_off_topic_and_unclear():
    for cat, reply in (("off_topic", answer.OFF_TOPIC_REPLY), ("unclear", answer.UNCLEAR_REPLY)):
        assert cat in answer.CANNED
        out = answer._canned("x", {"category": cat}, 0.0, 0)
        assert out["answer"] == reply and out["evidence"] == []


def test_tidy_tables_removes_alignment_padding():
    text = "| A      | B |\n|:-------------|------:|\n| x    | y |\nnot  a  table"
    assert answer.tidy_tables(text) == "| A | B |\n|---|---|\n| x | y |\nnot  a  table"


def test_interleave_takes_one_from_each_list_in_turn():
    assert answer._interleave([[1, 2, 3], [4], [5, 6]]) == [1, 4, 5, 2, 6, 3]


def test_portfolio_ranks_category_intent():
    a = _facts("A - SG", "1", 60, intent={"3D": 40})
    b = _facts("B - AU", "2", 50, intent={"3D": 43})
    assert "HP category intent, 3D (highest first): B - AU 43/100; A - SG 40/100" in \
        answer.portfolio([a, b])["text"]


def test_competitor_note_names_competing_accounts_only():
    note = answer.competitor_note(["SEIKO EPSON CORPORATION - JP", "ACME HOLDINGS LIMITED - NZ"])
    assert "SEIKO EPSON CORPORATION - JP competes with HP in: Print" in note["text"]
    assert "ACME" not in note["text"]
    assert answer.competitor_note(["ACME HOLDINGS LIMITED - NZ"]) is None


def test_portfolio_gives_the_average_of_scored_accounts():
    text = answer.portfolio([_facts("A - SG", "1", 60), _facts("B - AU", "2", 55),
                             _facts("C - JP", "3")])["text"]
    assert "Average urgency score of the 2 scored accounts: 57.5 / 100" in text


def test_guess_at_an_unscored_score_is_replaced():
    name = "ACME HOLDINGS LIMITED - NZ"
    guessed = "ACME's urgency score would be 47.5 if it were scored [1]."
    assert answer.guard_unscored(guessed, [name]).startswith(f"{name} is not scored")
    fine = "ACME is not scored; its Workplace driver is 95 [1]."
    assert answer.guard_unscored(fine, [name]) == fine


def test_guard_keeps_the_rest_and_catches_plain_figures():
    name = "ACME HOLDINGS LIMITED - NZ"
    ranking = ("1. Contoso: 69 / 100 [1].\nAcme is not scored: its coverage is about 45% [1].\n"
               "Urgency scores range from 56 to 69; Acme is not scored [1].")
    assert answer.guard_unscored(ranking, [name]) == ranking          # nothing to remove
    plain = "Contoso leads [1]. Acme urgency score is 47 [2]."
    out = answer.guard_unscored(plain, [name])
    assert "47" not in out and out.startswith("Contoso leads [1].")
    assert out.endswith("I won't estimate one.")
    # generic first words ("the", "pt") are not used to find the account
    other = "The top account scored around 80, with an urgency score of 80 [1]."
    assert answer.guard_unscored(other, ["THE ABC GROUP - AU", "PT BANK RAKYAT - ID"]) == other


def test_competitors_match_whole_company_names():
    assert answer.competitor_note(["SAMSUNG LIFE INSURANCE - KR", "APPLE LEISURE - AU"]) is None
    assert "Print" in answer.competitor_note(["KONICA MINOLTA, INC. - JP"])["text"]


def test_ask_and_search_refuse_an_empty_account_list():
    with pytest.raises(ValueError):
        answer.ask("Which account is most urgent?", [])
    with pytest.raises(ValueError):
        store.search("anything", [])
    with pytest.raises(ValueError):
        store.sync([])


def test_rewrite_survives_an_unexpected_reply(monkeypatch):
    for reply in (["not", "a", "dict"], "text", {"accounts": "ACME", "keywords": "x",
                                                 "category": "weird", "question": 5}):
        monkeypatch.setattr(answer, "generate", lambda *_a, r=reply, **_k: (r, None, ""))
        rw = answer.rewrite("Is ACME urgent?", [], {"a1": "ACME CORP - SG"})
        assert rw == {"category": "question", "question": "Is ACME urgent?",
                      "account_ids": [], "keywords": []}


def test_guard_ignores_citation_numbers():
    text = "ACME has no urgency score [1]. Its urgency score is Not scored [E2]."
    assert answer.guard_unscored(text, ["ACME HOLDINGS LIMITED - NZ"]) == text


# --- facts, the evidence check and the repair loop ------------------------------------------

def test_facts_read_the_widgets_and_never_a_withheld_score():
    _acc, feats = _account("ACME CORP - SG", "a1", 70)
    f = facts.from_features("ACME CORP - SG", feats)
    assert f["score"] == 70 and f["play1"] == "Print Modernisation"
    assert f["play1_products"] == "HP Enterprise Print / MPS"
    _acc, feats = _account("NONE - JP", "a2", publishable=False)
    assert facts.from_features("NONE - JP", feats)["score"] is None     # withheld 44 not read


def test_an_uncited_conclusion_passes_only_when_its_names_and_figures_are_in_the_evidence():
    ev = [_overview("ACME CORP - SG", "1", 70, play="Print Modernisation")]
    grounded = "So Print Modernisation is the play to lead with at Acme Corp, scoring 70."
    invented = "So lead with Fabrikam StoreBlock, which would save them 35 percent."
    cited = "Acme Corp has an urgency score of 70 [E1]."
    problems = answer.check(f"{cited}\n{grounded}\n{invented}", ev)["problems"]
    assert problems == [("uncited, not in the evidence: Fabrikam, StoreBlock, 35", invented)]


def test_drop_sentences_removes_empty_bullets_and_headings():
    text = ("**Why Acme:**\n* Acme grew 70 percent [E1].\n\n**Risks:**\n* Bad one.\n"
            "**Next:**\n* Closing line stays [E1].")
    out = answer.drop_sentences(text, ["Bad one."])
    assert out == ("**Why Acme:**\n* Acme grew 70 percent [E1].\n\n"
                   "**Next:**\n* Closing line stays [E1].")


def test_blocking_ignores_only_the_citation_count():
    result = {"problems": [("more than 3 citations", "a"), ("account mismatch", "b")]}
    assert answer.blocking(result) == [("account mismatch", "b")]
    note = answer.correction("old answer", [("account mismatch", "b")])
    assert "old answer" in note and "- account mismatch: b" in note


def _ask_with(monkeypatch, replies):
    """ask() with the cloud calls stubbed: one account, fixed evidence, and
    Gemini answering from `replies` in turn."""
    ev = [_overview("ACME CORP - SG", "1", 70)]
    monkeypatch.setattr(answer, "account_names", lambda _ids: {"1": "ACME CORP - SG"})
    monkeypatch.setattr(answer, "rewrite", lambda *_a, **_k: {
        "category": "question", "question": "q?", "account_ids": [], "keywords": []})
    monkeypatch.setattr(answer.store, "search", lambda *_a, **_k: ([], 5))
    monkeypatch.setattr(answer.store, "overviews", lambda _ids: ev)
    calls = []

    def fake_generate(system, contents, **k):
        calls.append(contents)
        return replies[len(calls) - 1], None, "STOP"
    monkeypatch.setattr(answer, "generate", fake_generate)
    out = answer.ask("q?", ["1"], facts_for=lambda _ids: {"1": _facts("ACME CORP - SG", "1", 70)})
    return out, calls


def test_a_failed_check_is_retried_with_the_problems_named(monkeypatch):
    bad = "Acme Corp has an urgency score of 75 [E1]."
    good = "Acme Corp has an urgency score of 70 [E1]."
    out, calls = _ask_with(monkeypatch, [bad, good])
    assert len(calls) == 2 and "figure not in cited evidence: 75" in calls[1]
    assert out["raw_answer"] == good and out["repair"]["retried"]
    assert out["repair"]["dropped"] == []


def test_sentences_still_failing_after_the_retry_are_dropped_or_the_answer_refused(monkeypatch):
    mixed = "Acme Corp has an urgency score of 70 [E1].\nAcme Corp grew 75 percent [E1]."
    out, _ = _ask_with(monkeypatch, [mixed, mixed])
    assert out["raw_answer"] == "Acme Corp has an urgency score of 70 [E1]."
    out, _ = _ask_with(monkeypatch, ["Acme Corp grew 75 percent [E1]."] * 2)
    assert out["raw_answer"] == answer.UNSUPPORTED_REPLY and out["repair"]["refused"]


def test_check_does_not_flag_dates_possessives_or_the_sellers_own_words():
    ev = [_overview("ACME CORP - SG", "1", 70), _overview("BETA LTD - AU", "2", 60)]
    text = ("A signal from 2026-06-26 says Acme opened a hub, announced on June 26th, 2026 [E1].\n"
            "Acme Corp scores 70.0 against BETA LTD - AU's 60 [E1][E2].\n"
            "If they move to Lenovo, lead with the 70 score at Acme Corp.")
    assert answer.check(text, ev, "They say they're moving laptops to Lenovo")["problems"] == []


def test_priority_check_uses_the_named_accounts_play_when_two_share_a_title():
    a = _overview("ACME CORP - SG", "1", 70, play="Print Modernisation")
    b = _overview("BETA LTD - AU", "2", 60, play="Print Modernisation")
    b["text"] = b["text"].replace("(priority Critical", "(priority High")
    ok = "Print Modernisation is a High priority for Beta Ltd [E2]."
    wrong = "Print Modernisation is a Low priority for Beta Ltd [E2]."
    assert answer.check_priorities(ok, [a, b]) == []
    assert answer.check_priorities(wrong, [a, b])[0][0] == "priority mismatch: print modernisation is high"


def test_check_skips_table_headers_labelled_verbs_and_thai_years():
    ev = [_overview("ACME CORP - SG", "1", 70)]
    text = ("| Rank | Account | #1 Play (Workstation-related) | Logic |\n|---|---|---|---|\n"
            "| 1 | Acme Corp | Print [E1] | 70 [E1] |\n"
            "*   **Action:** Initiate discussions with Acme Corp about print.\n"
            "Acme Corp launched it on 17 September 2566 [E1].")
    assert answer.check(text, ev)["problems"] == []


def test_an_answer_still_uncited_after_the_retry_is_refused(monkeypatch):
    bare = ("| Account | Score |\n|---|---|\n| Acme Corp | 70 out of 100 |\n"
            "Acme Corp has an urgency score of 70 today.")
    assert (answer.NO_CITATIONS, "") in answer.check(bare, [_overview("ACME CORP - SG", "1", 70)])["problems"]
    out, calls = _ask_with(monkeypatch, [bare, bare])
    assert len(calls) == 2 and answer.NO_CITATIONS in calls[1]
    assert out["raw_answer"] == answer.UNSUPPORTED_REPLY and out["repair"]["refused"]
    cited = "Acme Corp has an urgency score of 70 [E1].\nAcme Corp leads with print [E1]."
    out, _ = _ask_with(monkeypatch, [bare, cited])
    assert out["raw_answer"] == cited and not out["repair"]["refused"]


def test_contact_scores_influence_and_priority_never_reach_a_chunk():
    """Agreed with the client (27 Sep, 6 Oct): no influence, priority, HP
    relevance or composite score, no priority flag, not the source tool."""
    acc, feats = _account()
    feats["stakeholder_map"] = [
        _w("stakeholder_contacts_grid", {
            "total_contacts_count": 2, "priority_contacts_count": 1, "priority_threshold": 61.5,
            "score_weights": {"influence": 0.4}, "relevance_breakdown": {"High": 1},
            "contacts": [{"contact_id": "c1", "full_name": "Sam Lee", "title": "CIO",
                          "seniority_band": "C-Suite", "email": "sam@acme.test",
                          "influence_type": "Decision Maker", "influence_source": "zoominfo-x",
                          "hp_relevance_score": 87, "hp_relevance_band": "Very High",
                          "stakeholder_score": 77.7, "is_priority_contact": True,
                          "priority": "P1", "score_components": {"influence": 90},
                          "score_weights": {"influence": 0.4},
                          "buying_committee_persona": "Economic Buyer",
                          "buying_committee_persona_source": "apollo-y"}]}, "Contacts"),
        _w("stakeholder_influence_map", {
            "influence_breakdown": {"Decision Maker": 1}, "buying_group_coverage": {"Influencer": 0},
            "client_buying_committee": {"filled": [{"buying_committee_angle": "x"}]},
            "department_groups": [{"department": "IT", "total_count": 2,
                                   "lower_relevance_count": 1}],
            "score_weights": {"influence": 0.4}}, "Departments"),
        _w("stakeholder_talking_points", {"talking_points": {"c1": {
            "full_name": "Sam Lee", "how_to_open": "Open on the print refresh",
            "decision_power": "Signs off IT spend", "influence_type": "Decision Maker"}}},
           "Opening Angles"),
    ]
    feats["solution_narrative_opportunity_map"][0]["data"]["opportunity_plays"][0]["entry_path"] = {
        "target_contacts": [{"name": "Sam Lee", "influence_type": "Decision Maker",
                             "why": "Decision Maker"}]}
    text = "\n".join(c["text"] for c in chunks.account_chunks(acc, feats))
    for banned in ("Decision Maker", "influence_type", "influence_source", "zoominfo-x",
                   "hp_relevance", "Very High", "87", "stakeholder_score", "77.7",
                   "is_priority", "priority_contacts_count", "priority_threshold", "61.5",
                   "score_components", "score_weights", "P1", "Economic Buyer", "apollo-y",
                   "buying_committee", "buying_group", "lower_relevance", "entry_path"):
        assert banned not in text, banned
    for kept in ("Sam Lee", "CIO", "sam@acme.test", "Open on the print refresh",
                 "Signs off IT spend", "senior contact: Sam Lee, CIO"):
        assert kept in text, kept
