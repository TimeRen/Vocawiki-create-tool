"""「全部提交」要先把自己这一页编辑器里的正文写回 api（用户 2026-12-13 报的没提交上去）。"""

import unittest

from utils.ui.submit_panel import flush_current_page


class FlushCurrentPageTest(unittest.TestCase):
    def test_flushes_editor_text_into_the_api(self):
        class Editor:
            def toPlainText(self):
                return "改过的正文"

        class Api:
            def __init__(self):
                self.texts = {}

            def set_text(self, text):
                self.texts["now"] = text

        api = Api()
        self.assertTrue(flush_current_page(api, Editor(), 0))
        self.assertEqual(api.texts["now"], "改过的正文")

    def test_does_nothing_for_single_page_api(self):
        class Editor:
            def toPlainText(self):
                return "x"

        self.assertFalse(flush_current_page(object(), Editor(), 0))
