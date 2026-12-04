import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from runtime.index_analysis import winnow_symbols

class WinnowFilters(unittest.TestCase):
    def setUp(self):
        self.ctx = SimpleNamespace(slug='x', symbols=[
            {'id':'a','name':'Alpha','kind':'function','file':'src/a.py','start_line':1,'end_line':2,'complexity':4},
            {'id':'b','name':'AlphaTest','kind':'class','file':'test/b.py','start_line':1,'end_line':2},
            {'id':'c','name':'AlphaOther','kind':'function','file':'src/c.py','start_line':1,'end_line':2},
        ], files=[], root='.')
    def call(self, filters, **kwargs):
        with patch('runtime.index_analysis._churn', return_value={}), patch('runtime.index_analysis._test_globs', return_value=[]), patch('runtime.index_analysis.index_graph._evidence', return_value=(set(), {})):
            return winnow_symbols(self.ctx, {'filters':filters, **kwargs})
    def test_conjunction_and_unknown(self):
        result = self.call([{'field':'kind','op':'eq','value':'FUNCTION'}, {'field':'path','op':'prefix','value':'src/'}, {'field':'complexity','op':'gte','value':3}])
        self.assertEqual([s['id'] for s in result['symbols']], ['a'])
        self.assertEqual(result['unknown_filter_values'], 1)
        self.assertIn('inferred', result['evidence'])
    def test_validation_and_truncation(self):
        self.assertIn('error', self.call([{'field':'kind','op':'gte','value':1}]))
        self.assertIn('error', self.call([{'field':[], 'op':'eq','value':'x'}]))
        result = self.call([{'field':'name','op':'contains','value':'alpha'}], limit=1)
        self.assertTrue(result['truncated'])
        self.assertEqual(result['matched_count'], 3)

    def test_ranking_is_stable_and_filters_only_subset_the_unfiltered_order(self):
        base = self.call([{'field': 'name', 'op': 'contains', 'value': 'alpha'}])
        again = self.call([{'field': 'name', 'op': 'contains', 'value': 'alpha'}])
        self.assertEqual([s['id'] for s in base['symbols']], [s['id'] for s in again['symbols']])
        narrowed = self.call([{'field': 'name', 'op': 'contains', 'value': 'alpha'},
                              {'field': 'kind', 'op': 'eq', 'value': 'function'}])
        order = {s['id']: i for i, s in enumerate(base['symbols'])}
        narrowed_ids = [s['id'] for s in narrowed['symbols']]
        self.assertTrue(set(narrowed_ids) < set(order))
        self.assertEqual(narrowed_ids, sorted(narrowed_ids, key=order.get))  # relative order preserved

    def test_churn_filter_uses_known_values_and_reports_unknown(self):
        with patch('runtime.index_analysis._churn', return_value={'src/a.py': 7}), patch('runtime.index_analysis._test_globs', return_value=[]), patch('runtime.index_analysis.index_graph._evidence', return_value=(set(), {})):
            result = winnow_symbols(self.ctx, {'filters': [{'field': 'churn', 'op': 'gte', 'value': 5}]})
        self.assertEqual([s['id'] for s in result['symbols']], ['a'])
        self.assertIn('unknown_filter_values', result)

    def test_direct_calls_report_provenance_and_unknown_absence(self):
        from runtime.index_graph import Edge
        edge = Edge('a', 'b', 'calls', 'src/a.py', 2, 'python-ast')
        with patch('runtime.index_analysis._churn', return_value={}), patch('runtime.index_analysis._test_globs', return_value=[]), patch('runtime.index_analysis.index_graph._evidence', return_value=({edge}, {})):
            result = winnow_symbols(self.ctx, {'filters':[{'field':'direct_call', 'op':'eq', 'value':'AlphaTest'}]})
        self.assertEqual([s['id'] for s in result['symbols']], ['a'])
        self.assertEqual(result['symbols'][0]['filter_evidence'][0]['line'], 2)
        self.assertEqual(result['unknown_filter_values'], 2)

    def test_decorator_metadata_and_missing(self):
        self.ctx.symbols[0]['decorators'] = ['cache']
        self.ctx.symbols[1]['decorators'] = []
        result = self.call([{'field':'decorator','op':'eq','value':'CACHE'}])
        self.assertEqual([s['id'] for s in result['symbols']], ['a'])
        self.assertEqual(result['unknown_filter_values'], 1)
        self.assertIn('error', self.call([{'field':'decorator','op':'gte','value':'cache'}]))
        self.assertEqual([s['id'] for s in self.call([{'field':'decorator','op':'contains','value':'ach'}])['symbols']], ['a'])

    def test_live_python_decorators_and_unresolved_expressions(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'a.py'
            source.write_text('@pkg.cache(maxsize=2)\ndef first(): pass\n\n@(factory()[0])\ndef dynamic(): pass\n\ndef plain(): pass\n', encoding='utf-8')
            self.ctx.root = tmp
            self.ctx.symbols = [
                {'id':'first','name':'first','file':'a.py','start_line':2},
                {'id':'dynamic','name':'dynamic','file':'a.py','start_line':5},
                {'id':'plain','name':'plain','file':'a.py','start_line':7},
                {'id':'stale','name':'changed','file':'a.py','start_line':2},
            ]
            result = self.call([{'field':'decorator','op':'eq','value':'pkg.cache'}])
            self.assertEqual([x['id'] for x in result['symbols']], ['first'])
            self.assertEqual(result['unknown_filter_values'], 2)
            self.assertEqual(result['symbols'][0]['filter_evidence'][0]['source'], 'live-python-ast')

    def test_live_annotation_scan_for_other_languages(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'A.java').write_text('@Service\n@Transactional(readOnly = true)\npublic class A {}\n\nclass B {}\n', encoding='utf-8')
            Path(tmp, 'm.rs').write_text('#[test]\nfn t() {}\n#[inline] fn u() {}\n', encoding='utf-8')
            self.ctx.root = tmp
            self.ctx.symbols = [
                {'id':'a','name':'A','file':'A.java','start_line':3},
                {'id':'b','name':'B','file':'A.java','start_line':5},
                {'id':'t','name':'t','file':'m.rs','start_line':2},
                {'id':'u','name':'u','file':'m.rs','start_line':3},
            ]
            result = self.call([{'field':'decorator','op':'eq','value':'Transactional'}])
            self.assertEqual([x['id'] for x in result['symbols']], ['a'])
            self.assertEqual(result['symbols'][0]['filter_evidence'][0]['source'], 'live-source-scan')
            result = self.call([{'field':'decorator','op':'eq','value':'test'}])
            self.assertEqual([x['id'] for x in result['symbols']], ['t'])
            # inline attribute on the declaration line makes absence unknown, not false
            self.assertGreaterEqual(result['unknown_filter_values'], 1)

    def test_live_decorator_read_cannot_escape_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.ctx.root = tmp
            self.ctx.symbols = [{'id':'a','name':'x','file':'../outside.py','start_line':1}]
            self.assertEqual(self.call([{'field':'decorator','op':'eq','value':'d'}])['unknown_filter_values'], 1)

    def test_live_decorator_scan_limit_is_explicit(self):
        self.ctx.symbols = [{'id':str(i),'name':'x','file':f'{i}.py','start_line':1} for i in range(33)]
        with patch('runtime.index_analysis._python_decorators', return_value={(1, 'x'): (['d'], True)}) as read:
            result = self.call([{'field':'decorator','op':'eq','value':'d'}], limit=100)
        self.assertEqual(read.call_count, 32)
        self.assertTrue(result['decorator_scan_limited'])
        self.assertEqual(result['unknown_filter_values'], 1)

if __name__ == '__main__': unittest.main()
