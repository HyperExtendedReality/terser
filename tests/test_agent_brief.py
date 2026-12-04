import unittest
from unittest import mock
from runtime import session_brief, unified_hook


class AgentBriefTests(unittest.TestCase):
    def test_session_brief_reuses_request_index_lookup_including_absence(self):
        cfg = {"microskills": "off", "repo_map": False, "repo_atlas": False,
               "project_factsheet": False, "continuity_restore": False,
               "workspace_snapshot": False, "memory": False}
        with mock.patch.object(session_brief, "workspace_index_summary") as lookup:
            brief, _ = session_brief.build_session_brief(
                "", host="claude", cfg=cfg, env={},
                index_summary={"repo": "sample", "symbols": 5},
            )
            self.assertIn("sample", brief)
            session_brief.build_session_brief("", host="claude", cfg=cfg, env={}, index_summary=None)
            lookup.assert_not_called()
            session_brief.build_session_brief("", host="claude", cfg=cfg, env={})
            lookup.assert_called_once()

    def test_specialized_agents(self):
        for kind in ('browser', 'image_generator'):
            self.assertEqual(unified_hook.handle_subagent_start('claude', {'agent_type': kind}, {}, {}), {})
        for kind in ('Explore', 'Plan'):
            result = unified_hook.handle_subagent_start('claude', {'agent_type': kind}, {}, {})
            self.assertIn('repository research', result['hookSpecificOutput']['additionalContext'])
        result = unified_hook.handle_subagent_start('claude', {'agent_type': 'custom'}, {}, {})
        self.assertIn('scope CLI output', result['hookSpecificOutput']['additionalContext'])
        self.assertEqual(unified_hook.handle_subagent_start('claude', {'agent_type': 'Explore'}, {'shadow': True}, {}), {})
