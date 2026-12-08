"""The prospecting delivery projection must never mislabel what a slot did.

A sealed ``held_incomplete`` slot can still have completed a buyer: the run
records them in ``completed_contact_ids`` alongside the hold. The projection
used to require zero completions for that branch, so such a slot fell through
to the ``result not verified`` text and its real HubSpot work vanished from the
delivery. These tests pin the branch table and the refusal path.
"""
import json

import pytest

from cron import private_prospecting_summary as pps

RUN_ID = "20261203T070017Z-08"
SCHEDULED = "2026-12-03T07:00:17.188211+00:00"
FINALIZED = "2026-12-03T07:19:30.165223+00:00"
HOLD = {"account": "Example", "account_domain": "example.test", "group_id": "example.test",
        "contact_id": None, "stage": "enrichment", "hold_code": "ENRICHMENT_GATED",
        "evidence_path": "/dev/null", "evidence_sha256": "0" * 64, "owner": "Hermione",
        "next_action": "Review the preserved native evidence.", "resumable": False}


def _manifest(**over):
    counters = {"queries_served": 15, "queries_expected": 15, "contacts_created": 0,
                "contacts_updated": 0, "companies_created": 0, "notes_created": 0}
    counters.update(over.pop("counters", {}))
    status = over.pop("status", "held_incomplete")
    m = {
        "run_id": RUN_ID,
        "scheduled_at": SCHEDULED,
        "finalized_at": FINALIZED,
        "status": status,
        "selected_lane": {"hour": 8},
        "counters": counters,
        "holds": [dict(HOLD)],
        "completed_contact_ids": None,
        "mutation_accounting": {
            "run_id": RUN_ID,
            "sealed": True,
            "pending": 0,
            "seal": {"status": status},
            "final_readback": {"state": "verified"},
        },
    }
    m.update(over)
    return m


def _project(tmp_path, manifest):
    root = tmp_path / "data" / "prospecting_slot_runs"
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{RUN_ID}.json").write_text(json.dumps(manifest))
    return pps.project(tmp_path, (RUN_ID, SCHEDULED, 8, None))


@pytest.mark.parametrize("ids,completion", [([], "0"), (None, "0")])
def test_held_without_completions_is_plain_held(tmp_path, ids, completion):
    out = _project(tmp_path, _manifest(completed_contact_ids=ids))
    assert out.splitlines()[0] == "**Prospecting 08:00 | Held**"
    assert f"Completed leads: {completion}." in out


def test_held_with_completions_reports_partial_work_not_unverified(tmp_path):
    out = _project(tmp_path, _manifest(
        completed_contact_ids=["944654896339"],
        counters={"contacts_created": 1, "contacts_updated": 1,
                  "companies_created": 1, "notes_created": 1}))
    assert out.splitlines()[0] == "**Prospecting 08:00 | Held, partial work recorded**"
    assert "Completed leads: 1." in out
    assert "HubSpot: 1 added, 1 updated, 1 companies and 1 research notes created." in out
    assert pps.UNVERIFIED not in out


def test_executed_with_completions_is_complete(tmp_path):
    out = _project(tmp_path, _manifest(status="executed", completed_contact_ids=["1"]))
    assert out.splitlines()[0] == "**Prospecting 08:00 | Complete**"


def test_held_requires_a_real_hold_record(tmp_path):
    assert _project(tmp_path, _manifest(holds=[])) == pps.UNVERIFIED
    assert _project(tmp_path, _manifest(holds={"not": "a list"})) == pps.UNVERIFIED


@pytest.mark.parametrize("hold_code,expected", [
    ("ENRICHMENT_GATED", "Enrichment did not clear its verification gate."),
    ("RESEARCH_REQUIRED", "Source evidence for the case is incomplete."),
    ("RESEARCH_NOT_READY", "Person research is not ready."),
    ("SOURCE_DATE_MISSING", "The source has no verified date."),
    ("NATIVE_WRITER_DRAFT_INVALID", "The native writer rejected the draft bundle."),
    ("NATIVE_RECEIPT_RECONCILIATION_REQUIRED", "Native receipts need reconciliation."),
    ("WRITER_APPLY_NOT_VERIFIED", "The native writer could not verify its own readback"),
    ("PARENT_COMMERCIAL_REVIEW", "Commercial review rejected the proposed bundle."),
    ("UNRESOLVED_EXTERNAL_INTENT", "its external intent is unresolved"),
    ("wall.challenge", "The source blocked automated retrieval."),
    ("COORDINATOR_FAILURE", "The native coordinator failed"),
])
def test_known_hold_codes_project_a_specific_next_step(tmp_path, hold_code, expected):
    hold = dict(HOLD, hold_code=hold_code)
    out = _project(tmp_path, _manifest(holds=[hold]))
    assert expected in out


def test_unknown_hold_code_falls_back_generically(tmp_path):
    out = _project(tmp_path, _manifest(holds=[dict(HOLD, hold_code="BRAND_NEW_CODE")]))
    assert "Next: Review the saved hold before resuming this slot." in out


def test_multiple_holds_note_the_count(tmp_path):
    holds = [HOLD, dict(HOLD, hold_code="RESEARCH_REQUIRED")]
    assert "2 holds were recorded." in _project(tmp_path, _manifest(holds=holds))


@pytest.mark.parametrize("over", [
    {"completed_contact_ids": ["12ab"]},
    {"completed_contact_ids": "944654896339"},
    {"counters": {"queries_served": 16}},
    {"status": "contract_violation"},
])
def test_untrustworthy_manifests_refuse(tmp_path, over):
    assert _project(tmp_path, _manifest(**over)) == pps.UNVERIFIED


@pytest.mark.parametrize("over", [
    {"sealed": False},
    {"pending": 1},
    {"final_readback": {"state": "failed"}},
    {"seal": {"status": "executed"}},
])
def test_unsealed_accounting_refuses(tmp_path, over):
    m = _manifest(completed_contact_ids=["944654896339"])
    m["mutation_accounting"].update(over)
    assert _project(tmp_path, m) == pps.UNVERIFIED


def test_valid_zero_rejects_any_crm_effect(tmp_path):
    clean = _manifest(status="valid_zero", holds=[], completed_contact_ids=[])
    assert _project(tmp_path, clean).splitlines()[0] == "**Prospecting 08:00 | No new work completed**"
    dirty = _manifest(status="valid_zero", holds=[], completed_contact_ids=[],
                      counters={"contacts_created": 1})
    assert _project(tmp_path, dirty) == pps.UNVERIFIED


def test_missing_manifest_refuses(tmp_path):
    assert pps.project(tmp_path, (RUN_ID, SCHEDULED, 8, None)) == pps.UNVERIFIED


def test_recovery_counts_are_rendered_when_bound(tmp_path):
    root = tmp_path / "data" / "prospecting_slot_runs"
    root.mkdir(parents=True)
    (root / f"{RUN_ID}.json").write_text(json.dumps(_manifest()))
    out = pps.project(tmp_path, (RUN_ID, SCHEDULED, 8, (297, 37, 216, 44, 3, 3)))
    assert out.splitlines()[-1] == ("Historical backlog: 44 pending, 37 recovered, 216 excluded. "
                                    "Separate evidence counts: 3 unclassified artifacts, 3 QA pending.")


def test_applies_only_to_the_prospecting_job():
    job = {"id": pps.JOB_ID, "script": pps.SCRIPT, "deliver": "discord:123"}
    assert pps.applies(job)
    assert not pps.applies({**job, "id": "other"})
    assert not pps.applies({**job, "no_agent": True})
    assert not pps.applies({**job, "deliver": "slack:123"})
