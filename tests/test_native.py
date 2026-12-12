"""Black-box acceptance against the native daemon and a local fake Responses API.

Run explicitly with HMUX_TEST_BINARY=/path/to/codex pytest -q tests/test_native.py.
The interop test reads the local v0.9.1 Git tag or a copy of its src/ under v091/.
No test uses the caller's CODEX_HOME, App socket, or real provider credentials.
"""
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import psutil
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments'))
from mock_responses import MockResponses
from harness_mux.compat import env_get
from harness_mux.tasks import SOURCE_KINDS
from harness_mux.transport import Rpc
from codex_provider_runtime.runtime import private_socket_directory


BINARY = env_get("HMUX_TEST_BINARY")
pytestmark = pytest.mark.skipif(not BINARY, reason='Set HMUX_TEST_BINARY for isolated native acceptance')


class NativeFixture:
    def __init__(self, root, mock):
        self.root, self.mock = root, mock
        self.app = None
        self.log = None
        # Native Windows AF_UNIX rejects the inherited Temp directory ACL.
        # Only this disposable fixture directory is made private.
        private_socket_directory(root)
        self.home = root / 'home'
        self.home.mkdir()
        self.sock = root / 'app.sock'
        self.state = root / 'state'
        self.trace = root / 'rpc.jsonl'
        self.trace.touch()
        self.env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'COMSPEC', 'PATHEXT') if k in os.environ}
        self.env.update(
            HOME=str(root), USERPROFILE=str(root), XDG_CONFIG_HOME=str(root), CODEX_HOME=str(self.home),
            TMPDIR=str(root), TEMP=str(root), TMP=str(root), PYTHONUTF8='1',
            HMUX_RUNTIME_DIR=str(root), HMUX_STATE_DIR=str(self.state), HMUX_BUS_DIR=str(root / 'bus'),
            HMUX_CONFIG_FILE=str(root / 'config.json'), HMUX_CODEX_BINARY=BINARY,
            CODEX_APP_SERVER_SOCKET=str(self.sock),
            PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'),
            HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1',
            ALL_PROXY='http://127.0.0.1:1', NO_PROXY='127.0.0.1,localhost',
        )
        self.argv = [sys.executable, '-m', 'codex_provider_runtime.cli', '--home', str(self.home),
                     '--binary', BINARY, '--app-socket', str(self.sock)]
        self.home.joinpath('config.toml').write_text(f'''model="gpt-6.1-sol"
model_provider="fixture-a"
[features]
code_mode_host=true
multi_agent=true
# Keep plugin resolution and its background checkout out of the fixture.
plugins=false
plugin_discovery_prefetch=false
remote_plugin=false
[model_providers.fixture-a]
name="Fixture A"
base_url="{mock.url}/a/v1"
wire_api="responses"
experimental_bearer_token="local-fixture-only-a"
[model_providers.fixture-b]
name="Fixture B"
base_url="{mock.url}/b/v1"
wire_api="responses"
experimental_bearer_token="local-fixture-only-b"
''')
        self.log = root.joinpath('app.log').open('wb')
        process_options = ({'creationflags': subprocess.CREATE_NO_WINDOW |
                            subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt'
                           else {'start_new_session': True})
        self.app = subprocess.Popen([BINARY, 'app-server', '--listen', 'unix://' + str(self.sock)],
                                    env=self.env, cwd=root, stdin=subprocess.DEVNULL,
                                    stdout=self.log, stderr=self.log, **process_options)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            assert self.app.poll() is None, root.joinpath('app.log').read_text()
            if self.sock.exists():
                row = self.call('doctor')
                if any(s.get('reachable') and s.get('kind') == 'app' for s in row['servers']):
                    return
            time.sleep(.1)
        raise AssertionError('Isolated native App fixture did not become ready')

    def call_raw(self, *args, expected=0, external=False):
        argv = self.argv + (['--external', '--sender', 'pytest'] if external else []) + list(args)
        completed = subprocess.run(argv, env=self.env, cwd=self.root, text=True, capture_output=True, timeout=35)
        assert completed.returncode == expected, (argv, completed.returncode, completed.stdout, completed.stderr)
        return completed

    def call(self, *args, **options):
        completed = self.call_raw(*args, **options)
        raw = completed.stdout or completed.stderr
        return json.loads(raw)

    def calls(self, method=None):
        rows = [json.loads(line) for line in self.trace.read_text().splitlines()]
        return [r for r in rows if method is None or r['method'] == method]

    def create(self, title, provider='fixture-b', **options):
        argv = ['create', '--provider', provider, '--title', title, '--cwd', str(self.root)]
        for key, value in options.items():
            argv.extend(['--' + key.replace('_', '-'), str(value)])
        return self.call(*argv)

    def cleanup(self):
        # Kill only processes launched into this fixture's private records/watch files.
        for path in self.root.glob('cpr-*/*.json'):
            record = json.loads(path.read_text())
            try:
                process = psutil.Process(record['pid'])
                if abs(process.create_time() - record['created']) < .01 and record['socket'] in ' '.join(process.cmdline()):
                    process.terminate()
                    process.wait(10)
            except (KeyError, psutil.Error):
                pass
        for path in self.state.glob('watches/*.json'):
            job = json.loads(path.read_text())
            try:
                process = psutil.Process(job['pid'])
                if str(path) in process.cmdline() and '_watch' in process.cmdline():
                    process.terminate()
                    process.wait(10)
            except (KeyError, psutil.Error):
                pass
        if self.app is not None and self.app.poll() is None:
            self.app.terminate()
            self.app.wait(10)
        if self.log is not None:
            self.log.close()


@pytest.fixture
def native():
    with tempfile.TemporaryDirectory(prefix='hm-') as directory, MockResponses() as mock:
        fixture = NativeFixture.__new__(NativeFixture)
        try:
            fixture.__init__(Path(directory), mock)
            yield fixture
        finally:
            fixture.cleanup()


def test_native_creation_routing_names_and_receipts(native):
    before = len(native.mock.requests)
    source = native.create('Native exact', model='gpt-6-astra', effort='medium', context_window=100000)
    assert len(native.mock.requests) == before, 'Empty creation performed inference'
    assert source['model'] == 'gpt-6-astra' and source['effort'] == 'medium'
    assert source['context'] == {'model_context_window': 100000}
    found = native.call('find', '--name', 'Native exact')['thread']
    assert found['id'] == source['threadId'] and found['modelProvider'] == 'fixture-b'
    child = native.call('fork', '--thread', source['threadId'], '--provider', 'fixture-a', '--title', 'Native fork')
    assert child['provider'] == 'fixture-a'
    assert len(native.mock.requests) == before, 'Empty fork performed inference'
    second = native.create('Native exact second')
    unique = native.call('find', '--name', 'EXACT SECOND')['thread']
    assert unique['id'] == second['threadId']
    unknown = native.call('server', 'ensure', '--provider', 'missing-provider', expected=1)
    assert 'Unknown native provider ID' in unknown['error']
    rejected = native.call('send', '--name', 'Native', '--message', 'SHOULD_NOT_SEND', expected=1)
    assert 'exactly one match' in rejected['error']
    assert len(native.mock.requests) == before
    exact = native.call('find', '--name', 'Native exact')['thread']
    assert exact['id'] == source['threadId']
    sent = native.call('send', '--name', 'Native exact', '--message', 'SHORT', '--wait', '--timeout', '10', '--request-id', 'native-repeat')
    assert sent['status'] == 'completed'
    assert any(r['path'] == '/b/v1/responses' and r['model'] == 'gpt-6-astra' and r['effort'] == 'medium' for r in native.mock.requests), native.mock.requests
    before_populated_fork = len(native.mock.requests)
    populated = native.call('fork', '--thread', source['threadId'], '--provider', 'fixture-a', '--title', 'Populated cross fork')
    assert len(native.mock.requests) == before_populated_fork, 'Populated fork performed inference'
    assert populated['provider'] == 'fixture-a'
    assert populated['model'] == 'gpt-6-astra' and populated['effort'] == 'medium'
    fork_done = native.call('send', '--thread', populated['threadId'], '--message', 'FORK SHORT', '--wait', '--timeout', '10')
    assert fork_done['status'] == 'completed'
    assert native.mock.requests[-1]['path'] == '/a/v1/responses'
    assert native.mock.requests[-1]['model'] == 'gpt-6-astra' and native.mock.requests[-1]['effort'] == 'medium'
    after = len(native.mock.requests)
    repeated = native.call('send', '--name', 'Native exact', '--message', 'SHORT', '--wait', '--timeout', '10', '--request-id', 'native-repeat')
    assert repeated['reusedReceipt'] is True and repeated['turnId'] == sent['turnId']
    assert len(native.mock.requests) == after, 'Receipt retry performed duplicate inference'
    thread = native.call('read', '--thread', source['threadId'])['thread']
    assert any(t['id'] == sent['turnId'] for t in thread['turns'])
    conflict = native.call('send', '--thread', source['threadId'], '--provider', 'fixture-a', '--message', 'SHOULD_NOT_SEND', expected=1)
    assert 'Provider conflict' in conflict['error'] and len(native.mock.requests) == after
    native.call('server', 'stop', '--provider', 'fixture-b')
    resumed = native.call('resume', '--thread', source['threadId'])
    assert resumed['context'] == {'model_context_window': 100000}
    assert resumed['model'] == 'gpt-6-astra' and resumed['effort'] == 'medium'
    again = native.call('send', '--thread', source['threadId'], '--message', 'AFTER RESTART', '--wait', '--timeout', '10')
    assert again['status'] == 'completed'
    rollout = next(native.home.glob('sessions/**/*' + source['threadId'] + '.jsonl'))
    context_windows = [v['payload']['model_context_window'] for line in rollout.read_text().splitlines()
                       for v in [json.loads(line)] if v.get('type') == 'event_msg' and v['payload'].get('type') == 'task_started']
    assert context_windows == [95000, 95000]
    denied = native.call('server', 'stop', '--provider', 'fixture-a', expected=1)
    assert 'never stopped' in denied['error'] and native.app.poll() is None


def test_native_disconnect_interrupt_and_auto_ensure_external(native):
    thread = native.create('Slow native')
    before = len(native.mock.requests)
    missing_sender = native.call('--external', 'send', '--thread', thread['threadId'],
                                 '--message', 'SHOULD_NOT_SEND', expected=1)
    assert 'sender attribution' in missing_sender['error']
    assert len(native.mock.requests) == before
    sent = native.call('send', '--thread', thread['threadId'], '--message', 'SLOW_E1')
    # The send CLI has exited, leaving no subscriber; the owned native daemon continues.
    done = native.call('wait', '--thread', thread['threadId'], '--turn', sent['turnId'], '--timeout', '10')
    assert done['status'] == 'completed'
    second = native.call('send', '--thread', thread['threadId'], '--message', 'SLOW_E1 again')
    refused = native.call('server', 'stop', '--provider', 'fixture-b', expected=1)
    assert 'active tasks' in refused['error']
    native.call('interrupt', '--thread', thread['threadId'], '--turn', second['turnId'])
    interrupted = native.call('wait', '--thread', thread['threadId'], '--turn', second['turnId'], '--timeout', '10', expected=4)
    assert interrupted['status'] == 'interrupted'
    native.call('server', 'stop', '--provider', 'fixture-b')
    started = native.call('send', '--thread', thread['threadId'], '--message', 'SHORT EXTERNAL',
                          '--request-id', 'native-external', '--wait', '--timeout', '10', external=True)
    assert started['status'] == 'completed' and started['provider'] == 'fixture-b'
    assert '[From pytest, an external agent, via codex-provider-runtime.]' in json.dumps(native.mock.last_body)
    before_conflict = len(native.mock.requests)
    sender_conflict = native.call('--external', '--sender', 'different sender', 'send',
                                  '--thread', thread['threadId'], '--message', 'SHORT EXTERNAL',
                                  '--request-id', 'native-external', expected=1)
    assert 'different operation' in sender_conflict['error']
    assert len(native.mock.requests) == before_conflict, 'Sender conflict performed inference'
    assert native.app.poll() is None


def test_native_one_shot_reply_wakes_idle_destination(native):
    destination = native.create('Reply destination', provider='fixture-a')
    source = native.create('Reply source')
    sent = native.call('send', '--thread', source['threadId'], '--message', 'SHORT', '--reply-to', destination['threadId'], '--request-id', 'native-watch')
    path = Path(sent['watchFile'])
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        state = json.loads(path.read_text())
        if state['state'] in {'completed', 'failed', 'waiting'}:
            break
        time.sleep(.1)
    assert state['state'] == 'completed', state
    assert state['result']['replyVerified'] and state['result']['newTurnStarted']
    replied_turn = state['result']['turnId']
    done = native.call('wait', '--thread', destination['threadId'], '--turn', replied_turn, '--timeout', '10')
    assert done['status'] == 'completed'
    before = len(native.mock.requests)
    again = native.call('send', '--thread', source['threadId'], '--message', 'SHORT', '--reply-to', destination['threadId'], '--request-id', 'native-watch')
    assert again['watchId'] == sent['watchId']
    assert len(native.mock.requests) == before


def test_native_empty_configuration_survives_owned_restart(native):
    created = native.create('Empty cold configuration', model='gpt-6-astra', effort='medium', context_window=100000)
    assert not native.mock.requests
    native.call('server', 'stop', '--provider', 'fixture-b')
    found = native.call('find', '--name', 'Empty cold configuration')['thread']
    assert found['id'] == created['threadId'] and found['modelProvider'] == 'fixture-b'
    assert not native.mock.requests, 'Offline empty name lookup performed inference'
    sent = native.call('send', '--name', 'Empty cold configuration', '--message', 'AFTER EMPTY RESTART', '--wait', '--timeout', '10')
    assert sent['status'] == 'completed' and sent['threadId'] == created['threadId']
    assert len(native.mock.requests) == 1
    assert native.mock.requests[-1]['model'] == 'gpt-6-astra'
    assert native.mock.requests[-1]['effort'] == 'medium'
    resumed = native.call('resume', '--thread', created['threadId'])
    assert resumed['model'] == 'gpt-6-astra' and resumed['effort'] == 'medium', resumed
    assert resumed['context'] == {'model_context_window': 100000}
    assert len(native.mock.requests) == 1, 'Explicit idle resume performed inference'


def test_native_multi_wait_with_consumer_anchor_and_inbox(native):
    t1 = native.create('Multi one', provider='fixture-a')
    t2 = native.create('Multi two', provider='fixture-b')
    # Anchor consumer via send on both threads across different providers
    s1 = native.call('send', '--thread', t1['threadId'], '--message', 'SHORT', '--consumer', 'native-agy')
    s2 = native.call('send', '--thread', t2['threadId'], '--message', 'SHORT', '--consumer', 'native-agy')
    assert s1['consumerAnchored'] == 'native-agy' and s2['consumerAnchored'] == 'native-agy'
    # Push a structured inbox escalation simultaneously
    pushed = native.call('inbox', 'push', '--channel', 'native-ch', '--kind', 'milestone',
                         '--summary', 'stage 1 ready', '--thread', t1['threadId'], '--request-id', 'native-inbox-1')
    assert pushed['seq'] == 1
    # Unified wait catches events across threads and inbox with exit 0
    seen_sources = set()
    seen_threads = set()
    for _ in range(3):
        ev_pack = native.call('wait', '--thread', t1['threadId'], '--thread', t2['threadId'],
                              '--inbox', 'native-ch', '--consumer', 'native-agy', '--timeout', '10')
        assert ev_pack['status'] == 'events'
        for ev in ev_pack['events']:
            seen_sources.add(ev['source'])
            if ev.get('source') == 'thread':
                seen_threads.add(ev['threadId'])
        if {'inbox', 'thread'} <= seen_sources and {t1['threadId'], t2['threadId']} <= seen_threads:
            break
    assert {'inbox', 'thread'} <= seen_sources
    assert {t1['threadId'], t2['threadId']} <= seen_threads
    # Re-arming after drain times out cleanly with exit 5 (no duplicate wakeups)
    timed_out = native.call('wait', '--thread', t1['threadId'], '--thread', t2['threadId'],
                            '--inbox', 'native-ch', '--consumer', 'native-agy', '--timeout', '0.3', expected=5)
    assert timed_out['status'] == 'timeout'


def _traced_client():
    """Trace only public query keys and operation identity, never prompts or credentials."""
    from harness_mux import __version__, cli, rpc

    def record(**row):
        with Path('rpc.jsonl').open('a') as output:
            print(json.dumps(row), file=output)

    original = Rpc.request

    async def tracked(self, method, params, *args, **kwargs):
        keys = ('threadId', 'includeTurns', 'limit', 'itemsView', 'sortDirection', 'archived',
                'includedThreadIds', 'modelProvider', 'modelProviders')
        record(method=method, **{k: params[k] for k in keys if k in params})
        return await original(self, method, params, *args, **kwargs)

    Rpc.request = tracked

    # Keep the actual v1 transport, parsing and command dispatch. Replace just
    # OpenSSH's process with the selected release's local stdio server.
    def loopback(spec):
        src = os.environ['V091_SRC'] if spec.name == 'old' else os.environ['PYTHONPATH']
        return [sys.executable, '-c',
                'import runpy,sys; sys.path.insert(0, sys.argv.pop(1)); '
                'runpy.run_path(sys.argv.pop(1), run_name="__main__")',
                src, str(Path(__file__).resolve()), '--trace-native', 'rpc']

    rpc.build_ssh_argv = loopback
    if sys.argv[1:] == ['rpc']:
        os.environ['HMUX_NODE_ID'] = 'B'
        dispatch = rpc.dispatch_rpc_request

        async def receive(envelope, **kwargs):
            keys = ('op', 'protoVersion', 'originNode', 'external', 'sender', 'requestId')
            record(method='rpc', version=__version__, **{k: envelope[k] for k in keys})
            result = await dispatch(envelope, **kwargs)
            if envelope['op'] == os.environ.get('DROP_REPLY'):
                raise SystemExit(255)
            return result

        rpc.dispatch_rpc_request = receive
    return cli.main()


@pytest.fixture
def traced(native, request):
    native.argv[1:3] = [str(Path(__file__).resolve()), '--trace-native']
    yield native
    print(request.node.name, dict(Counter(r['method'] for r in native.calls())),
          'mock POSTs', len(native.mock.requests))


def test_native_n1_permissions(traced):
    n = traced
    tid = n.create('Empty', 'fixture-a')['threadId']
    receipts = {p: p.read_bytes() for p in (n.state / 'receipts').glob('*.json')}
    before = n.calls()
    for index, args in enumerate([
        ['create', '--cwd', str(n.root)],
        ['fork', '--thread', tid],
        ['send', '--session', 'codex:' + tid, '--message', 'SHOULD_NOT_SEND'],
    ], 1):
        result = n.call_raw(*args, '--permission-mode', 'plan', '--request-id', f'bad{index}', expected=2)
        assert result.stdout == ''
        assert json.loads(result.stderr)['errorType'] == 'UnsupportedCapabilityError'
    assert n.calls() == before
    assert {p: p.read_bytes() for p in (n.state / 'receipts').glob('*.json')} == receipts
    assert [row['id'] for row in n.call('list')['threads']] == [tid]
    child = n.call('fork', '--thread', tid)
    assert child['firstTurnRequested'] is child['implicitPrompt'] is False
    assert not n.mock.requests


def test_native_n2_models(traced):
    n = traced

    async def directory(provider):
        params = {'limit': 100, 'includeHidden': False}
        if provider:
            params['modelProvider'] = provider
        models = []
        async with Rpc(n.sock, BINARY) as c:
            while True:
                page = await c.request('model/list', params)
                models.extend(page['data'])
                if not page.get('nextCursor'):
                    return models
                params['cursor'] = page['nextCursor']

    for provider in (None, 'fixture-b'):
        args = ['--provider', provider] if provider else []
        if provider:
            assert 'fixture-b' in n.call_raw('models', *args, '--format', 'text').stdout
        result = n.call('models', *args)
        expected = asyncio.run(directory(provider))
        assert result['models'] == expected
        assert result['provider'] == (provider or 'fixture-a')
        print(result['provider'], 'models', len(expected))
    assert not n.calls('turn/start') and not n.mock.requests
    assert not list((n.state / 'receipts').glob('*.json'))


def _send(n, tid, message='SHORT'):
    return n.call('send', '--thread', tid, '--message', message, '--wait', '--timeout', '10')['turnId']


def test_native_n3_window_and_status(traced):
    n = traced
    tid = n.create('Read window')['threadId']
    turns = [_send(n, tid, 'm' + str(i)) for i in range(1, 4)]
    assert len(set(turns)) == 3
    start = len(n.calls())
    args = ['read', '--thread', tid]
    window = n.call(*args, '--limit', '2')['thread']
    assert [t['id'] for t in window['turns']] == turns[1:]
    rendered = n.call_raw(*args, '--last', '--format', 'text').stdout
    assert 'm3' in rendered and 'm1' not in rendered and 'm2' not in rendered
    assert rendered.count('MOCK_OK') == 1
    assert n.call_raw(*args, '--last', '--format', 'quiet').stdout == 'MOCK_OK\n'
    assert n.call(*args, '--limit', '0')['thread']['turns'] == []
    calls = n.calls()[start:]
    assert not any(r.get('includeTurns') for r in calls)
    assert [(r['limit'], r['itemsView']) for r in calls if r['method'] == 'thread/turns/list'] == [
        (2, 'full'), (1, 'full'), (1, 'full')]
    status = n.call('status', '--thread', tid)
    assert status['turnCount'] == 3 and status['turnStatus'] == 'completed'
    assert status['latestTurnId'] == status['lastTurnId'] == turns[-1]
    assert status['activeTurnId'] is None and len(n.mock.requests) == 3


def test_native_n4_watch(traced):
    n = traced
    tid = n.create('Live watch', 'fixture-a')['threadId']
    sent = n.call('send', '--thread', tid, '--message', 'SLOW_E1')
    status = n.call('status', '--thread', tid)
    assert status['threadStatus']['type'] == 'active'
    assert status['activeTurnId'] == sent['turnId']
    assert 'active' in n.call_raw('list', '--format', 'text').stdout
    watch = ['watch', '--thread', tid, '--timeout', '10', '--format']
    assert n.call_raw(*watch, 'quiet').stdout == 'MOCK_OK\n'
    n.call('send', '--thread', tid, '--message', 'SLOW_E1 again')
    frames = [json.loads(line) for line in n.call_raw(*watch, 'json').stdout.splitlines()]
    assert [r['type'] for r in frames].count('done') == 1 and frames[-1]['type'] == 'done'
    assert frames[-1]['status'] == 'completed'
    assert n.call_raw(*watch, 'quiet').stdout == 'MOCK_OK\n'
    assert len(n.mock.requests) == 2


def test_native_n5_catalog_and_batch(traced):
    n = traced
    first = n.create('Prefix Alpha', 'fixture-a')['threadId']
    second = n.create('Prefix Beta')['threadId']
    empty = n.create('Empty', 'fixture-a')['threadId']
    _send(n, first)
    _send(n, second)
    for flags, key in [([], 'threads'), (['--name', 'prefIX'], 'threads'),
                       (['--harness', 'all'], 'sessions')]:
        full = n.call('list', *flags)[key]
        if not flags:
            assert {row['id'] for row in full} == {first, second, empty}
        start = len(n.calls())
        assert n.call('list', *flags, '--limit', '1')[key] == full[:1]
        calls = n.calls()[start:]
        assert sum(r['method'] == 'thread/list' for r in calls) == 1
        assert not any(r.get('includeTurns') for r in calls)
        print(flags, dict(Counter(r['method'] for r in calls)))

    async def verify_batch():
        async with Rpc(n.sock, BINARY) as c:
            for archived, expected in [(False, {second}), (True, {first})]:
                params = dict(archived=archived, modelProviders=[], limit=100,
                              sourceKinds=SOURCE_KINDS, sortKey='updated_at')
                normal = await c.request('thread/list', params)
                assert {r['id'] for r in normal['data']} == expected
                for ids in ([first, second, empty], [empty], [first], [second]):
                    batch = await c.request('thread/list', dict(params, includedThreadIds=ids))
                    assert {r['id'] for r in batch['data']} == expected.intersection(ids)

    n.call('archive', '--thread', first, '--request-id', 'batch-archive')
    asyncio.run(verify_batch())


def test_native_n6_archive_roundtrip(traced):
    n = traced
    tid = n.create('Archive me')['threadId']
    turn = _send(n, tid)
    for command, rid, archived in [('archive', 'a1', True), ('unarchive', 'u1', False)]:
        args = [command, '--thread', tid, '--request-id', rid]
        result = n.call(*args, external=True)
        assert result['archived'] is archived and result['threadId'] == tid
        assert result['actor'] == 'pytest' and result['external'] is True
        assert result['provider'] == 'fixture-b' and result['requestId'] == rid
        assert n.call(*args, external=True) == {**result, 'reusedReceipt': True}
        assert len(n.calls('thread/' + command)) == 1
        deadline = time.monotonic() + 5
        while True:
            visible = [[r['id'] for r in n.call('list', *flags)['threads']]
                       for flags in ([], ['--archived'])]
            if visible == ([[], [tid]] if archived else [[tid], []]):
                break
            assert time.monotonic() < deadline, (command, visible)
            time.sleep(.1)
    restored = n.call('read', '--thread', tid)['thread']
    assert restored['modelProvider'] == 'fixture-b' and restored['turns'][0]['id'] == turn
    assert len(n.mock.requests) == 1


def test_native_n7_compact_acceptance(traced):
    n = traced
    tid = n.create('Compact me', 'fixture-a')['threadId']
    _send(n, tid)

    def compactions():
        turns = n.call('read', '--thread', tid)['thread']['turns']
        return {(t['id'], i['id']): t['status'] for t in turns
                for i in t['items'] if i['type'] == 'contextCompaction'}

    before = compactions()
    args = ['compact', '--thread', tid, '--request-id', 'c1']
    result = n.call(*args, external=True)
    assert result['accepted'] is True and result['completion'] == 'unknown'
    assert 'turnId' not in result and 'status' not in result
    assert n.call(*args, external=True) == {**result, 'reusedReceipt': True}
    after = compactions()
    print('compact accepted, new items and turn status', {k: after[k] for k in after.keys() - before.keys()})
    busy = n.create('Busy', 'fixture-a')['threadId']
    n.call('send', '--thread', busy, '--message', 'SLOW_E1')
    n.call('compact', '--thread', busy, '--request-id', 'busy', expected=1)
    assert len(n.calls('thread/compact/start')) == 1


def test_native_n8_stdio_interop(traced):
    n = traced
    root = Path(__file__).resolve().parents[1]
    previous = root / 'v091' / 'src'
    if not previous.is_dir():
        # A detached test copy can include v091/src from git archive v0.9.1 src.
        bundle = n.root / 'previous.zip'
        subprocess.run(['git', 'archive', '--format=zip', '-o', str(bundle), 'v0.9.1', 'src'],
                       env=n.env, cwd=root, check=True)
        previous = bundle / 'src'
    n.env.update(V091_SRC=str(previous), HMUX_NODE_ID='A')
    Path(n.env['HMUX_CONFIG_FILE']).write_text(json.dumps({
        'nodes': {name: {'target': 'loopback', 'codexHome': str(n.home),
                         'stateDir': str(n.state), 'busDir': str(n.root / 'bus')}
                  for name in ('old', 'new')},
    }))
    tid = n.create('Interop', 'fixture-a')['threadId']
    turn = _send(n, tid)
    old = ['--node', 'old']
    new = ['--node', 'new']
    for args in (['models'], ['read', '--thread', tid, '--last'],
                 ['read', '--harness', 'pi', '--session', 's', '--last'],
                 *([op, '--thread', tid, '--request-id', op] for op in ('archive', 'unarchive', 'compact'))):
        assert n.call(*old, *args, expected=2)['errorType'] == 'UnsupportedRemoteCapability'
    assert [(r['op'], r['version']) for r in n.calls('rpc')] == [('ping', '0.9.1')] * 6
    assert n.call(*old, 'list', '--limit', '1')['threads'][0]['id'] == tid
    assert n.call(*old, 'read', '--thread', tid)['thread']['turns'][0]['id'] == turn
    n.call(*old, 'create', '--provider', 'fixture-a', '--cwd', str(n.root), '--service-tier', 'default')
    assert n.call(*new, 'read', '--thread', tid, '--last')['thread']['turns'][0]['id'] == turn
    n.call(*new, 'models')
    args = [*new, 'archive', '--thread', tid, '--request-id', 'interop']
    n.env['DROP_REPLY'] = 'archive'
    assert n.call(*args, external=True, expected=7)['status'] == 'delivery_unknown'
    del n.env['DROP_REPLY']
    result = n.call(*args, external=True)
    assert result['reusedReceipt'] is True and result['actor'] == 'pytest@A'
    writes = [r for r in n.calls('rpc') if r['op'] == 'archive']
    assert len(writes) == 2
    for r in writes:
        assert r['version'] == '0.10.0' and r['protoVersion'] == 1 and r['originNode'] == 'A'
        assert r['sender'] == 'pytest@A' and r['external'] is True and r['requestId'] == 'interop'
    assert len(n.calls('thread/archive')) == 1


if __name__ == '__main__' and sys.argv[1:2] == ['--trace-native']:
    del sys.argv[1]
    raise SystemExit(_traced_client())
