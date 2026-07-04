import io, json as _json, os, tempfile, unittest, urllib.parse

from lib import phonelib

class PhonelibTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["CLAUDE_PLUGIN_DATA"] = self._tmp.name
        os.environ.pop("CLAUDE_PLUGIN_OPTION_BOT_TOKEN", None)
        self.addCleanup(self._tmp.cleanup)
        # once-per-process diagnostics must not leak between tests
        for flag in ("_flock_warned", "_skew_warned", "_config_warned",
                     "_conflict_warned", "_stale_cmd_warned", "_fake_warned",
                     "_datadir_logged"):
            if hasattr(phonelib, flag):
                setattr(phonelib, flag, False)

class FakeUrlopen:
    """Scripted stand-in for urllib.request.urlopen. Records calls;
    pops responses per API method from self.script[method] (list)."""
    def __init__(self):
        self.calls = []          # list of (method, params-dict)
        self.timeouts = []       # HTTP timeout of each call, same order
        self.script = {}         # method -> list of result payloads (or Exception)
    def __call__(self, req, timeout=None):
        method = req.full_url.rsplit("/", 1)[-1]
        params = dict(urllib.parse.parse_qsl(req.data.decode())) if req.data else {}
        self.calls.append((method, params))
        self.timeouts.append(timeout)
        queue = self.script.get(method, [])
        result = queue.pop(0) if queue else []
        if isinstance(result, Exception):
            raise result
        body = _json.dumps({"ok": True, "result": result}).encode()
        return io.BytesIO(body)
