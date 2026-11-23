# -*- coding: utf-8 -*-
"""Public mail-branch tests (G3): confirmed endpoints, credential binding,
code-locked readonly/PEEK/TLS semantics, fake transports only.

Credentials here are synthetic strings protected by real current-user DPAPI on
Windows; no real account, server or network is involved. On non-Windows hosts
the DPAPI-dependent tests skip (the mail branch is documented Windows-only).
"""
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
SCRIPTS = HERE / 'skills' / 'job-search-workflow' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import runtime_config as rc  # noqa: E402
import mail_transport as mt  # noqa: E402
import mail_reader as mr  # noqa: E402
import mail_sent_copy as msc  # noqa: E402
from submissions import setup_mail  # noqa: E402

HOST_SMTP, HOST_IMAP = 'smtp.example.test', 'imap.example.test'
USER = 'applicant@example.test'
SECRET = 'synthetic-test-code'


def setup_root(root, sender=USER, imap_host=HOST_IMAP):
    (root / 'private').mkdir(parents=True, exist_ok=True)
    (root / 'preferences.json').write_text(json.dumps({
        'submission_channels': {'email': {
            'enabled': True, 'sender': sender, 'host': HOST_SMTP, 'port': 465,
            'imap': {'enabled': True, 'host': imap_host, 'port': 993,
                     'sent_mailbox': 'Sent Messages'}}}}), encoding='utf-8')
    (root / 'private' / 'mail-endpoint.json').write_text(json.dumps({
        'confirmed': True,
        'smtp': {'host': HOST_SMTP, 'username': USER, 'port': 465},
        'imap': {'host': HOST_IMAP, 'username': USER, 'port': 993}}), encoding='utf-8')


def save_bound_secret(root, smtp_host=HOST_SMTP, imap_host=HOST_IMAP, username=USER):
    mt.save_secret(root / 'private/smtp-auth.dpapi', SECRET, smtp_host, imap_host, username)


class FakeInbox:
    """Minimal read-only IMAP fake recording every command."""

    def __init__(self, messages=None):
        self.messages = messages or {}
        self.calls = []
        self.selected = None
        self.logged_in = None

    def login(self, user, secret):
        self.logged_in = (user, secret)
        return ('OK', [b'logged in'])

    def select(self, mailbox, readonly=False):
        self.calls.append(('select', mailbox, readonly))
        self.selected = mailbox
        return ('OK', [str(len(self.messages)).encode()])

    def response(self, name):
        return (name, [b'12345'])

    def uid(self, command, *args):
        self.calls.append(('uid', command) + args)
        if command == 'SEARCH':
            ids = ' '.join(str(u) for u in sorted(self.messages))
            return ('OK', [ids.encode()])
        if command == 'FETCH':
            uid = int(args[0])
            raw = self.messages[uid]
            query = args[1]
            if 'HEADER.FIELDS' in query:
                message = BytesParser(policy=policy.default).parsebytes(raw)
                headers = ''.join(f'{k}: {message[k]}\r\n' for k in
                                  ('Subject', 'From', 'To', 'Date', 'Message-ID') if message[k])
                body = headers.encode() + b'\r\n'
                meta = (f'{uid} (UID {uid} FLAGS (\\Seen) RFC822.SIZE {len(raw)} '
                        f'BODY[HEADER.FIELDS] {{{len(body)}}}').encode()
            else:
                body = raw
                meta = f'{uid} (UID {uid} BODY[] {{{len(body)}}})'.encode()
            return ('OK', [(meta, body), b')'])
        raise AssertionError('unexpected uid command ' + command)

    def logout(self):
        self.calls.append(('logout',))
        return ('BYE', [b''])


def sample_message(uid=1):
    message = EmailMessage()
    message['Subject'] = 'Interview invitation'
    message['From'] = 'hr@company.example.test'
    message['To'] = USER
    message['Date'] = 'Mon, 23 Nov 2026 09:00:00 +0800'
    message['Message-ID'] = f'<msg-{uid}@company.example.test>'
    message.set_content('Please find attached our invitation.')
    return message.as_bytes()


class TestInteractiveSetup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = {'host': HOST_SMTP, 'port': 465, 'sender': USER,
                         'imap': {'host': HOST_IMAP, 'port': 993}}
        self.private = self.root / 'private'

    def setup_with_synthetic_input(self):
        with mock.patch.object(sys, 'platform', 'win32'), \
                mock.patch.object(sys.stdin, 'isatty', return_value=True), \
                mock.patch('builtins.input', return_value='yes'), \
                mock.patch('getpass.getpass', return_value=SECRET), redirect_stdout(io.StringIO()):
            return setup_mail(self.root, self.settings)

    def test_unsupported_platform_fails_before_prompt(self):
        with mock.patch.object(sys, 'platform', 'linux'), mock.patch('builtins.input') as prompt:
            with self.assertRaisesRegex(ValueError, 'Windows'):
                setup_mail(self.root, self.settings)
            prompt.assert_not_called()
        self.assertFalse(self.private.exists())

    def test_invalid_hosts_fail_before_prompt_and_write(self):
        for invalid in ('', ' https://smtp.example.test', 'smtp.example.test:465', 'imap. example.test'):
            with self.subTest(invalid=invalid), mock.patch.object(sys, 'platform', 'win32'), \
                    mock.patch.object(sys.stdin, 'isatty', return_value=True), \
                    mock.patch('builtins.input') as prompt:
                self.settings['imap']['host'] = invalid
                with self.assertRaisesRegex(ValueError, 'IMAP host'):
                    setup_mail(self.root, self.settings)
                prompt.assert_not_called()
                self.assertFalse(self.private.exists())

    def test_failed_encrypt_can_retry(self):
        with mock.patch.object(mt, '_dpapi', side_effect=OSError('simulated encryption failure')):
            with self.assertRaisesRegex(OSError, 'encryption failure'):
                self.setup_with_synthetic_input()
        self.assertFalse(any(self.private.glob('*')))
        with mock.patch.object(mt, '_dpapi', return_value=b'synthetic encrypted test blob'):
            result = self.setup_with_synthetic_input()
        self.assertEqual(result['endpoint'], 'confirmed')
        self.assertTrue(rc.load_mail_confirmation(self.root)['confirmed'])
        self.assertEqual(len(list(self.private.iterdir())), 3)

    def test_failed_write_rolls_back_all_new_mail_files(self):
        for fail_at in (1, 2, 3):
            with self.subTest(fail_at=fail_at), \
                    mock.patch.object(mt, '_dpapi', return_value=b'synthetic encrypted test blob'), \
                    mock.patch.object(mt.os, 'fsync', side_effect=[None] * (fail_at - 1) + [OSError('disk failure')]):
                with self.assertRaisesRegex(OSError, 'disk failure'):
                    self.setup_with_synthetic_input()
                self.assertEqual(list(self.private.iterdir()), [])

class TestCredentialBinding(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        setup_root(self.root)
        self.secret_path = self.root / 'private/smtp-auth.dpapi'

    @unittest.skipUnless(os.name == 'nt', 'DPAPI is Windows-only')
    def test_save_writes_binding_and_load_checks_it(self):
        save_bound_secret(self.root)
        meta = json.loads((self.root / 'private/smtp-auth.dpapi.endpoint.json').read_text(encoding='utf-8'))
        self.assertEqual(meta, {'smtp_host': HOST_SMTP, 'imap_host': HOST_IMAP, 'username': USER})
        self.assertEqual(mt.load_secret(self.secret_path, HOST_SMTP, USER), SECRET)
        self.assertEqual(mt.load_secret(self.secret_path, HOST_IMAP, USER, protocol='imap'), SECRET)
        with self.assertRaises(rc.ConfigError):
            mt.load_secret(self.secret_path, 'smtp.other.test', USER)
        with self.assertRaises(rc.ConfigError):
            mt.load_secret(self.secret_path, 'imap.other.test', USER, protocol='imap')
        with self.assertRaises(rc.ConfigError):
            mt.load_secret(self.secret_path, HOST_SMTP, 'other@example.test')
        # SMTP host must not pass the IMAP check and vice versa
        with self.assertRaises(rc.ConfigError):
            mt.load_secret(self.secret_path, HOST_SMTP, USER, protocol='imap')

    @unittest.skipUnless(os.name == 'nt', 'DPAPI is Windows-only')
    def test_overwrite_refused(self):
        save_bound_secret(self.root)
        with self.assertRaises(ValueError):
            save_bound_secret(self.root)

    @unittest.skipUnless(os.name == 'nt', 'DPAPI is Windows-only')
    def test_missing_binding_fails_closed(self):
        save_bound_secret(self.root)
        (self.root / 'private/smtp-auth.dpapi.endpoint.json').unlink()
        with self.assertRaises(rc.ConfigError):
            mt.load_secret(self.secret_path, HOST_SMTP, USER)

    def test_host_username_must_be_paired(self):
        with self.assertRaises(ValueError):
            mt.load_secret(self.secret_path, HOST_SMTP, None)


class TestOpenInbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        setup_root(self.root)
        self.factory_calls = []

    def factory(self, host, port, ssl_context=None, timeout=None):
        self.factory_calls.append((host, port, ssl_context))
        self.fake = FakeInbox({1: sample_message()})
        return self.fake

    def test_missing_confirmation_refused_before_network(self):
        (self.root / 'private/mail-endpoint.json').unlink()
        with self.assertRaises(mr.MailReadError):
            with mr.open_inbox(self.root, factory=self.factory):
                pass
        self.assertEqual(self.factory_calls, [])

    def test_sender_mismatch_refused_before_network(self):
        setup_root(self.root, sender='someone.else@example.test')
        with self.assertRaises(mr.MailReadError):
            with mr.open_inbox(self.root, factory=self.factory):
                pass
        self.assertEqual(self.factory_calls, [])

    def test_prefs_host_conflict_refused(self):
        setup_root(self.root, imap_host='imap.other.test')
        with self.assertRaises(mr.MailReadError):
            with mr.open_inbox(self.root, factory=self.factory):
                pass
        self.assertEqual(self.factory_calls, [])

    def test_non_993_confirmation_refused(self):
        conf = json.loads((self.root / 'private/mail-endpoint.json').read_text(encoding='utf-8'))
        conf['imap']['port'] = 143
        (self.root / 'private/mail-endpoint.json').write_text(json.dumps(conf), encoding='utf-8')
        with self.assertRaises(mr.MailReadError):
            with mr.open_inbox(self.root, factory=self.factory):
                pass
        self.assertEqual(self.factory_calls, [])

    @unittest.skipUnless(os.name == 'nt', 'DPAPI is Windows-only')
    def test_unbound_credential_refused_before_network(self):
        # no credential saved at all
        with self.assertRaises(mr.MailReadError):
            with mr.open_inbox(self.root, factory=self.factory):
                pass
        self.assertEqual(self.factory_calls, [])

    @unittest.skipUnless(os.name == 'nt', 'DPAPI is Windows-only')
    def test_happy_path_readonly_peek_and_tls(self):
        save_bound_secret(self.root)
        with mr.open_inbox(self.root, factory=self.factory) as (client, mailbox):
            self.assertTrue(mailbox['readonly'])
            self.assertEqual(client.logged_in, (USER, SECRET))
            listing = mr.list_messages(client, mailbox, limit=5)
            self.assertEqual(listing['matched'], 1)
            self.assertEqual(listing['messages'][0]['subject'], 'Interview invitation')
            read = mr.read_message(client, mailbox, 1, mailbox['uidvalidity'])
            self.assertIn('invitation', read['body'])
        host, port, context = self.factory_calls[0]
        self.assertEqual((host, port), (HOST_IMAP, 993))
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode.name, 'CERT_REQUIRED')
        selects = [c for c in self.fake.calls if c[0] == 'select']
        self.assertEqual(selects, [('select', 'INBOX', True)])
        fetches = [c for c in self.fake.calls if c[0] == 'uid' and c[1] == 'FETCH']
        self.assertTrue(fetches)
        for call in fetches:
            self.assertIn('BODY.PEEK', call[3])   # never BODY[] without PEEK


class TestPlanEndpoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        setup_root(self.root)

    def test_matching_plan_passes(self):
        self.assertTrue(rc.check_plan_endpoint(
            {'host': HOST_SMTP, 'port': 465, 'sender': USER}, self.root))

    def test_changed_endpoint_refuses_old_plan(self):
        for change in ({'host': 'smtp.other.test'}, {'port': 587}, {'sender': 'other@example.test'}):
            plan = dict({'host': HOST_SMTP, 'port': 465, 'sender': USER}, **change)
            with self.assertRaises(rc.ConfigError):
                rc.check_plan_endpoint(plan, self.root)


class FakeSentClient(FakeInbox):
    """Sent-folder fake supporting readonly select, header scan and APPEND."""

    def __init__(self):
        super().__init__({})
        self.next_uid = 1
        self.appended = []

    def uid(self, command, *args):
        if command == 'FETCH' and 'HEADER.FIELDS (MESSAGE-ID)' in args[1]:
            self.calls.append(('uid', command) + args)
            rows = []
            for uid in sorted(self.messages):
                message = BytesParser(policy=policy.default).parsebytes(self.messages[uid])
                body = f'Message-ID: {message["Message-ID"]}\r\n\r\n'.encode()
                meta = f'{uid} (UID {uid} BODY[HEADER.FIELDS] {{{len(body)}}})'.encode()
                rows.append((meta, body))
            rows.append(b')')
            return ('OK', rows)
        return super().uid(command, *args)

    def append(self, mailbox, flags, internaldate, raw):
        self.calls.append(('append', mailbox, flags))
        self.appended.append(raw)
        self.messages[self.next_uid] = raw
        self.next_uid += 1
        return ('OK', [b'appended'])


class TestSentCopy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        setup_root(self.root)
        self.plan_id = 'abcdef0123456789'
        self.folder = self.root / 'outbox' / self.plan_id
        self.folder.mkdir(parents=True)
        self.factory_calls = []
        # synthetic PDF + real MIME draft via the transport builder
        self.pdf = self.folder / 'resume.pdf'
        self.pdf.write_bytes(b'%PDF-1.4\nsynthetic test resume\n%%EOF')
        payload_spec = {'recipient': 'hr@company.example.test',
                        'message_id': '<application-1@example.test>',
                        'subject': 'Application - Research Engineer',
                        'body': 'Dear hiring team, please find my resume attached.'}
        message = mt.build_message(dict(payload_spec, sender=USER), self.pdf)
        mt.write_draft(message, self.folder / 'application.eml')
        raw = (self.folder / 'application.eml').read_bytes()
        self.payload = {'channel': 'email', 'specification': payload_spec,
                        'draft_sha256': hashlib.sha256(raw).hexdigest(),
                        'pdf_sha256': hashlib.sha256(self.pdf.read_bytes()).hexdigest(),
                        'smtp_transport': {'host': HOST_SMTP, 'port': 465, 'sender': USER}}
        with closing(sqlite3.connect(self.root / 'workflow.sqlite3')) as db, db:
            db.execute('CREATE TABLE delivery_plans (id TEXT PRIMARY KEY, payload TEXT)')
            db.execute('CREATE TABLE delivery_attempts (plan TEXT, state TEXT, result TEXT, created TEXT)')
            db.execute('INSERT INTO delivery_plans VALUES (?,?)',
                       (self.plan_id, json.dumps(self.payload)))
            db.execute('INSERT INTO delivery_attempts VALUES (?,?,?,?)',
                       (self.plan_id, 'smtp_accepted',
                        json.dumps({'evidence': {'smtp_code': 250,
                                                 'message_id': payload_spec['message_id'],
                                                 'recipient': payload_spec['recipient']}}),
                        '2026-11-23T09:00:00+08:00'))

    def factory(self, host, port, ssl_context=None, timeout=None):
        self.factory_calls.append((host, port))
        self.fake = FakeSentClient()
        return self.fake

    def test_missing_confirmation_not_saved_zero_network(self):
        (self.root / 'private/mail-endpoint.json').unlink()
        state = msc.save_sent_copy(self.root, self.plan_id, factory=self.factory)
        self.assertEqual(state['status'], 'not_saved')
        self.assertEqual(self.factory_calls, [])

    def test_sender_mismatch_not_saved_zero_network(self):
        setup_root(self.root, sender='someone.else@example.test')
        state = msc.save_sent_copy(self.root, self.plan_id, factory=self.factory)
        self.assertEqual(state['status'], 'not_saved')
        self.assertEqual(self.factory_calls, [])

    @unittest.skipUnless(os.name == 'nt', 'DPAPI is Windows-only')
    def test_unbound_credential_not_saved_zero_network(self):
        state = msc.save_sent_copy(self.root, self.plan_id, factory=self.factory)
        self.assertEqual(state['status'], 'not_saved')
        self.assertEqual(self.factory_calls, [])

    @unittest.skipUnless(os.name == 'nt', 'DPAPI is Windows-only')
    def test_append_then_verify_saved(self):
        save_bound_secret(self.root)
        state = msc.save_sent_copy(self.root, self.plan_id, factory=self.factory)
        self.assertEqual(state['status'], 'saved_verified')
        self.assertFalse(state['smtp_resent'])
        self.assertEqual(self.factory_calls, [(HOST_IMAP, 993)])
        self.assertEqual(len(self.fake.appended), 1)
        selects = [c for c in self.fake.calls if c[0] == 'select']
        self.assertTrue(all(c[2] is True for c in selects))   # Sent scans stay readonly
        self.assertEqual(state['pdf_sha256'], self.payload['pdf_sha256'])

    @unittest.skipUnless(os.name == 'nt', 'DPAPI is Windows-only')
    def test_existing_copy_verified_without_append(self):
        save_bound_secret(self.root)
        first = msc.save_sent_copy(self.root, self.plan_id, factory=self.factory)
        self.assertEqual(first['status'], 'saved_verified')
        # second run against a client that already holds the message
        existing = FakeSentClient()
        existing.messages[1] = (self.folder / 'application.eml').read_bytes()
        existing.next_uid = 2
        state = msc.save_sent_copy(self.root, self.plan_id, factory=lambda *a, **k: existing)
        self.assertEqual(state['status'], 'verified_existing')
        self.assertEqual(existing.appended, [])

    @unittest.skipUnless(os.name == 'nt', 'DPAPI is Windows-only')
    def test_draft_tamper_refused(self):
        save_bound_secret(self.root)
        with (self.folder / 'application.eml').open('ab') as out:
            out.write(b'x')
        state = msc.save_sent_copy(self.root, self.plan_id, factory=self.factory)
        self.assertEqual(state['status'], 'not_saved')
        self.assertEqual(self.factory_calls, [])


if __name__ == '__main__':
    unittest.main()