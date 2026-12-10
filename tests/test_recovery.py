import contextlib
import datetime as dt
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import archive
import backfill
import build_viewer
import collect
from public_data import atomic_json

ROOT = Path(__file__).resolve().parents[1]


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'data').mkdir()
        self.enterContext(patch.object(collect, 'ROOT', str(self.root)))
        self.enterContext(patch.object(collect, 'DATA', str(self.root / 'data')))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def test_failed_reset_leaves_original_byte_identical(self):
        original = self.root / 'data' / '2610.json'
        original.write_text('{"unchanged":true}', encoding='utf-8')
        atomic_json(self.root / 'data' / 'optcodes.json', {'months':{}})
        api = Mock(); api.index_ohlc.return_value = {'2026-09-11':1090}
        with patch.object(collect, 'collect_range', side_effect=collect.CollectionIncomplete('missing')):
            with self.assertRaises(collect.CollectionIncomplete):
                backfill.run(api, '202610', {'PRODUCT':'test'}, dt.date(2026,9,11), dt.date(2026,9,11), True)
        self.assertEqual(original.read_text(encoding='utf-8'), '{"unchanged":true}')
        self.assertEqual(collect.DATA, str(self.root / 'data'))

    def test_public_build_does_not_open_or_embed_private_file(self):
        source = json.loads((ROOT / 'data' / '2507.json').read_text(encoding='utf-8'))
        atomic_json(self.root / 'data' / '2507.json', source)
        (self.root / 'data' / 'marks.json').write_text('INVALID PRIVATE JSON', encoding='utf-8')
        shutil.copyfile(ROOT / 'viewer_template.html', self.root / 'viewer_template.html')
        shutil.copytree(ROOT / 'assets', self.root / 'assets')
        with patch.object(build_viewer, 'ROOT', self.root):
            build_viewer.build(site_dir='_site')
        self.assertNotIn('INVALID PRIVATE JSON', (self.root / '_site' / 'index.html').read_text(encoding='utf-8'))
        self.assertFalse((self.root / '_site' / 'data' / 'marks.json').exists())
        self.assertFalse((self.root / '.private').exists())
        (self.root / '_site' / 'secret.txt').write_text('unlisted')
        with patch.object(build_viewer, 'ROOT', self.root), self.assertRaises(ValueError):
            build_viewer.build(site_dir='_site')

    def test_archive_is_public_even_with_private_marks_on_same_pc(self):
        doc = {'expiry':'2507','label':'test','strikes':[100],'dates':['2025-07-10'],
               'rows':[{'date':'2025-07-10','strike':100,'c':[1,2,1,2],'p':[1,2,1,2]}]}
        atomic_json(self.root / 'data' / '2507.json', doc)
        atomic_json(self.root / 'data' / 'marks.json', {'memos':{'2507|100|2025-07-10':['PRIVATE','']}})
        with patch.object(archive, 'ROOT', str(self.root)), patch.object(archive, 'DATA', str(self.root / 'data')), \
             patch.object(archive, 'ARCH', str(self.root / 'archive')), patch.object(sys, 'argv', ['archive']):
            self.assertEqual(archive.main(), 0)
        self.assertNotIn('PRIVATE', (self.root / 'archive' / '2507.json').read_text(encoding='utf-8'))
        from openpyxl import load_workbook
        book = load_workbook(self.root / 'archive' / '2507.xlsx')
        self.assertIsNone(book.active['J2'].value)
        book.close()

    def run_archive(self, contracts):
        doc = {'expiry':'2507','label':'test','strikes':[100],'dates':['2025-07-10'],
               'rows':[{'date':'2025-07-10','strike':100,'c':[5,5,5,5],'p':[1,2,1,2]}],
               'collection':{'2025-07-10':{'status':'incomplete','expected':{'100|c':{},'100|p':{}},
                                           'contracts':contracts}}}
        atomic_json(self.root / 'data' / '2507.json', doc)
        with patch.object(archive, 'ROOT', str(self.root)), patch.object(archive, 'DATA', str(self.root / 'data')), \
             patch.object(archive, 'ARCH', str(self.root / 'archive')), patch.object(sys, 'argv', ['archive']):
            self.assertEqual(archive.main(), 0)
        return self.root / 'archive' / '2507.json'

    def test_archive_seals_preserved_no_trade_conflict_as_needs_check(self):
        sealed = self.run_archive({'100|c':{'status':'invalid','error':collect.NO_TRADE_CONFLICT},
                                   '100|p':{'status':'ok'}})
        doc = json.loads(sealed.read_text(encoding='utf-8'))
        self.assertEqual(doc['rows'][0]['c'], [5,5,5,5])
        self.assertEqual(doc['collection']['2025-07-10']['contracts']['100|c']['status'], 'invalid')
        from openpyxl import load_workbook
        book = load_workbook(self.root / 'archive' / '2507.xlsx')
        sheet = book.active
        self.assertEqual([sheet.cell(2, col).fill.fgColor.rgb for col in (1, 4, 6)], ['FFD9D9D9', 'FFD9D9D9', '00000000'])
        book.close()

    def test_archive_sheet_shows_base_price_of_no_trade_side_in_gray_italic(self):
        doc = {'expiry':'2507','label':'test','strikes':[100],'dates':['2025-07-10'],
               'rows':[{'date':'2025-07-10','strike':100,'c':[None]*4,'p':[1,2,1,2]}],
               'collection':{'2025-07-10':{'status':'complete','contracts':{
                   '100|c':{'status':'no_trade','ref':7.5}, '100|p':{'status':'ok'}}}}}
        archive.write_xlsx(doc, {}, {}, self.root / 'base.xlsx')
        from openpyxl import load_workbook
        book = load_workbook(self.root / 'base.xlsx')
        sheet = book.active
        self.assertEqual([sheet.cell(2, col).value for col in (1, 2, 3, 4, 6, 9)], [7.5, 7.5, 7.5, 7.5, 1, 2])
        self.assertEqual([(bool(sheet.cell(2, col).font.i), sheet.cell(2, col).font.color.rgb) for col in (1, 4)],
                         [(True, 'FF8B8474')] * 2)
        self.assertFalse(sheet.cell(2, 6).font.i)
        book.close()

    def test_archive_still_refuses_other_gaps(self):
        for item in ({'status':'missing'}, {'status':'invalid','error':'시가·고가·저가·종가 관계 불일치'}):
            with self.subTest(item=item):
                sealed = self.run_archive({'100|c':item, '100|p':{'status':'ok'}})
                self.assertFalse(sealed.exists())


if __name__ == '__main__': unittest.main()
