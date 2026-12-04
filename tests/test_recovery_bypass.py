import tempfile
import unittest
from unittest import mock

from runtime import unified_hook


class RecoveryBypassTests(unittest.TestCase):
    def test_shell_wrapper_including_nested_recovery_is_untouched(self):
        for command in ('terse expand abc --raw', 'cd /tmp && terse expand abc 1 50',
                        'bash -c "terse expand abc --raw"', 'python runtime/cli.py expand abc',
                        'python -m runtime.cli expand abc --raw',
                        'cd /tmp && terse search-archives needle',
                        'bash -c "cd /tmp && terse search-archives needle"',
                        '"C:\\Program Files\\terse.exe" expand abc',
                        'terse.ps1 expand abc 1 10'):
            with self.subTest(command=command):
                self.assertTrue(unified_hook._is_archive_recovery('Bash', {'command': command}))
                self.assertEqual(unified_hook._wrap_command_for_compression(command, {}), (None, False))

    def test_pre_hook_does_not_repair_explicit_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            with mock.patch.object(unified_hook.loop_guard, 'apply_form_repair', side_effect=AssertionError('rewritten')):
                for host in ('claude', 'codex'):
                    payload = {'session_id': 'recovery', 'tool_name': 'Bash',
                               'tool_input': {'command': 'python -m runtime.cli expand abc --raw'}}
                    self.assertIsNone(unified_hook.handle_pre_tool_use(host, payload, {'codex_form_repair': True}, {'TERSER_HOME': temp}))

    def test_post_hook_does_not_rewrite_recovery_output(self):
        raw = ('some output that may be recovered\n' * 1500)
        cases = [('Bash', {'command': 'bash -c "terse expand abc --raw"'}),
                 ('mcp__plugin_terser_terser-index__order', {'action': 'expand_sandbox', 'args': {'archive_id': 'abc'}})]
        with tempfile.TemporaryDirectory() as temp:
            env = {'TERSER_HOME': temp}
            for tool, args in cases:
                with self.subTest(tool=tool):
                    payload = {'session_id': 'recovery', 'tool_name': tool, 'tool_input': args, 'tool_response': raw}
                    with mock.patch.object(unified_hook.output_compressor, 'compress_output', side_effect=AssertionError('recompressed')):
                        result = unified_hook.handle_post_tool_use('claude', payload, {'archive_threshold_bytes': 1000}, env)
                    self.assertNotIn('updatedToolOutput', result.get('hookSpecificOutput', {}))
                    self.assertNotIn('updatedMCPToolOutput', result.get('hookSpecificOutput', {}))

    def test_mcp_refetch_guard_does_not_deny_expansion(self):
        payload = {'session_id': 'recovery', 'tool_name': 'mcp__plugin_terser_terser-index__order',
                   'tool_input': {'action': 'expand_sandbox', 'args': {'archive_id': 'abc'}}}
        with tempfile.TemporaryDirectory() as temp:
            with mock.patch.object(unified_hook.read_funnel, 'check_mcp_refetch', side_effect=AssertionError('deduplicated')):
                self.assertIsNone(unified_hook.handle_pre_tool_use('claude', payload, {}, {'TERSER_HOME': temp}))

