"""Host-local Ops supervisor. Product pipelines remain owned by their repos."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import datetime
import re
import signal

from operations import Store, SERVICES, card, send_telegram
import katma_pipeline


def run(args, **kwargs):
    return subprocess.run(args, check=False, **kwargs)


def probe(unit):
    try:
        if run(['systemctl', '--user', 'is-active', '--quiet', unit], timeout=15).returncode != 0:
            return False
        # Kotrade's application/trading path is not exercised by a watchdog.
        return True
    except (OSError, subprocess.TimeoutExpired, KeyError, ValueError):
        return False



def investigate(args, timeout):
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def notify(store, title, detail):
    with store.db:
        store.db.execute('INSERT INTO outbox(body) VALUES (?)', (card(title, detail),))


def status(store):
    rows = store.status()
    if not rows:
        return 'Ops has not completed its first health check yet.'
    return '\n'.join(f"{'🟢' if row['healthy'] else '🔴'} {row['target']}: {'check passed' if row['healthy'] else 'check failed'}; checked {row['checked_at']}; AI attempts {row['repair_attempts']}/2." + (f" Incident: {row['incident_id']}." if row['incident_id'] else '') + (f" Blocked: {json.loads(row['evidence']).get('summary', 'Approval required.')}" if row['blocked'] else '')
                     for row in rows)


def initialize(store):
    store.db.execute('CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
    store.db.commit()


def paused(store):
    row = store.db.execute("SELECT value FROM settings WHERE name='paused'").fetchone()
    return row is not None and row[0] == 'yes'


def control(store, action):
    initialize(store)
    if action == 'status':
        return status(store) + '\n' + katma_pipeline.status(store.path.parent.parent) + ('\nAutomatic repairs are paused.' if paused(store) else '\nAutomatic repairs are enabled.')
    with store.db:
        store.db.execute("INSERT INTO settings VALUES ('paused',?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", ('yes' if action == 'pause' else 'no',))
    return 'Automatic repairs paused; monitoring continues.' if action == 'pause' else 'Automatic repairs enabled.'


def approve_repair(store, incident, scope, new_budget=False):
    if not incident or len(scope.strip()) < 8:
        return 'Provide the incident ID and the exact action you approve.'
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        row = store.db.execute('SELECT target,attempts,evidence FROM incidents WHERE incident_id=?', (incident,)).fetchone()
        if row is None:
            return 'That incident is not open.'
        if row[1] >= 2 and not new_budget:
            return 'Two attempts were used. Include new-budget only if you authorize two more attempts.'
        evidence = json.loads(row[2]) if row[2] else {}
        evidence['approval'] = {'scope':scope, 'new_budget':new_budget, 'at':datetime.datetime.now(datetime.timezone.utc).isoformat()}
        evidence.setdefault('approval_history', []).append(evidence['approval'])
        store.db.execute('UPDATE incidents SET blocked=0,attempts=?,evidence=? WHERE incident_id=?',
                         (0 if new_budget else row[1], json.dumps(evidence), incident))
    return 'Approval recorded for this incident only. Investigation can resume.'


def tick(store):
    # cron's flock serializes scheduled runs. This file lock also protects manual invocations.
    with store.exclusive('check'):
        katma_pipeline.observe(store, store.path.parent.parent)
        for label, unit in SERVICES.items():
            healthy = probe(unit)
            store.observe(label, healthy, 'The service check failed. Ops is investigating and will report the result.')
            if healthy:
                try:
                    with store.exclusive('repair', blocking=False):
                        store.confirm_recovery(label)
                except BlockingIOError:
                    pass
        if not paused(store) and any(not row['healthy'] and row['repair_attempts'] < 2 and not row['blocked'] for row in store.status()):
            try:
                with store.exclusive('repair', blocking=False):
                    subprocess.Popen(['/usr/bin/python', str(Path(__file__).with_name('launch.py')), 'repair'],
                        env=dict(os.environ), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, start_new_session=True)
            except BlockingIOError:
                pass
        store.deliver(send_telegram)


def repair(store, home):
    # Lock survives independently of Hermes and releases automatically on worker death.
    with store.exclusive('repair'):
        if paused(store):
            return
        for row in store.status():
            target = row['target']
            pipeline = target == katma_pipeline.TARGET
            if row['healthy'] or (not katma_pipeline.ready_to_investigate(home) if pipeline else probe(SERVICES[target])):
                continue
            attempt = store.claim_repair(target)
            if attempt is None:
                continue
            if row['blocked']:
                continue
            prompt = f'''Investigate this KIM operational incident now.
Target: {target}. Unit: {SERVICES.get(target, 'product pipeline')}. Persisted AI attempt: {attempt}/2.
Incident ID: {row['incident_id']}. Prior evidence: {row['evidence'] or 'None'}.
The target failed its configured check. Recheck before acting.
Use the ops-repair skill and all six selected engineering skills in its instructions.
{"Expected behavior: KATMA's verified update is confirmed in production." if pipeline else 'Expected behavior: the named service starts, passes its readiness check, and remains running.'}
A process being active alone is not proof that requests or Telegram routing work.
For code changes: create an incident issue in the affected repository, a NEW git worktree,
a failing public-interface test, fix, two independent reviews, PR and green checks.
Automerge/deploy only reversible operational changes with a tested rollback and real recovery check.
Approval exceptions: trading decisions/orders, credentials, permanent data deletion, spending.
{katma_pipeline.incident_prompt(home) if pipeline else 'This is a Kotrade service incident. Preserve KATMA and kim-data.'}
Do not change other profiles' models, memory, permissions, or bot routes.
Never print credentials or dump config/auth files. Send no messages yourself: return a concise
result; the deterministic supervisor handles notifications. Return BLOCKED if approval is needed.
If unable to reproduce, do not invent a fix. Exit with the exact blocker.
Return ONLY one JSON object: {{"status":"fixed|unresolved|blocked|source_data", "summary":"reason or precise action required", "issue_url":"", "pr_url":"", "evidence":[]}}.
A blocked approval must identify exactly what Faiz must approve. Reuse the prior incident issue.

'''
            path = home / 'runtime' / 'repair-prompt.txt'
            path.write_text(prompt)
            path.chmod(0o600)
            try:
                result = investigate(['hermes', '-p', 'kim-ops', 'chat', '--query-file', str(path),
                              '--oneshot', '-Q', '--max-turns', '100', '--run-budget', '3300',
                              '-s', 'ops-repair'], timeout=3450)
                summary = (result.stdout or '')[-16000:]
                for key, value in os.environ.items():
                    if value and any(word in key for word in ('KEY', 'TOKEN', 'SECRET', 'PASSWORD')):
                        summary = summary.replace(value, '<REDACTED>')
                summary = re.sub(r'\b\d{6,}:[A-Za-z0-9_-]{20,}', '<REDACTED>', summary)
                log = home / 'runtime' / f'repair-{datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S")}.txt'
                log.write_text(summary)
                log.chmod(0o600)
                try:
                    outcome, _ = json.JSONDecoder().raw_decode(summary[summary.index('{'):])
                    if outcome.get('status') not in ('fixed', 'unresolved', 'blocked', 'source_data') or not isinstance(outcome.get('summary'), str):
                        raise ValueError('Invalid worker outcome')
                except (ValueError, TypeError, AttributeError):
                    outcome = {'status':'unresolved', 'summary':'The worker did not return a valid repair result.'}
                if pipeline and outcome['status'] == 'source_data':
                    outcome['raw_digest'] = katma_pipeline.snapshot(home).get('raw_digest')
                store.outcome(target, outcome)
                if pipeline and outcome['status'] == 'source_data':
                    notify(store, '⚠️ Ops — KATMA source data needs correction', 'The source data is unavailable or inconsistent. Code repairs have stopped; scheduled data retries continue.')
                    store.deliver(send_telegram)
                    break
                if outcome['status'] == 'blocked':
                    notify(store, '🔴 Ops — Your approval is needed', outcome['summary'][:1000])
                    store.deliver(send_telegram)
                    break
                if pipeline and outcome['status'] == 'fixed':
                    if 'started' in katma_pipeline.retry(home):
                        break
            except (OSError, subprocess.TimeoutExpired):
                notify(store, '🔴 Ops — Investigation interrupted', 'The repair worker failed or exceeded its time limit. The attempt remains counted.')
            # Never announce repair success solely from the model's final answer.
            healthy = (katma_pipeline.snapshot(home).get('status') in ('success', 'partial')
                       and bool(katma_pipeline.snapshot(home).get('production_sha256'))) if pipeline else probe(SERVICES[target])
            store.observe(target, healthy, 'The configured check still fails after investigation.', notify=not pipeline)
            if healthy:
                store.confirm_recovery(target)
            if not healthy:
                title = '🔴 Ops — Your help is needed' if attempt >= 2 else '🔴 Ops — Repair did not restore service'
                detail = ('Two AI attempts were used. Further automatic repairs have stopped.' if attempt >= 2
                          else 'The service is still unavailable. One AI attempt remains.')
                notify(store, title, detail)
            else:
                notify(store, '✅ Ops — KATMA publication confirmed' if pipeline else '🟡 Ops — Service is running', 'Verified data is confirmed in production.' if pipeline else 'The configured check passed after investigation. Full repair evidence is available from Ops.')
            store.deliver(send_telegram)
            break


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('check', 'repair', 'status', 'pause', 'resume', 'delivery-test', 'approve-repair', 'katma-status', 'katma-retry', 'katma-failed'))
    parser.add_argument('--home', type=Path, default=Path(os.environ.get('KIM_OPS_HOME', str(Path.home()/'.hermes/profiles/kim-ops'))))
    parser.add_argument('--incident', default='')
    parser.add_argument('--approval', default='')
    parser.add_argument('--new-budget', action='store_true')
    args = parser.parse_args()
    home = args.home
    store = Store(home / 'runtime' / 'operations.sqlite')
    initialize(store)
    try:
        if args.action == 'katma-status': print(katma_pipeline.status(home))
        elif args.action == 'katma-retry': print(katma_pipeline.retry(home))
        elif args.action == 'katma-failed':
            notify(store, '🔴 Ops — KATMA processing stopped', 'The scheduled process could not finish. Ask Ops to retry the update.')
            store.deliver(send_telegram)
        elif args.action == 'approve-repair': print(approve_repair(store, args.incident, args.approval, args.new_budget))
        elif args.action == 'check': tick(store)
        elif args.action == 'repair': repair(store, home)
        elif args.action == 'delivery-test':
            notify(store, '🟢 Ops — Delivery test', 'This message was generated and delivered by code without an AI model.')
            store.deliver(send_telegram)
        else: print(control(store, args.action))
    finally:
        store.close()


if __name__ == '__main__':
    main()
