"""Ops boundary for KATMA state; product processing stays in the KATMA repository."""
import json
from datetime import datetime, timezone
from operations import card
from pathlib import Path
import subprocess

TARGET = 'KATMA market data'


def configuration(home):
    path = Path(home) / 'katma.json'
    return json.loads(path.read_text()) if path.exists() else None


def snapshot(home):
    config = configuration(home)
    if not config:
        return {}
    path = Path(config['state'])
    data = json.loads(path.read_text()) if path.exists() else {}
    if data.get('run_active') and data.get('started_at'):
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(data['started_at'])).total_seconds()
        if elapsed > 6000:
            data.update(status='failure', failure_kind='unexpected', run_active=False,
                        error='KATMA processing stopped before reporting a result.', stale_run=True)
    return data


def status(home):
    if not configuration(home):
        return 'KATMA daily integration is not configured.'
    data = snapshot(home)
    if not data:
        return 'KATMA updates are paused pending production verification.' if configuration(home).get('enabled') is False else 'KATMA has not completed its first daily update yet.'
    pending = ', '.join(data.get('pending_days', [])) or 'None'
    label = {'success': 'Updated', 'partial': 'Partially updated', 'pending': 'Waiting for source data', 'failure': 'Update failed', 'closed': 'Market closed'}.get(data.get('status'), 'Not yet known')
    return ('KATMA market data\n'
            f"• Latest result: {label}.\n"
            f"• Last confirmed production release: {data.get('production_version', 'None recorded')}.\n"
            f"• Data available through: {data.get('production_data_through', 'Not yet confirmed')}.\n"
            f"• IDX stock data verified through: {data.get('equity_verified_through') or 'None recorded'}.\n"
            f"• Stockbit backup prices available through: {data.get('stockbit_data_through') or 'None recorded'}.\n"
            f"• Bond data verified through: {data.get('bond_verified_through') or 'None recorded'}.\n"
            f"• Waiting for IDX records: {pending}.\n"
            f"• Last attempt: {data.get('attempted_at', 'Not yet recorded')}.\n"
            'Ask Ops to retry the update if needed.')


def retry(home):
    config = configuration(home)
    if config and config.get('enabled') is False:
        return 'KATMA updates are paused pending production verification. Status remains available.'
    if not config or not config.get('retry_script'):
        return 'KATMA retry is not configured yet.'
    # One shared transient unit prevents overlapping manual and scheduled launches.
    result = subprocess.run(['systemd-run', '--user', '--quiet', '--collect',
        '--unit=katma-market', '--property=RuntimeMaxSec=5400',
        '/bin/bash', config['retry_script']], capture_output=True, timeout=20)
    if result.returncode:
        return 'KATMA retry could not start; an update may be already running. Ask Ops for status.'
    return 'KATMA retry started. Publication still requires the configured data checks. Ops will send the result.'


def observe(store, home):
    try:
        data = snapshot(home)
    except (OSError, ValueError, KeyError):
        store.enqueue('katma:configuration-error', card('🔴 Ops — KATMA configuration failed', 'Ops could not read KATMA job settings or status. Ask Ops to inspect the configuration.'))
        return
    if not data:
        return
    if data.get('stale_run'):
        store.enqueue('katma:stopped:' + data['started_at'], card('🔴 Ops — KATMA processing stopped', 'The update did not finish before its time limit. Ops is investigating; the last confirmed data remains available.'))
    for event in data.get('notifications', []):
        store.enqueue('katma:' + event['key'], event['body'])
    failed = not data.get('run_active') and data.get('status') == 'failure' and data.get('failure_kind') in ('verification', 'unexpected')
    complete = data.get('status') in ('success', 'partial') and data.get('production_sha256')
    if failed:
        store.observe(TARGET, False, data.get('error', 'KATMA processing stopped.'), notify=False)
        # A source-data conclusion stays blocked until the raw evidence changes.
        rows = [row for row in store.status() if row['target'] == TARGET]
        if rows and rows[0]['blocked']:
            evidence = json.loads(rows[0]['evidence'] or '{}')
            if evidence.get('status') == 'source_data' and evidence.get('raw_digest') != data.get('raw_digest'):
                evidence['status'] = 'unresolved'
                store.outcome(TARGET, evidence)
    elif complete and not data.get('run_active'):
        try:
            with store.exclusive('repair', blocking=False):
                store.observe(TARGET, True, '', notify=False)
                store.confirm_recovery(TARGET)
        except BlockingIOError:
            pass


def ready_to_investigate(home):
    data = snapshot(home)
    return not data.get('run_active') and data.get('status') == 'failure' and data.get('failure_kind') in ('verification', 'unexpected')


def incident_prompt(home):
    data = snapshot(home)
    config = configuration(home)
    safe = {key: data.get(key) for key in ('attempted_day', 'error', 'failure_kind', 'raw_digest', 'production_version')}
    return (f"KATMA checkout: {config['checkout']}. Evidence: {json.dumps(safe)}.\n"
        'Expected behavior: the daily update completes and matching version/checksum is confirmed in production.\n'
        'Missing/late data is not a code bug. Return source_data when upstream data is wrong or unavailable; '
        'do not spend another AI attempt repeating that investigation. Fix code only for a reproduced code bug.\n'
        'Stockbit backup prices may publish with source labels; never fabricate missing share counts or proof. '
        'Reports requiring unavailable inputs stay refused. Never weaken verification.\n')
