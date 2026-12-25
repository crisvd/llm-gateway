import unittest

from gateway import pii


def m(text):
    return pii.mask_messages([{"role": "user", "content": text}])


class Masking(unittest.TestCase):
    def test_rut_in_the_usual_formats(self):
        for rut in ["12.345.678-5", "12345678-5", "1.234.567-K", "12 345 678-5", "12.345.678 - 5", "9876543-k"]:
            r = m(f"cliente {rut} pide factura")
            self.assertEqual(r.messages[0]["content"], "cliente [RUT_1] pide factura", rut)
            self.assertEqual(r.mapping["[RUT_1]"], rut)

    def test_email(self):
        r = m("escribe a Juan.Perez+facturas@empresa.co.cl por favor")
        self.assertEqual(r.messages[0]["content"], "escribe a [EMAIL_1] por favor")

    def test_phone_formats(self):
        for ph in ["+56 9 1234 5678", "9 1234 5678", "912345678", "+56912345678", "(2) 2345 6789", "2 2345 6789", "41 234 5678"]:
            r = m(f"llamar al {ph} hoy")
            self.assertEqual(r.messages[0]["content"], "llamar al [PHONE_1] hoy", ph)

    def test_same_value_written_two_ways_is_one_placeholder(self):
        r = m("RUT 12.345.678-5 y de nuevo 12345678-5")
        self.assertEqual(r.messages[0]["content"], "RUT [RUT_1] y de nuevo [RUT_1]")
        self.assertEqual(r.counts, {"RUT": 1})

    def test_distinct_values_get_distinct_placeholders(self):
        r = m("a@x.cl b@y.cl 11.111.111-1")
        self.assertEqual(r.messages[0]["content"], "[EMAIL_1] [EMAIL_2] [RUT_1]")
        self.assertEqual(r.total, 3)

    def test_every_message_is_masked_not_only_the_last(self):
        r = pii.mask_messages([{"role": "system", "content": "soporte de 11.111.111-1"}, {"role": "user", "content": "yo soy 11.111.111-1"}])
        self.assertTrue(all("11.111.111" not in x["content"] for x in r.messages))

    def test_restore_only_replaces_placeholders_this_request_created(self):
        r = m("mi rut es 12.345.678-5")
        self.assertEqual(pii.restore("ok [RUT_1] y [RUT_2] y [EMAIL_1]", r.mapping), "ok 12.345.678-5 y [RUT_2] y [EMAIL_1]")

    def test_no_pii_leaves_text_untouched(self):
        r = m("¿Cuál es la capital de Chile?")
        self.assertEqual((r.messages[0]["content"], r.mapping, r.total), ("¿Cuál es la capital de Chile?", {}, 0))

    def test_innocent_text_is_not_masked(self):
        for text in ["el total es $1.234.567 pesos", "fecha 2026-12-25", "pedido ORD-20261225", "versión 3.11.4", "son 15 días hábiles",
                     "cuenta 1.5 millones"]:
            self.assertEqual(m(text).total, 0, text)

    def test_KNOWN_MISSES_are_documented_here(self):
        """What the patterns do NOT catch. If one of these starts passing, the README must change."""
        for text in ["rut 123456785 sin guion", "juan (at) example (dot) com", "me llamo María González Pérez", "vivo en Av. Apoquindo 4500"]:
            self.assertEqual(m(text).total, 0, text)

    def test_KNOWN_FALSE_POSITIVE_a_phone_shaped_number(self):
        self.assertEqual(m("código 912345678 del pedido").total, 1)     # looks like a mobile number, is an order code


if __name__ == "__main__":
    unittest.main()
