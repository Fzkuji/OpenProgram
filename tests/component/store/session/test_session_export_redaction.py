"""Shareable session exports redact labels and structured arguments."""
import json

import pytest

from openprogram.state.store import SessionStore
from openprogram.state.store.session.reading.export import export_session


@pytest.mark.parametrize('fmt', ['md', 'html'])
@pytest.mark.parametrize('field', ['title', 'tool_name', 'arguments', 'json_arguments', 'argument_key'])
def test_export_redacts_all_public_fields(tmp_path, fmt, field):
    secret = 'sk-SYNTHETIC_TEST_12345678' if field in {'title', 'tool_name', 'argument_key'} else 'SYNTHETIC_PASSWORD_123'
    store = SessionStore(tmp_path / 'sessions')
    try:
        store.create_session('export', 'main', title=secret if field == 'title' else 'Safe title')
        store.append_message('export', {'id': 'user', 'role': 'user', 'content': 'Safe content'})
        arguments = {'account': {'password': secret, 'label': 'safe-label'}}
        if field == 'argument_key':
            arguments = {secret: 'safe-label'}
        if field == 'json_arguments':
            arguments = json.dumps(arguments)
        store.append_message('export', {
            'id': 'tool', 'role': 'tool', 'content': 'Safe result', 'caller': 'user',
            'function': secret if field == 'tool_name' else 'safe_tool',
            'extra': {'tool_use': {'arguments': arguments if field in {'arguments', 'json_arguments', 'argument_key'} else {}}},
        })
        output = export_session('export', fmt, store=store)
        assert secret not in output
        assert '[secret removed]' in output
        assert 'Safe content' in output
        assert 'Safe result' in output
        if field in {'arguments', 'json_arguments', 'argument_key'}:
            assert 'safe-label' in output
        # Export only transforms its result; source data remains available.
        if field == 'title':
            assert store.get_session('export')['title'] == secret
    finally:
        store.close()


@pytest.mark.parametrize('fmt', ['md', 'html'])
@pytest.mark.parametrize('depth', [1100, 10000])
def test_export_omits_arguments_when_nesting_prevents_safe_redaction(tmp_path, fmt, depth):
    secret = 'SYNTHETIC_DEPTH_PASSWORD'
    arguments = '[' * depth + json.dumps({'password': secret}) + ']' * depth
    store = SessionStore(tmp_path / 'sessions')
    try:
        store.create_session('export', 'main')
        store.append_message('export', {'id': 'user', 'role': 'user', 'content': 'Safe content'})
        store.append_message('export', {
            'id': 'tool', 'role': 'tool', 'content': 'Safe result', 'caller': 'user',
            'function': 'safe_tool', 'extra': {'tool_use': {'arguments': arguments}},
        })
        output = export_session('export', fmt, store=store)
        assert secret not in output
        assert 'arguments omitted: nesting too deep' in output
        assert 'Safe content' in output
        assert 'Safe result' in output
    finally:
        store.close()


def test_export_leaves_a_secret_out_wherever_it_stands(tmp_path):
    """A tool result names the password; the reply repeats it with nothing beside it that says what it is."""
    password, token = 'kX83hHs73hsQz', 'ghp_' + 'q7Wm2Zx9Lr4Tn8Kd5Vb1' * 2
    store = SessionStore(tmp_path / 'sessions')
    try:
        store.create_session('export', 'main', title=f'About {password}')
        store.append_message('export', {'id': 'u', 'role': 'user', 'content': f'read .env, here is {token}'})
        store.append_message('export', {'id': 't', 'role': 'tool', 'content': f'DB_PASSWORD={password}', 'caller': 'u',
                                        'function': 'read', 'extra': {'tool_use': {'arguments': {'path': '.env'}}}})
        store.append_message('export', {'id': 'a', 'role': 'assistant', 'content': f'It is {password}.', 'predecessor': 'u'})
        for fmt in ('md', 'html'):
            output = export_session('export', fmt, store=store)
            assert password not in output and token not in output and '.env' in output
    finally:
        store.close()
