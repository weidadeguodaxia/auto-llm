import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import Mock

from backend import codex_image_delivery as d
from backend.streaming import SSEDecoder
from backend.test_streaming_api import data_events, sse, response_event

PNG = 'iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAEElEQVR4nGNgGAWjYBTAAAADEAABPywr7AAAAABJRU5ErkJggg=='
IMAGE = {'type':'image_generation_call', 'id':'ig_one', 'status':'completed', 'result':PNG}


class TerminalEvents(unittest.TestCase):
    def decode(self, before=(), images=(IMAGE,), kind='response.completed', enabled=True):
        quota = Mock()
        d = SSEDecoder('public', 'fake-token', 32 << 20, quota=quota)
        d.codex_images = enabled
        raw = b''.join(before) + response_event(kind, output=list(images))
        frames = data_events(b''.join(wire for wire, _ in d.feed(raw)))
        quota.terminal.assert_called_once()
        return frames

    def test_repairs_multiple_terminal_only_images_in_order_once(self):
        second = {**IMAGE, 'id':'ig_two'}
        added = sse('response.output_item.added', sequence_number=4, output_index=0, item={**IMAGE,'result':None})
        frames = self.decode([added], [IMAGE, second, IMAGE])
        self.assertEqual([f['type'].split('.')[-1] for f in frames], ['added','done','added','done','completed'])
        self.assertEqual([f['sequence_number'] for f in frames], [4,5,6,7,8])
        self.assertEqual([f['output_index'] for f in frames[:-1]], [0,0,1,1])
        self.assertIsNone(frames[2]['item']['result'])
        self.assertEqual(frames[3]['item'], second)
        self.assertEqual(frames[-1]['response']['output'], [IMAGE,second,IMAGE])

    def test_already_delivered_and_opt_out_unchanged(self):
        sent = sse('response.output_item.done', sequence_number=1, output_index=0, item=IMAGE)
        self.assertEqual(len(self.decode([sent])), 2)
        self.assertEqual(len(self.decode(enabled=False)), 1)

    def test_no_completion_inferred_from_partial_failed_or_incomplete(self):
        self.assertEqual(len(self.decode(images=[{**IMAGE,'status':'in_progress'}, {**IMAGE,'result':''}])), 1)
        for status in ('response.failed','response.incomplete'):
            self.assertEqual(len(self.decode(kind=status)), 1)


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name); self.thread = str(uuid.uuid4()); self.turn = str(uuid.uuid4())
        self.path = self.home/'sessions'/'2026'/'11'/'25'/f'rollout-2026-11-25T01-00-00-{self.thread}.jsonl'
        self.path.parent.mkdir(parents=True)
        self.row('session_meta', {'id':self.thread,'model_provider':'auto_llm'})
        self.started(self.turn)
        self.event = dict(session_id=self.thread, turn_id=self.turn, transcript_path=str(self.path),
                          hook_event_name='Stop', stop_hook_active=False)

    def row(self, kind, payload):
        with self.path.open('a') as f:
            f.write(json.dumps({'type':kind, 'payload':payload}, separators=(',',':'))+'\n')

    def started(self, turn):
        self.row('event_msg', {'type':'task_started','turn_id':turn})

    def stop(self, **options):
        return d.handle(self.home, {**self.event, **options}, 'auto_llm')

    def test_only_complete_item_not_user_messages_and_reuse_bytes(self):
        self.row('response_item', {'type':'message','content':[IMAGE]})
        self.row('response_item', {**IMAGE,'status':'in_progress'})
        self.assertEqual(self.stop(), {})
        self.row('response_item', IMAGE); self.row('response_item', {**IMAGE,'id':'duplicate_pixels'})
        self.row('response_item', {'type':'message','content':['x'*80000]})
        reason = self.stop()['reason']
        self.assertEqual(reason.count('!['), 1)
        f = next(self.home.glob('visualizations/**/*.png'))
        self.assertEqual(f.read_bytes(), base64.b64decode(PNG))
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.stop(last_assistant_message=f'![already here]({f})'), {})
        self.assertEqual(self.stop(stop_hook_active=True), {})

    def test_reject_other_turn_provider_thread_and_external_path(self):
        self.row('response_item', IMAGE)
        self.assertEqual(self.stop(session_id=str(uuid.uuid4())), {})
        self.assertEqual(d.handle(self.home,self.event,'other'), {})
        self.assertEqual(self.stop(transcript_path='/tmp/other'), {})
        self.started(str(uuid.uuid4()))
        self.assertEqual(self.stop(), {})
        self.assertFalse((self.home/'visualizations').exists())

    def test_formats_are_detected_from_bytes_and_truncation_is_rejected(self):
        encoded = {
            'png': PNG,
            'webp': 'UklGRjwAAABXRUJQVlA4IDAAAADQAQCdASoQABAAAgA0JaACdLoB+AADsAD+8Oj3/yC5YXXI1/8gP+QH/ID/+PIAAAA=',
            'jpg': '/9j/4AAQSkZJRgABAgAAAQABAAD//gAQTGF2YzU5LjM3LjEwMAD/2wBDAAgEBAQEBAUFBQUFBQYGBgYGBgYGBgYGBgYHBwcICAgHBwcGBgcHCAgICAkJCQgICAgJCQoKCgwMCwsODg4RERT/xABMAAEBAAAAAAAAAAAAAAAAAAAABgEBAQAAAAAAAAAAAAAAAAAABgcQAQAAAAAAAAAAAAAAAAAAAAARAQAAAAAAAAAAAAAAAAAAAAD/wAARCAAQABADASIAAhEAAxEA/9oADAMBAAIRAxEAPwCLAFF/f//Z',
        }
        for suffix, value in encoded.items():
            with self.subTest(suffix=suffix):
                data = base64.b64decode(value)
                self.assertEqual(d.image_suffix(data), suffix)
                with self.assertRaises(ValueError):
                    d.image_suffix(data[:-2])
        with self.assertRaises(ValueError):
            d.image_suffix(b'<svg onload="alert(1)"></svg>')

    def test_suppresses_native_delivery_and_refuses_broken_or_symlinked_files(self):
        self.row('response_item', IMAGE)
        self.row('event_msg', {'type':'image_generation_end','call_id':IMAGE['id'],'status':'completed'})
        self.assertEqual(self.stop(), {})
        bad = base64.b64encode(base64.b64decode(PNG)[:-8]).decode()
        self.row('response_item', {**IMAGE,'id':'broken','result':bad})
        self.assertNotIn('decision', self.stop())
        self.assertFalse((self.home/'visualizations').exists())
        self.row('response_item', {**IMAGE,'id':'other'})
        (self.home/'visualizations').symlink_to(self.home/'sessions')
        self.assertNotIn('decision', self.stop())
        self.assertEqual(list((self.home/'sessions').rglob('*.png')), [])

    def test_installer_preserves_unrelated_hooks_and_is_idempotent(self):
        p = self.home/'hooks.json'; old = {'hooks':[{'type':'command','command':'other'}]}
        p.write_text(json.dumps({'hooks':{'Stop':[old],'SessionStart':[old]},'unrelated':123}))
        d.install(self.home,'auto_llm'); saved = p.read_bytes(); d.install(self.home,'auto_llm')
        self.assertEqual(p.read_bytes(), saved)
        result = json.loads(saved)
        self.assertEqual(result['hooks']['Stop'][0],old)
        self.assertEqual(len(result['hooks']['Stop']),2)
        self.assertNotIn('UserPromptSubmit',result['hooks'])
        self.assertEqual(result['hooks']['SessionStart'],[old]); self.assertEqual(result['unrelated'],123)
        file = next(self.home.glob('autollm-image-delivery/*.py'))
        self.assertIn(hashlib.sha256(file.read_bytes()).hexdigest()[:24],file.name)

    def test_quiet_context_has_no_feedback_and_export_is_turn_bound(self):
        e = {**self.event, 'hook_event_name':'UserPromptSubmit'}
        context = d.handle(self.home, e, 'auto_llm')
        self.assertEqual(set(context), {'hookSpecificOutput'})
        self.assertIn('--export-turn', context['hookSpecificOutput']['additionalContext'])
        self.assertEqual(d.handle(self.home, e, 'other'), {})
        self.assertFalse((self.home/'visualizations').exists())
        self.row('response_item', IMAGE)
        self.assertEqual(len(self.stop(hook_event_name='Export')['links']), 1)
        self.row('event_msg', {'type':'image_generation_end','call_id':IMAGE['id'],'status':'completed'})
        self.assertEqual(self.stop(hook_event_name='Export'), {'links':[], 'native':True})
        self.started(str(uuid.uuid4()))
        self.assertEqual(self.stop(hook_event_name='Export')['links'], [])

    def test_switch_delivery_mode_only_for_selected_provider(self):
        d.install(self.home,'other',quiet=False)
        def cli(flag):
            subprocess.run([sys.executable, d.__file__, flag], check=True, stdout=subprocess.DEVNULL,
                           env={**os.environ, 'CODEX_HOME':str(self.home)})
        cli('--install-quiet')
        p = self.home/'hooks.json'
        keep = json.loads(p.read_bytes())['hooks']['Stop'][0]
        quiet = p.read_bytes()
        self.assertEqual(json.loads(quiet)['hooks']['Stop'], [keep])
        self.assertEqual(len(json.loads(quiet)['hooks']['UserPromptSubmit']), 1)
        cli('--install')
        stop = p.read_bytes()
        events = json.loads(stop)['hooks']
        self.assertEqual(events['UserPromptSubmit'], [])
        self.assertEqual(len(events['Stop']), 2)
        self.assertEqual(events['Stop'][0], keep)
        for flag in ('--install-stop', '--install'):
            cli(flag)
            self.assertEqual(p.read_bytes(), stop)
        cli('--install-quiet')
        self.assertEqual(json.loads(p.read_bytes())['hooks'], json.loads(quiet)['hooks'])

    def test_quiet_first_install_creates_missing_home_without_stop(self):
        home = self.home/'new-codex-home'
        d.install(home,'auto_llm',quiet=True)
        self.assertEqual(set(json.loads((home/'hooks.json').read_bytes())['hooks']), {'UserPromptSubmit'})
