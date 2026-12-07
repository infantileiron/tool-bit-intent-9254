import unittest

from app.browse import (
    WOOD_PRACTICE,
    Catalog,
    Course,
    begin_search,
    bookable_matches,
    fetch_page,
    first_bookable_match,
    restart_search,
    walk_all,
)

# 甲、乙、丙、丁、戊：只有戊是木件实操课（学员只想约这一类）。
def initial_catalog():
    catalog = Catalog()
    catalog.upsert(Course("jia", "甲·数控观察课", tags=("observation",), seats=6))
    catalog.upsert(Course("yi", "乙·数控观察课", tags=("observation",), seats=4))
    catalog.upsert(Course("bing", "丙·夹具实操", tags=("fixture-practice",), seats=3))
    catalog.upsert(Course("ding", "丁·激光实操", tags=("laser-practice",), seats=2))
    catalog.upsert(Course("wu", "戊·木件实操", tags=(WOOD_PRACTICE,), seats=5))
    return catalog


ORDER = ("jia", "yi", "bing", "ding", "wu")


class BrowseStoryTests(unittest.TestCase):
    def setUp(self):
        self.catalog = initial_catalog()

    def test_two_per_page_follows_last_search_order(self):
        session = begin_search(self.catalog, ORDER, page_size=2)
        first = fetch_page(self.catalog, session, 0)
        self.assertEqual([e["id"] for e in first["entries"]], ["jia", "yi"])
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_cursor"], 2)

        second = fetch_page(self.catalog, session, first["next_cursor"])
        self.assertEqual([e["id"] for e in second["entries"]], ["bing", "ding"])
        self.assertTrue(second["has_more"])
        self.assertEqual(second["next_cursor"], 4)

        third = fetch_page(self.catalog, session, second["next_cursor"])
        self.assertEqual([e["id"] for e in third["entries"]], ["wu"])
        self.assertFalse(third["has_more"])
        self.assertEqual(third["remaining_slots"], 0)
        self.assertEqual(third["next_cursor"], 5)

    def test_outage_full_class_is_live_but_keeps_its_slot(self):
        session = begin_search(self.catalog, ORDER, page_size=2)
        first = fetch_page(self.catalog, session, 0)
        self.assertEqual(first["next_cursor"], 2)

        # 断网期间：丙满班，丁、戊仍可约。
        self.catalog.change_seats("bing", 0)

        second = fetch_page(self.catalog, session, first["next_cursor"])
        # 丙仍占住第 2 页第一个槽位，丁没有顶上来。
        self.assertEqual([e["id"] for e in second["entries"]], ["bing", "ding"])
        bing, ding = second["entries"]
        self.assertEqual(bing["status"], "full")
        self.assertFalse(bing["bookable"])
        self.assertEqual(ding["status"], "open")
        self.assertTrue(ding["bookable"])
        # 满班不移除槽位，所以后面还有课可看。
        self.assertTrue(second["has_more"])
        self.assertEqual(second["remaining_slots"], 1)

    def test_resume_reaches_wu_and_keeps_looking_past_full_page(self):
        session = begin_search(self.catalog, ORDER, page_size=2)
        self.catalog.change_seats("bing", 0)

        pages = walk_all(self.catalog, session)
        seen = [entry["id"] for page in pages for entry in page["entries"]]
        self.assertEqual(seen, list(ORDER))
        self.assertFalse(pages[-1]["has_more"])

        # 顺着原顺序，唯一可约的木件实操是戊——学员不会被导向观察课。
        self.assertEqual(bookable_matches(self.catalog, session), ["wu"])
        self.assertEqual(first_bookable_match(self.catalog, session), "wu")
        wu = next(e for page in pages for e in page["entries"] if e["id"] == "wu")
        self.assertEqual(wu["status"], "open")
        self.assertTrue(wu["matches_want"])
        self.assertTrue(wu["bookable"])

    def test_new_course_ji_does_not_enter_the_running_session(self):
        session = begin_search(self.catalog, ORDER, page_size=2)
        first = fetch_page(self.catalog, session, 0)

        # 新开的己（也是木件实操）排到了甲前面。
        self.catalog.upsert(Course("ji", "己·木件实操进阶", tags=(WOOD_PRACTICE,), seats=8))

        # 断网恢复后沿用旧快照：第 2 页仍是丙丁，全程没有己。
        second = fetch_page(self.catalog, session, first["next_cursor"])
        self.assertEqual([e["id"] for e in second["entries"]], ["bing", "ding"])
        seen = [entry["id"] for page in walk_all(self.catalog, session)
                for entry in page["entries"]]
        self.assertEqual(seen, list(ORDER))
        self.assertNotIn("ji", seen)
        self.assertTrue(fetch_page(self.catalog, session, 0)["catalog_changed"])

        # 己留到重新搜索时才出现，且按新顺序排在甲前。
        new_order = ("ji",) + ORDER
        restarted = restart_search(self.catalog, new_order, page_size=2,
                                   session_id="search-2")
        restarted_first = fetch_page(self.catalog, restarted, 0)
        self.assertEqual([e["id"] for e in restarted_first["entries"]], ["ji", "jia"])
        self.assertEqual(bookable_matches(self.catalog, restarted), ["ji", "wu"])

    def test_retrying_same_page_does_not_advance(self):
        session = begin_search(self.catalog, ORDER, page_size=2)
        first = fetch_page(self.catalog, session, 0)
        retried = fetch_page(self.catalog, session, 0)
        self.assertEqual(first, retried)
        self.assertEqual(retried["next_cursor"], 2)

        # 即使断网期间丙满班，重试第 2 页仍是同一批槽位，游标不重复推进。
        self.catalog.change_seats("bing", 0)
        second = fetch_page(self.catalog, session, 2)
        retried_second = fetch_page(self.catalog, session, 2)
        self.assertEqual([e["id"] for e in retried_second["entries"]], ["bing", "ding"])
        self.assertEqual(second["next_cursor"], retried_second["next_cursor"])

    def test_withdrawal_is_immediate_but_preserves_the_slot(self):
        session = begin_search(self.catalog, ORDER, page_size=2)
        self.catalog.withdraw("ding")
        page = fetch_page(self.catalog, session, 2)
        self.assertEqual([e["id"] for e in page["entries"]], ["bing", "ding"])
        self.assertEqual(page["entries"][1]["status"], "withdrawn")
        self.assertFalse(page["entries"][1]["bookable"])
        # 撤课同样不制造空页、不改变 has_more。
        self.assertTrue(page["has_more"])

    def test_seat_reopening_is_immediate_within_same_session(self):
        session = begin_search(self.catalog, ORDER, page_size=2)
        self.catalog.change_seats("wu", 0)
        self.assertEqual(bookable_matches(self.catalog, session), [])
        self.catalog.change_seats("wu", 3)
        self.assertEqual(first_bookable_match(self.catalog, session), "wu")

    def test_cursor_validation(self):
        session = begin_search(self.catalog, ORDER, page_size=2)
        for bad in (-1, 6, "2", 1.0, None):
            with self.assertRaises(ValueError):
                fetch_page(self.catalog, session, bad)

    def test_begin_search_validates_inputs(self):
        with self.assertRaises(ValueError):
            begin_search(self.catalog, (), page_size=2)
        with self.assertRaises(ValueError):
            begin_search(self.catalog, ("jia", "jia"), page_size=2)
        with self.assertRaises(ValueError):
            begin_search(self.catalog, ("jia", "ghost"), page_size=2)
        with self.assertRaises(ValueError):
            begin_search(self.catalog, ORDER, page_size=0)
        with self.assertRaises(ValueError):
            begin_search(self.catalog, ORDER, page_size=51)

    def test_full_final_page_still_reports_end_only_after_last_slot(self):
        # 戊也满班时，末页依旧要被翻到，而不是提前判定“后面没课”。
        self.catalog.change_seats("wu", 0)
        session = begin_search(self.catalog, ORDER, page_size=2)
        pages = walk_all(self.catalog, session)
        self.assertEqual(len(pages), 3)
        self.assertEqual([e["id"] for e in pages[-1]["entries"]], ["wu"])
        self.assertFalse(pages[-1]["has_more"])
        self.assertEqual(bookable_matches(self.catalog, session), [])


if __name__ == "__main__":
    unittest.main()
