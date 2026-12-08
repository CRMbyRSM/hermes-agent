"""Local RSM cron delivery projection. Native manifests and private reports are untouched."""

import json
import re
from datetime import datetime
from pathlib import Path

UNVERIFIED = ('**Prospecting: result not verified**\n'
              'The run did not produce a verifiable final summary. Review its private run record before retrying.')
JOB_ID = '2eef9c10408e'
SCRIPT = 'system-python-prospecting-context.sh'
RUN_ID = re.compile(r'[0-9]{8}T[0-9]{6}Z-[0-9]{2}(?:-r[0-9]+)?')
COUNTS = ('baseline', 'recovered', 'excluded', 'pending', 'unknown_artifacts', 'qa_backfill_pending')
HOLDS = {
    'ENRICHMENT_GATED': 'Enrichment did not clear its verification gate. Reconcile the saved evidence before retrying.',
    'OPERATOR_REVIEW_REQUIRED': 'An operator must review the saved checkpoint before resuming.',
    'WAIT_FOR_PARENT_COMMERCIAL_REVIEW': 'Drafts are awaiting commercial review; do not write them back yet.',
    'RESEARCH_REQUIRED': 'Source evidence for the case is incomplete. Review the saved research before resuming this slot.',
    'RESEARCH_NOT_READY': 'Person research is not ready. Review the saved no-findings packet before retrying.',
    'SOURCE_DATE_MISSING': 'The source has no verified date. Confirm the source date before resuming this slot.',
    'NATIVE_WRITER_DRAFT_INVALID': 'The native writer rejected the draft bundle. Review the recorded draft errors.',
    'NATIVE_RECEIPT_RECONCILIATION_REQUIRED': 'Native receipts need reconciliation. Review the preserved coordinator refusal.',
    'ARTIFACT_PERMISSIONS': 'A recorded artifact could not be read with the run permissions. Repair access before resuming.',
    'STAGE_IDENTITY_MISMATCH': 'The recorded stage does not match the run manifest identity. Reconcile the checkpoint before resuming.',
    'SOURCE_HOST_UNSUPPORTED': 'The source host is not supported by the capture path. Use a supported first-party source before resuming.',
    'WRITER_APPLY_NOT_VERIFIED': 'The native writer could not verify its own readback after apply. Review the preserved readback evidence before any repeat write.',
    'PARENT_COMMERCIAL_REVIEW': 'Commercial review rejected the proposed bundle. Review the preserved source evidence before any copy approval or metadata correction.',
    'UNRESOLVED_EXTERNAL_INTENT': 'A draft-stage write was interrupted and its external intent is unresolved. Review the preserved checkpoint before any repeat write.',
    'wall.challenge': 'The source blocked automated retrieval. Resolve a usable first-party source before resuming this slot.',
    'COORDINATOR_FAILURE': 'The native coordinator failed before it could settle a stage. Review the preserved coordinator evidence before retrying.',
}


def applies(job):
    return bool(job.get('id') == JOB_ID and job.get('script') == SCRIPT and not job.get('no_agent')
                and re.fullmatch(r'discord:[0-9]+', str(job.get('deliver') or '')))


def natural(value):
    if type(value) is not int or not 0 <= value <= 9999999:
        raise ValueError('invalid count')
    return value


def timestamp(value):
    return datetime.fromisoformat(value)


def capture(prerun):
    """Bind to the actual pre-run script, never a run ID from model prose."""
    try:
        ok, raw = prerun
        if not ok:
            return None
        raw = raw.lstrip()
        ctx, end = json.JSONDecoder().raw_decode(raw)
        if ctx['ok'] is not True or ctx['wakeAgent'] is not True:
            return None
        if raw[end:].strip() and json.loads(raw[end:])['wakeAgent'] is not True:
            return None
        slot = ctx['slot_contract']
        m = slot['manifest']
        run_id = slot['run_id']
        hour = natural(m['selected_lane']['hour'])
        if not RUN_ID.fullmatch(run_id) or run_id != m['run_id'] or hour > 23:
            return None
        scheduled = m['scheduled_at']
        if timestamp(scheduled).utcoffset() is None:
            return None
        bag = ctx.get('candidate_recovery_worklist') or {}
        counts = None
        if all(k in bag for k in COUNTS):
            counts = tuple(natural(bag[k]) for k in COUNTS)
            if counts[0] != sum(counts[1:4]):
                counts = None
        return (run_id, scheduled, hour, counts)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def project(home: Path, binding):
    """Never interpolate model text, artifact paths, contact IDs, or free text."""
    try:
        run_id, started, hour, recovery = binding
        if not RUN_ID.fullmatch(run_id):
            return UNVERIFIED
        root = (home / 'data' / 'prospecting_slot_runs').resolve()
        p = (root / (run_id + '.json')).resolve(strict=True)
        if p.parent != root or p.stat().st_size > 32 * 1024 * 1024:
            return UNVERIFIED
        m = json.loads(p.read_bytes())
        if (m['run_id'] != run_id or m['scheduled_at'] != started or
                m['selected_lane']['hour'] != hour or timestamp(m['finalized_at']) <= timestamp(started)):
            return UNVERIFIED
        status = m['status']
        a = m['mutation_accounting']
        if (a['run_id'] != run_id or a['sealed'] is not True or natural(a['pending']) != 0 or
                a['seal']['status'] != status or a['final_readback']['state'] not in ('verified', 'verified_empty')):
            return UNVERIFIED
        ids = m.get('completed_contact_ids')
        if ids is not None and (not isinstance(ids, list) or
                any(not isinstance(x, str) or not re.fullmatch(r'[0-9]+', x) for x in ids)):
            return UNVERIFIED
        n = len(set(ids or []))
        if status == 'executed' and n:
            label, next_step = 'Complete', 'Review the verified drafts in HubSpot.'
        elif status == 'executed' and ids is None:
            label, next_step = 'Executed', 'Review the recorded HubSpot changes; this manifest does not count completed leads.'
        elif status == 'valid_zero' and not n:
            label, next_step = 'No new work completed', 'The native run accepted a zero outcome.'
        elif status == 'held_incomplete':
            holds = m['holds']
            if not isinstance(holds, list) or not holds:
                return UNVERIFIED
            label = 'Held, partial work recorded' if n else 'Held'
            next_step = HOLDS.get(holds[0].get('hold_code'), 'Review the saved hold before resuming this slot.')
            if len(holds) > 1:
                next_step += f' {len(holds)} holds were recorded.'
        else:
            return UNVERIFIED
        c = m['counters']
        served, expected, created, updated, companies, notes = (natural(c[k]) for k in (
            'queries_served', 'queries_expected', 'contacts_created', 'contacts_updated', 'companies_created', 'notes_created'))
        if served > expected or (status == 'valid_zero' and any((created, updated, companies, notes))):
            return UNVERIFIED
        completion = 'Not recorded' if status == 'executed' and ids is None else str(n)
        lines = [f'**Prospecting {hour:02d}:00 | {label}**',
                 f'Search: {served}/{expected} queries served. Completed leads: {completion}.',
                 f'HubSpot: {created} added, {updated} updated, {companies} companies and {notes} research notes created.',
                 f'Next: {next_step}']
        if recovery is not None:
            _, recovered, excluded, pending, unknown, qa = recovery
            lines.append(f'Historical backlog: {pending} pending, {recovered} recovered, {excluded} excluded. '
                         f'Separate evidence counts: {unknown} unclassified artifacts, {qa} QA pending.')
        else:
            lines.append('Historical backlog: counts unavailable for this run.')
        msg = '\n'.join(lines)
        return msg if len(msg.encode('utf-8')) <= 1000 else UNVERIFIED
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return UNVERIFIED
