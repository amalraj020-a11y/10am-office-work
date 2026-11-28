"""Run one bounded EC2 OpenClaw office turn and verify its claimed result.

Private model output and delivery receipts stay under ~/.local/share/amala-office.
The daily start marker prevents an uncertain send from being repeated by a retry.
"""
import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from zoneinfo import ZoneInfo

from step_runner import verify_completion
from reconcile_partial import reconcile

ROOT = Path(__file__).resolve().parents[1]
STATE = Path.home() / '.local/share/amala-office'
MODEL = ('openai', 'gpt-6-luna')


def find_objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from find_objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from find_objects(child)


def final_text(payload):
    for item in find_objects(payload):
        reply = item.get('terminalReply')
        if isinstance(reply, dict) and isinstance(reply.get('text'), str):
            return reply['text']
    raise ValueError('OpenClaw returned no final assistant reply')


def parse_report(text):
    candidate = text.strip()
    if candidate.startswith('```'):
        candidate = '\n'.join(candidate.splitlines()[1:-1]).strip()
    report = json.loads(candidate)
    if not isinstance(report, dict) or report.get('status') not in ('complete', 'blocked'):
        raise ValueError('Office agent returned no valid completion status')
    if not isinstance(report.get('reason'), str) or not report['reason'].strip():
        raise ValueError('Office agent returned no reason')
    return report


def owner_context(slug):
    """Return only the public business details needed in the private owner report."""
    if not slug:
        return ''
    try:
        record = json.loads((ROOT / 'work' / slug / 'run.json').read_text())
        name = str(record.get('business_name', '')).strip()
        location = str(record.get('city') or record.get('location') or '').strip()
        live_url = str(record.get('live_url', '')).strip()
        results = record.get('send_results', {})
        outcomes = ', '.join(
            f'{channel}: {value.get("status", "unknown")}'
            for channel, value in results.items() if isinstance(value, dict))
        parts = [part for part in (
            'Shop: ' + name if name else '',
            'Location: ' + location if location else '',
            'Outreach: ' + outcomes if outcomes else '',
            'Live preview: ' + live_url if live_url else '') if part]
        return '\n'.join(parts)
    except Exception:
        return ''


def send_owner_report(run_dir, status, reason, slug=''):
    config = json.loads((STATE / 'step-runner.json').read_text())
    context = owner_context(slug)
    message = ('Boss, Amala 10 AM work: ' + status + '.\n' +
               (context + '\n' if context else '') + reason[:900] +
               '\nCompletion requires a live site and verified send receipts.')
    # Use the Gateway RPC directly so the daily worker is not limited by the
    # message CLI's short default RPC timeout.  The stable key makes a retry
    # safe if the first request times out after WhatsApp accepted the message.
    key_source = run_dir.name + '\n' + status + '\n' + reason
    key = 'amala-owner-report-' + hashlib.sha256(key_source.encode()).hexdigest()[:24]
    params = json.dumps({'to': config['owner'], 'message': message,
                         'channel': 'whatsapp', 'accountId': 'amala',
                         'idempotencyKey': key})
    args = ['openclaw', 'gateway', 'call', 'send', '--params', params,
            '--timeout', '60000', '--json']
    receipt = None
    for attempt in range(1, 3):
        try:
            sent = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                                  timeout=70, check=False)
            receipt = {'attempt': attempt, 'idempotency_key': key,
                       'exit_code': sent.returncode,
                       'stdout': sent.stdout[-5000:],
                       'stderr': sent.stderr[-1500:]}
            if sent.returncode == 0:
                break
        except Exception as exc:
            receipt = {'attempt': attempt, 'idempotency_key': key,
                       'status': 'unknown', 'error': str(exc)[:500],
                       'note': 'Retry uses the same idempotency key'}
    if receipt is None:
        receipt = {'status': 'unknown', 'idempotency_key': key,
                   'note': 'No owner-report attempt was recorded'}
    # `owner_email` is private EC2 configuration.  It is intentionally not
    # committed to this repository and is only used if WhatsApp did not accept.
    if receipt.get('exit_code') != 0 and config.get('owner_email'):
        body = run_dir / 'owner-report.txt'
        body.write_text(message)
        try:
            email = subprocess.run(
                ['/usr/bin/python3', str(ROOT / 'cloud/gmail_send.py'),
                 '--to', config['owner_email'], '--subject',
                 'Amala 10 AM work: ' + status, '--body-file', str(body)],
                cwd=ROOT, capture_output=True, text=True, timeout=100,
                check=False)
            receipt['email_fallback'] = {'exit_code': email.returncode,
                                         'stdout': email.stdout[-1500:],
                                         'stderr': email.stderr[-800:]}
        except Exception as exc:
            receipt['email_fallback'] = {'status': 'unknown',
                                         'error': str(exc)[:500]}
    (run_dir / 'owner-report.json').write_text(json.dumps(receipt, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--manual', action='store_true',
                        help='Create a distinct, one-time test run outside the daily timer')
    args = parser.parse_args()
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'office.lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('{"status":"already_running"}', flush=True)
            return 1
        day = datetime.now(ZoneInfo('Asia/Kolkata')).strftime('%Y-%m-%d')
        name = day + ('-manual-' + str(int(time.time())) if args.manual else '')
        run_dir = STATE / 'runs' / name
        run_dir.mkdir(parents=True, exist_ok=True)
        marker = run_dir / 'started.json'
        try:
            with marker.open('x') as stream:
                json.dump({'started_at': time.time(), 'model': '/'.join(MODEL)}, stream)
        except FileExistsError:
            print('{"status":"already_attempted"}', flush=True)
            return 1

        prompt_path = ROOT / 'cloud/office-task.md'
        if args.manual:
            prompt_path = run_dir / 'manual-prompt.md'
            prompt_path.write_text((ROOT / 'cloud/office-task.md').read_text() + '''

MANUAL LIVE TEST OVERRIDE: Raj requested the complete 10 AM workflow now, even
outside 10:00–11:00 IST. For this one manual test only, begin immediately and
use a 55 minute deadline from the start of this run. This is a real authorized
run: all research, contact, template, deployment, screenshot, record and send
gates remain mandatory. Do not reuse a prior shop or resend an unknown message.
Do not stop solely because the clock is outside 10:00–11:00 IST.
''')
        # Each daily or manual run needs its own conversation. Reusing the agent's
        # main session accumulated earlier probes and inflated model context.
        session_key = 'agent:amala-office:office-' + name
        command = ['openclaw', 'agent', '--agent', 'amala-office', '--model', 'openai/gpt-6-luna',
                   '--session-key', session_key, '--message-file',
                   str(prompt_path), '--thinking', 'low',
                   '--timeout', '3300', '--json']
        status, reason, slug = 'incomplete', 'Agent turn ended without verified completion.', ''
        try:
            process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True,
                                       start_new_session=True)
            try:
                stdout, stderr = process.communicate(timeout=3350)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    stdout, stderr = process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    stdout, stderr = process.communicate()
                (run_dir / 'agent-output.json').write_text(stdout)
                (run_dir / 'agent-stderr.txt').write_text(stderr[-10000:])
                raise RuntimeError('Office deadline reached; effects require reconciliation')
            (run_dir / 'agent-output.json').write_text(stdout)
            (run_dir / 'agent-stderr.txt').write_text(stderr[-10000:])
            if process.returncode:
                raise RuntimeError('OpenClaw agent exit code ' + str(process.returncode))
            payload = json.loads(stdout)
            used_expected = any(item.get('provider') == MODEL[0] and
                                item.get('model') == MODEL[1]
                                for item in find_objects(payload))
            if not used_expected:
                raise RuntimeError('Unexpected model route; no completion claimed')
            report = parse_report(final_text(payload))
            if report['status'] == 'complete':
                slug = report.get('slug', '')
                if not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', slug):
                    raise ValueError('Agent completed without a valid business slug')
                url = verify_completion(slug)
                status = 'complete'
                reason = report['reason'][:700] + '\nVerified: ' + url
            else:
                status, reason = 'blocked', report['reason'][:1000]
        except Exception as exc:
            reason = (type(exc).__name__ + ': ' + str(exc))[:1000]
            if 'process' in locals() and process.returncode not in (None, 0):
                try:
                    slug, url = reconcile(json.loads(marker.read_text())['started_at'], run_dir)
                    status = 'complete'
                    reason = ('OpenClaw stopped after recorded outreach; recovered without'
                              ' another send. Verified: ' + url)
                except Exception as recovery_exc:
                    reason += ('; recovery: ' + type(recovery_exc).__name__ + ': '
                               + str(recovery_exc))[:500]
        summary = {'status': status, 'reason': reason, 'finished_at': time.time(),
                   'model': '/'.join(MODEL)}
        (run_dir / 'result.json').write_text(json.dumps(summary, indent=2))
        send_owner_report(run_dir, status, reason, slug)
        print(json.dumps(summary), flush=True)
        return 0 if status == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
