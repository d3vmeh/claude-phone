import os, tempfile, unittest

class PhonelibTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["CLAUDE_PLUGIN_DATA"] = self._tmp.name
        os.environ.pop("CLAUDE_PLUGIN_OPTION_BOT_TOKEN", None)
        self.addCleanup(self._tmp.cleanup)
