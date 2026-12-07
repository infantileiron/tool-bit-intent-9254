"""断网可恢复的找课翻页。

学员开一次搜索时，命中课节的**顺序**被固化成一份快照（沿用上次找课的顺序）。
之后每次翻页都用无状态游标指向快照中的槽位，因此：

* 满班或撤课即时生效——取页时读取课节的最新状态，但课节仍占住自己的槽位，
  页边界不移动，后面的课节不会因为前面满班而提前出现；
* 翻页期间新上架、且排序更靠前的课节（例如排到甲之前的己）不会插进当前批次，
  它留到下一次重新搜索时才进入新快照；
* 重试同一次翻页使用同一个游标，返回同一批槽位，不重复推进。
"""

from dataclasses import dataclass, field

# 木件实操这一找课意图的标签；带该标签的课节才算学员想约的课。
WOOD_PRACTICE = "wood-practice"
_DEFAULT_PAGE_SIZE = 2
_MAX_PAGE_SIZE = 50


@dataclass(frozen=True)
class Course:
    """课节的可约状态。状态随教务操作即时变化，顺序不属于课节本身。"""

    id: str
    title: str
    tags: tuple = ()
    seats: int = 0
    withdrawn: bool = False

    @property
    def full(self):
        return (not self.withdrawn) and self.seats <= 0

    @property
    def bookable(self):
        return (not self.withdrawn) and self.seats > 0

    def matches(self, want):
        return not self.withdrawn and want in self.tags


@dataclass(frozen=True)
class Session:
    """一次找课的顺序快照。``ids`` 在会话生命周期内永不改变。"""

    session_id: str
    ids: tuple
    want: str
    page_size: int
    catalog_generation: int
    created_sequence: int
    _index: dict = field(compare=False)

    def slot_of(self, cursor):
        """把外部游标翻译成快照下标，并校验它属于本次找课。"""
        if type(cursor) is not int or cursor < 0 or cursor > len(self.ids):
            raise ValueError("游标不属于本次找课")
        return cursor


class Catalog:
    """可变课节目录。满班改余位、撤课、新开课都在这里即时生效。"""

    def __init__(self):
        self._courses = {}
        self._sequence = 0

    @property
    def sequence(self):
        """目录单调递增的版本号，新开课会推高它，便于识别可重新搜索的变化。"""
        return self._sequence

    def upsert(self, course):
        if not isinstance(course, Course) or not course.id:
            raise ValueError("课节无效")
        self._courses[course.id] = course
        self._sequence += 1
        return course

    def withdraw(self, course_id):
        current = self._courses.get(course_id)
        if current is None:
            raise ValueError("课节不存在")
        self.upsert(Course(current.id, current.title, current.tags, current.seats, True))

    def change_seats(self, course_id, seats):
        if type(seats) is not int or seats < 0:
            raise ValueError("余位须为非负整数")
        current = self._courses.get(course_id)
        if current is None:
            raise ValueError("课节不存在")
        self.upsert(Course(current.id, current.title, current.tags, seats, current.withdrawn))

    def get(self, course_id):
        return self._courses.get(course_id)

    def has_new_catalog_since(self, sequence):
        return self._sequence > sequence


def _page_size(value):
    if value is None:
        return _DEFAULT_PAGE_SIZE
    if type(value) is not int or not 1 <= value <= _MAX_PAGE_SIZE:
        raise ValueError(f"每页课节数须为 1 至 {_MAX_PAGE_SIZE} 的整数")
    return value


def begin_search(catalog, ordered_ids, want=WOOD_PRACTICE, page_size=None,
                 session_id="search", generation=1):
    """按给定找课顺序固化一份翻页快照。

    ``ordered_ids`` 是上次找课给出的命中顺序；快照只保存 id 顺序，
    不复制余位等易变状态。快照建立之后目录再怎么变化都不会改动 ``ids``。
    """
    if not isinstance(ordered_ids, (list, tuple)) or not ordered_ids:
        raise ValueError("找课结果不能为空")
    if any(not isinstance(cid, str) or not cid for cid in ordered_ids):
        raise ValueError("课节 id 须为非空字符串")
    if len(set(ordered_ids)) != len(ordered_ids):
        raise ValueError("找课结果存在重复课节")
    missing = [cid for cid in ordered_ids if catalog.get(cid) is None]
    if missing:
        raise ValueError(f"课节不在目录中: {missing[0]}")
    size = _page_size(page_size)
    return Session(
        session_id=session_id,
        ids=tuple(ordered_ids),
        want=want,
        page_size=size,
        catalog_generation=generation,
        created_sequence=catalog.sequence,
        _index={cid: pos for pos, cid in enumerate(ordered_ids)},
    )


def _entry(catalog, session, cid):
    course = catalog.get(cid)
    if course is None:
        # 快照里的课节被物理移除时按撤课处理：槽位保留、状态不可约。
        return {"id": cid, "status": "withdrawn", "bookable": False,
                "matches_want": False, "seats": 0}
    status = "withdrawn" if course.withdrawn else "full" if course.full else "open"
    return {"id": course.id, "title": course.title, "status": status,
            "seats": course.seats, "bookable": course.bookable,
            "matches_want": course.matches(session.want)}


def fetch_page(catalog, session, cursor=0):
    """读取游标之后的一页。重试同一个游标得到完全相同的槽位与下一页游标。"""
    start = session.slot_of(cursor)
    end = min(start + session.page_size, len(session.ids))
    entries = [_entry(catalog, session, cid) for cid in session.ids[start:end]]
    next_cursor = end
    return {
        "session": session.session_id,
        "page_size": session.page_size,
        "cursor": cursor,
        "entries": entries,
        # 游标后面是否还有快照槽位；满班和撤课不移除槽位，所以该判断与余位无关，
        # 学员不会因为一页里全是满班课就误以为后面没有课。
        "has_more": next_cursor < len(session.ids),
        "next_cursor": next_cursor,
        "remaining_slots": len(session.ids) - next_cursor,
        "catalog_changed": catalog.has_new_catalog_since(session.created_sequence),
    }


def bookable_matches(catalog, session):
    """当前仍可约、且满足学员找课意图的课节，按快照顺序返回。状态即时计算。"""
    return [cid for cid in session.ids
            if (course := catalog.get(cid)) is not None and course.bookable
            and course.matches(session.want)]


def first_bookable_match(catalog, session):
    """顺着找课顺序找到的第一个可约目标课节；没有则为 None。"""
    return next(iter(bookable_matches(catalog, session)), None)


def restart_search(catalog, ordered_ids, **kwargs):
    """重新发起一次找课。新上架的己只在这时才会进入新的顺序快照。"""
    kwargs.setdefault("want", WOOD_PRACTICE)
    return begin_search(catalog, ordered_ids, **kwargs)


def walk_all(catalog, session):
    """从首页一直翻到末页，模拟断网恢复后继续看的完整过程，仅供演示与测试。"""
    pages, cursor = [], 0
    while True:
        page = fetch_page(catalog, session, cursor)
        pages.append(page)
        if not page["has_more"]:
            return pages
        cursor = page["next_cursor"]
