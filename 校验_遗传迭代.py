from pathlib import Path
import unittest

from genetics_helper import Genetics, hatch_height, egg_weight_g


class Inheritance(unittest.TestCase):
    def setUp(self):
        self.g = Genetics(Path(__file__).with_name("genetics_species.json"))

    def test_direction(self):
        for h, w, mate in [(92, 12.5, 100), (50, 1, 100), (49.999, 92, 0), (0, 0, 0)]:
            with self.subTest(height=h):
                r = self.g.parse_pair(f"迭代 治愈兔 {h}% {w}%")
                self.assertEqual((r["a"]["h"], r["a"]["w"]), (h, w))
                self.assertEqual((r["b"]["h"], r["b"]["w"]), (mate, mate))
        r = self.g.parse_pair("治愈兔 12% 火红尾")
        self.assertEqual((r["a"]["w"], r["b"]["h"], r["b"]["w"]), (12, 0, 0))

    def test_slots(self):
        for p, egg, hatch in [(0, 0, 0), (.1, 1, 2), (.92, 9, 23), (1, 9, 25)]:
            result = hatch_height(p, (.20, .29), (.57, .82))
            self.assertEqual((result["egg_slot"], result["hatch_slot"]), (egg, hatch))

    def test_weight_and_voice(self):
        self.assertEqual(egg_weight_g(.1, 100, 106), 101)
        self.assertEqual(self.g.voice(-100, -99)["child_db"], -99)
        self.assertEqual(self.g.voice_need(-100, "rough")["need_max"], -92)
        a = self.g.resolve("治愈兔")
        a.update(p_h=.92, p_w=.92)
        b = dict(a, p_h=1, p_w=1)
        r = self.g.pair(a, b)
        self.assertEqual((r["child_w_pct_lo"], r["child_w_pct_hi"]), (94, 98))
        self.assertEqual(r["full_rate"], 0)
        self.assertEqual(self.g.generations(a)["steps"][0]["w_pct"], 96)


if __name__ == "__main__":
    unittest.main()
