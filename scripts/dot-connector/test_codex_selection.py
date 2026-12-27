import unittest

from codex_selection import bind_digest, selected_config, selection


class CodexSelection(unittest.TestCase):
    def test_empty_and_partial(self):
        saved = {'executor': 'CODEX', 'variant': 'DEFAULT'}
        for args in ({}, {'model_id': 'other'}, {'reasoning_id': 'low'},
                     {'model_id': 'other', 'reasoning_id': 'medium'}):
            with self.subTest(args=args):
                self.assertEqual(selected_config(saved, selection(args)), {**saved, **args})
        self.assertEqual(selection(dict(model_id=None, reasoning_id=None)), {})

    def test_resume_and_switch(self):
        saved = dict(executor='CODEX', variant='REVIEW', model_id='old', reasoning_id='high',
                     permission_policy='SUPERVISED', routing={'mode': 'shadow', 'denied_models': ['blocked']})
        self.assertEqual(selected_config(saved, {}), saved)
        self.assertEqual(selected_config(saved, {'reasoning_id': 'low'}), dict(saved, reasoning_id='low'))
        changed = selected_config(saved, {'model_id': 'new'})
        self.assertNotIn('reasoning_id', changed)
        self.assertEqual(changed['permission_policy'], saved['permission_policy'])
        self.assertEqual(changed['routing'], saved['routing'])
        self.assertEqual(saved['reasoning_id'], 'high')
        self.assertEqual(selected_config(saved, dict(model_id='new', reasoning_id='low')),
                         dict(saved, model_id='new', reasoning_id='low'))

    def test_invalid_and_mismatched(self):
        for args in (dict(model_id=' '), dict(model_id='x'*101), dict(reasoning_id='wrong'),
                     dict(reasoning_id=False)):
            with self.assertRaises(ValueError):
                selection(args)
        with self.assertRaises(ValueError):
            selected_config({'executor': 'CLAUDE_CODE'}, dict(model_id='new'))

    def test_receipt_compatibility(self):
        self.assertEqual(bind_digest('legacy', {}), 'legacy')
        self.assertNotEqual(bind_digest('same', dict(model_id='one')), bind_digest('same', dict(model_id='two')))
