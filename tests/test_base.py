from typing import get_args, get_origin

from slixmpp import JID
from slidge.util.test import SlidgeTest, typed_dict_consistency_tester

import slidge_whatsapp


class TestSlidgeWhatsapp(SlidgeTest):
    plugin = slidge_whatsapp

    def test_base(self):
        self.recv("<presence />")
        reply = self.next_sent()
        assert reply["type"] == "error"  # ty: ignore[not-subscriptable]


def test_preferences() -> None:
    typed_dict_consistency_tester(slidge_whatsapp)
