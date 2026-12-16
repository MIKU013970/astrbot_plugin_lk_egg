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
        for p, egg, hatch in [(0, 0, 0), (.1, 1, 2), (.92, 9, 25), (1, 9, 25)]:
            result = hatch_height(p, (.20, .29), (.57, .82))
            self.assertEqual((result["egg_slot"], result["hatch_slot"]), (egg, hatch))

    def test_egg_boundaries(self):
        for name, pct, mate, heights in [
            ("豆粒鹅", 40, 0, [.17, .15, .15]),
            ("豆粒鹅", 60, 100, [.25, .25]),
            ("加油海葵", 33.33, 0, [.37, .35, .35]),
            ("鲸羽", 33.33, 0, [.28, .26, .26]),
            ("伊雷龙", 22.22, 0, [.74, .72, .72]),
            ("锤头鹳", 10, 0, [1.11, 1.09]),
            ("呆呆铃", 28.57, 0, [.42, .40, .40]),
            ("星星眼", 12.5, 0, [.87, .85]),
        ]:
            with self.subTest(name=name, pct=pct):
                a = self.g.resolve(name)
                a.update(p_h=pct / 100, p_w=pct / 100)
                b = dict(a, p_h=mate / 100, p_w=mate / 100)
                first = self.g.pair(a, b)
                self.assertEqual(first["hatch_h"], heights[0])
                result = self.g.generations(a, "big" if mate else "small", mate, mate)
                self.assertEqual(result["gen"], len(heights))
                self.assertEqual([step["hatch_h"] for step in result["steps"]], heights)

    def test_missing_egg_and_strict_limits(self):
        self.assertEqual(hatch_height(.4, None, (.15, .25))["hatch_slot"], 4)
        a = self.g.resolve("加油海葵")
        b = dict(a, p_h=0, p_w=0)
        for pct, slot in [(33.329, 0), (33.33, 1), (33.334, 1)]:
            self.assertEqual(self.g.pair(dict(a, p_h=pct / 100), b)["egg_slot"], slot)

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
