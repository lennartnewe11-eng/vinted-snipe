import os
import tempfile
import unittest

from vinted_snipe.feed import FeedEngine, login_cookie
from vinted_snipe.server import App
from vinted_snipe.store import Store


class LoginTest(unittest.TestCase):
    """Vinteds AGB verbieten automatisierte Abrufe: das Login-Cookie wird nur auf ausdrücklichen Wunsch
    gesendet, der Markt-Scanner sendet es nie."""

    def test_cookie_only_sent_when_switched_on(self):
        self.assertEqual(login_cookie({"cookie": "a=b"}), "")
        self.assertEqual(login_cookie({"cookie": "a=b", "use_login": False}), "")
        self.assertEqual(login_cookie({"cookie": " a=b ", "use_login": True}), "a=b")
        self.assertEqual(login_cookie({"use_login": True}), "")

    def test_radar_follows_the_switch(self):
        store = Store(":memory:")
        store.set_setting("feed_config", {"cookie": "a=b"})       # gespeichert, aber nicht eingeschaltet
        eng = FeedEngine(store, delay=0)
        self.assertEqual(eng.client.cookie, "")
        self.assertFalse(eng.client.login_active())
        eng.update_config({"use_login": True})
        self.assertEqual(eng.client.cookie, "a=b")
        eng.update_config({"use_login": False})
        self.assertEqual(eng.client.cookie, "")
        self.assertEqual(eng.config["cookie"], "a=b")              # bleibt gespeichert, bis du es entfernst

    def test_market_scanner_never_sends_the_login(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "vinted.db")
            Store(db).set_setting("feed_config", {"cookie": "a=b", "use_login": True})
            app = App(db, delay=0, start_feed=False)
            self.assertEqual(app.engine.client.cookie, "a=b")     # Radar: ausdrücklich eingeschaltet
            self.assertIsNot(app.market.client, app.engine.client)
            self.assertEqual(app.market.client.cookie, "")
            self.assertFalse(app.market.client.login_active())


if __name__ == "__main__":
    unittest.main()
