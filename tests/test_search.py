"""驗證標籤查詢與未指定標籤時的行為。"""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from llm.activity_query import QUERY_PROMPT, ActivityQuery
from shared.models import TAG_CATALOG


def test_query_accepts_catalog_tags():
    query = ActivityQuery(period="this_week", tags=["講座", "抽獎"])
    assert query.tags == ["講座", "抽獎"]


def test_query_drops_unknown_tags_instead_of_failing():
    # LLM 回了目錄外的標籤時，略過那個標籤，不讓整個查詢失敗
    query = ActivityQuery(period="this_week", tags=["講座", "自創標籤", "講座"])
    assert query.tags == ["講座"]


def test_query_normalizes_half_width_slash():
    query = ActivityQuery(period="this_week", tags=["AI/科技"])
    assert query.tags == ["AI／科技"]


def test_query_still_rejects_wrong_tag_types():
    with pytest.raises(ValidationError):
        ActivityQuery(period="this_week", tags="講座")


def test_prompt_includes_current_catalog():
    assert set(TAG_CATALOG).issubset(QUERY_PROMPT.splitlines())


@pytest.mark.parametrize(
    ("conditions", "expected"),
    [
        ({"tags": ["講座", "抽獎"]}, ["職涯分享", "國際交流", "創作體驗"]),
        ({"tags": ["講座"], "host": "管理學院"}, ["國際交流"]),
        ({}, ["職涯分享", "國際交流", "創作體驗", "迎新活動"]),
    ],
)
def test_search_events_filters_each_session(monkeypatch, conditions, expected):
    import search

    now = datetime(2026, 12, 2, tzinfo=UTC)
    events = [
        {"title": "職涯分享", "host": "文學院", "tags": ["講座", "抽獎"]},
        {"title": "國際交流", "host": "管理學院", "tags": ["講座"], "activity_id": "1"},
        {"title": "創作體驗", "host": "管理學院", "tags": ["抽獎"], "activity_id": "1"},
        {"title": "迎新活動"},
    ]

    def find_events(query_time, *, period):
        assert query_time == now
        assert period == "next_week"
        return events

    monkeypatch.setattr(search, "find_events_this_week", find_events)
    query = ActivityQuery(period="next_week", **conditions)
    assert [event["title"] for event in search.search_events(query, now)] == expected


def test_search_ranks_by_matched_tags_then_start_time(monkeypatch):
    """#43 的例子：查「有抽獎的職涯工作坊」，部分符合也列出，一個都不符合的不列。"""
    import search

    # find_events_this_week() 的結果已依開始時間排好；完全符合的 A 時間最晚，仍排第一
    events = [
        {"title": "D", "tags": ["運動"]},
        {"title": "只有抽獎", "tags": ["抽獎"]},
        {"title": "C", "tags": ["講座", "職涯", "抽獎"]},
        {"title": "B", "tags": ["工作坊", "職涯"]},
        {"title": "A", "tags": ["工作坊", "職涯", "抽獎"]},
    ]
    monkeypatch.setattr(search, "find_events_this_week", lambda *_, **__: events)
    query = ActivityQuery(period="this_week", tags=["抽獎", "職涯", "工作坊"])

    assert [e["title"] for e in search.search_events(query, NOW)] == ["A", "C", "B", "只有抽獎"]


def test_other_conditions_stay_required_when_tags_partially_match():
    from search import filter_events

    events = [
        {"title": "符合", "host": "文學院", "tags": ["講座"]},
        {"title": "單位不符", "host": "管理學院", "tags": ["講座", "抽獎"]},
    ]
    query = ActivityQuery(period="this_week", host="文學院", tags=["講座", "抽獎"])

    assert [e["title"] for e in filter_events(events, query)] == ["符合"]


def test_perk_tags_can_match_existing_perk_text():
    from search import count_matched_tags

    matching = {"title": "職涯分享", "tags": ["講座"], "perks": "提供便當及抽獎"}
    denied = {"title": "國際交流", "tags": ["講座", "抽獎"], "perks": "不提供抽獎"}
    untagged = {"title": "校園講座", "perks": "提供便當及抽獎"}

    assert [count_matched_tags(e, ["講座", "抽獎"]) for e in (matching, denied, untagged)] == [2, 1, 1]


@pytest.mark.parametrize(
    ("tag", "event", "expected"),
    [
        # 「無抽獎券」是在講憑證，不是沒有抽獎
        ("抽獎", {"tags": ["抽獎"], "perks": "現場抽獎，無抽獎券者可補領"}, True),
        ("抽獎", {"tags": ["抽獎"], "perks": "本場無抽獎"}, False),
        # 舊場次還沒貼「餐點」標籤，從福利文字的同義詞找
        ("餐點", {"perks": "前 50 名送便當"}, True),
        ("餐點", {"perks": "不提供便當"}, False),
        # 要自己付錢的餐點不算福利
        ("餐點", {"perks": "便當需自費 80 元"}, False),
        ("餐點", {"tags": ["餐點"]}, True),
        # #43：沒貼標籤的舊場次，用同義詞找贈品、證書、抽獎
        ("贈品", {"perks": "填問卷送小禮物"}, True),
        ("證書", {"perks": "全程參與發研習證明"}, True),
        ("抽獎", {"perks": "現場摸彩"}, True),
        ("贈品", {"perks": "提供便當"}, False),
        # 自費：直接寫標籤名稱、貼了標籤、隔一個逗號都不算福利
        ("餐點", {"perks": "餐點需自費"}, False),
        ("餐點", {"tags": ["餐點"], "perks": "自費午餐 80 元"}, False),
        ("餐點", {"perks": "現場供應便當，需自費 80 元"}, False),
        # 自費的是別的東西，不影響這個福利
        ("抽獎", {"perks": "便當需自費，現場抽獎"}, True),
        ("餐點", {"perks": "交通自理，提供便當"}, True),
        # 已發完、已取消
        ("餐點", {"tags": ["餐點"], "perks": "便當已發完"}, False),
        ("餐點", {"perks": "前 50 名送便當（已全數發完）"}, False),
        ("餐點", {"perks": "前 50 名送便當，發完為止"}, True),
        ("餐點", {"perks": "提供便當，贈品已發完"}, True),
        ("抽獎", {"tags": ["抽獎"], "perks": "本次取消抽獎"}, False),
        ("抽獎", {"perks": "抽獎活動已取消"}, False),
        ("餐點", {"perks": "取消報名請提前告知，現場送便當"}, True),
        # 貼了標籤，但說明用同義詞否定
        ("餐點", {"tags": ["餐點"], "perks": "不提供便當"}, False),
        ("餐點", {"tags": ["餐點"], "perks": "沒有提供便當"}, False),
        # 只否定其中一種說法，還有別的餐點
        ("餐點", {"perks": "提供餐盒，不提供餐券"}, True),
        # 否定詞和福利之間有修飾詞、並列、或同義詞互相重疊
        ("贈品", {"perks": "不提供小禮物"}, False),
        ("證書", {"perks": "不提供研習證明書"}, False),
        ("餐點", {"perks": "不提供便當、點心"}, False),
        ("餐點", {"perks": "不提供便當及點心"}, False),
        ("餐點", {"perks": "不提供餐盒但提供便當"}, True),
        ("抽獎", {"perks": "不提供便當但有抽獎"}, True),
        ("抽獎", {"perks": "抽獎已經取消"}, False),
        # 「無需付費」是免費；自費和福利中間可以隔金額
        ("餐點", {"perks": "便當無需付費"}, True),
        ("餐點", {"perks": "提供便當，不用另外付費"}, True),
        ("餐點", {"perks": "自費 80 元購買便當"}, False),
        ("餐點", {"perks": "交通自理 現場送便當"}, True),
        # 空格當斷句：前後兩句互不影響；數字旁的空格不斷句（上面的「自費 80 元購買便當」）
        ("餐點", {"tags": ["餐點"], "perks": "提供餐盒 住宿自理"}, True),
        ("贈品", {"tags": ["贈品"], "perks": "沒有名額限制 贈品送完為止"}, True),
        ("餐點", {"tags": ["餐點"], "perks": "現場備有便當 80 元 需自費"}, False),
        # 一處提供就算有；但同一種福利已發完就算沒有
        ("餐點", {"perks": "上午場提供便當，下午場不提供便當"}, True),
        ("餐點", {"perks": "前 50 名送便當，便當已發完"}, False),
        # 說明沒提到這個福利時，看標籤
        ("餐點", {"tags": ["餐點"], "perks": "現場抽獎"}, True),
    ],
)
def test_perk_tag_matching(tag, event, expected):
    from search import count_matched_tags

    assert count_matched_tags(event, [tag]) == int(expected)


# ---------------------------------------------------------------------
# #47 開放報名中與新上架
# ---------------------------------------------------------------------
NOW = datetime(2026, 12, 4, 4, 0, tzinfo=UTC)  # 台北 12/4 12:00


def open_event(**overrides):
    """報名中、還有名額、報名期間包含現在的場次。"""
    event = {
        "title": "開放報名",
        "registration_method": "portal",
        "registration_status": "open",
        "capacity": 50,
        "registered_count": 10,
        "registration_start": "2026-11-20T12:00:00+08:00",
        "registration_end": "2026-12-10T12:00:00+08:00",
    }
    event.update(overrides)
    return event


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (open_event(), True),
        (open_event(registration_status="closed"), False),
        (open_event(registration_status="full"), False),
        (open_event(registration_status="not_started"), False),
        # 狀態是爬蟲當時的值：名額已滿或截止時間已過，就算還寫 open 也不算
        (open_event(registered_count=50), False),
        (open_event(registration_end="2026-12-04T11:59:00+08:00"), False),
        (open_event(registration_start="2026-12-05T12:00:00+08:00"), False),
        # 免報名可以直接參加
        ({"title": "免報名", "registration_method": "none"}, True),
        # 爬蟲找不到報名按鈕時也標 none：明確截止或額滿的仍要排除
        ({"title": "免報名但已截止", "registration_method": "none", "registration_status": "closed"}, False),
        ({"title": "免報名但已額滿", "registration_method": "none", "capacity": 50, "registered_count": 50}, False),
        (
            {
                "title": "免報名但截止時間已過",
                "registration_method": "none",
                "registration_end": "2026-12-04T11:59:00+08:00",
            },
            False,
        ),
        # 沒有狀態時，要有明確的報名期間才算
        (open_event(registration_status=None), True),
        (open_event(registration_status=None, registration_end=None), False),
        ({"title": "資訊不足", "registration_method": "portal"}, False),
        # 沒有時區的時間當成台灣時間；壞掉的時間當成沒有
        (open_event(registration_end="2026-12-04T11:00:00"), False),
        (open_event(registration_end="明天截止"), True),
        # 名額未知不算額滿
        (open_event(capacity=None), True),
    ],
)
def test_is_registration_open(event, expected):
    from search import is_registration_open

    assert is_registration_open(event, NOW) is expected


@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        ("2026-12-03T09:00:00+08:00", True),
        ("2026-11-27T12:00:00+08:00", True),  # 剛好 7 天
        ("2026-11-27T11:59:00+08:00", False),  # 超過 7 天
        (None, False),
        ("壞掉的時間", False),
    ],
)
def test_is_newly_listed(created_at, expected):
    from search import is_newly_listed

    assert is_newly_listed({"created_at": created_at}, NOW) is expected


def test_filter_events_combines_registration_and_listing():
    from search import filter_events

    events = [
        open_event(title="新且開放", created_at="2026-12-02T10:00:00+08:00"),
        open_event(title="舊但開放", created_at="2026-11-01T10:00:00+08:00"),
        open_event(title="新但截止", created_at="2026-12-02T10:00:00+08:00", registration_status="closed"),
    ]

    def titles(**conditions):
        return [e["title"] for e in filter_events(events, ActivityQuery(period="upcoming", **conditions), NOW)]

    assert titles(registration_open=True) == ["新且開放", "舊但開放"]
    assert titles(newly_listed=True) == ["新且開放", "新但截止"]
    assert titles(registration_open=True, newly_listed=True) == ["新且開放"]
    assert titles() == ["新且開放", "舊但開放", "新但截止"]  # 沒指定就不限


def test_upcoming_queries_30_days_across_months_and_all_pages(monkeypatch):
    """接下來 30 天會跨月，每個月都要查；同一個月分頁時要接著讀完。"""
    from unittest.mock import Mock

    import search

    now = datetime(2026, 12, 20, 4, 0, tzinfo=UTC)  # 12/20～1/18

    def fake_query(**kwargs):
        condition = kwargs["KeyConditionExpression"].get_expression()
        month = condition["values"][0].get_expression()["values"][1]
        if month == "2026-12":
            if kwargs.get("ExclusiveStartKey") == {"k": 1}:
                return {"Items": [{"title": "十二月第二頁", "start_at": "2026-12-22T10:00:00+08:00"}]}
            return {
                "Items": [{"title": "十二月第一頁", "start_at": "2026-12-21T10:00:00+08:00"}],
                "LastEvaluatedKey": {"k": 1},
            }
        if month == "2027-01":
            return {"Items": [{"title": "一月", "start_at": "2027-01-18T10:00:00+08:00"}]}
        raise AssertionError(f"未預期的月份：{month}")

    table = Mock()
    table.query.side_effect = fake_query
    monkeypatch.setattr(search, "EVENTS_TABLE", "test-events")
    monkeypatch.setattr(search, "ONGOING_DAYS", 0)
    monkeypatch.setattr(search.boto3, "resource", lambda *_: Mock(Table=lambda name: table))

    events = search.find_events_this_week(now, period="upcoming")

    assert [e["title"] for e in events] == ["十二月第一頁", "十二月第二頁", "一月"]
    calls = table.query.call_args_list
    assert len(calls) == 3
    assert any(call.kwargs.get("ExclusiveStartKey") == {"k": 1} for call in calls)
    # 每個月份查詢的上界都應是第 30 天的最後一秒
    for call in calls:
        condition = call.kwargs["KeyConditionExpression"].get_expression()
        low, high = condition["values"][1].get_expression()["values"][1:]
        assert (low, high) == ("2026-12-20T00:00:00+08:00", "2027-01-18T23:59:59+08:00")


def test_multi_month_queries_run_in_parallel_and_propagate_errors(monkeypatch):
    """跨月查詢會並行執行，且任一月份查詢失敗時會如實往外拋出例外。"""
    import threading
    from unittest.mock import Mock

    import search

    now = datetime(2026, 12, 20, 4, 0, tzinfo=UTC)  # 跨 2026-12 與 2027-01 兩個月
    barrier = threading.Barrier(2, timeout=2.0)

    def concurrent_query(**kwargs):
        condition = kwargs["KeyConditionExpression"].get_expression()
        month = condition["values"][0].get_expression()["values"][1]
        # 兩個月份必須同時進場才能通過 barrier；若退回串行會逾時拋 BrokenBarrierError
        barrier.wait()
        if month == "2026-12":
            return {"Items": [{"title": "十二月活動", "start_at": "2026-12-21T10:00:00+08:00"}]}
        return {"Items": [{"title": "一月活動", "start_at": "2027-01-05T10:00:00+08:00"}]}

    table = Mock()
    table.query.side_effect = concurrent_query
    monkeypatch.setattr(search, "EVENTS_TABLE", "test-events")
    monkeypatch.setattr(search, "ONGOING_DAYS", 0)
    monkeypatch.setattr(search.boto3, "resource", lambda *_: Mock(Table=lambda name: table))

    events = search.find_events_this_week(now, period="upcoming")
    assert [e["title"] for e in events] == ["十二月活動", "一月活動"]

    # 其中一個月份失敗時，例外不得被吞掉
    def failing_query(**kwargs):
        condition = kwargs["KeyConditionExpression"].get_expression()
        month = condition["values"][0].get_expression()["values"][1]
        if month == "2027-01":
            raise RuntimeError("month query failed")
        return {"Items": []}

    table.query.side_effect = failing_query
    with pytest.raises(RuntimeError, match="month query failed"):
        search.find_events_this_week(now, period="upcoming")


def test_ongoing_events_are_listed_last_until_they_end(monkeypatch):
    """展期跨好幾個月的活動，開始後到結束前都查得到，但不排在這幾天才開始的活動前面。"""
    from moto import mock_aws

    import search
    from shared.seed import create_local_table

    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-east-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setattr(search, "EVENTS_TABLE", "events")
    now = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)  # 週三
    events = {
        "書展": ("2026-10-01T09:00:00+08:00", "2026-12-31T17:00:00+08:00"),
        "本週結束的展覽": ("2026-12-01T09:00:00+08:00", "2026-12-11T17:00:00+08:00"),
        "已結束的展覽": ("2026-12-01T09:00:00+08:00", "2026-12-08T17:00:00+08:00"),
        "沒寫結束時間的舊活動": ("2026-12-08T09:00:00+08:00", None),
        "明天的講座": ("2026-12-10T09:00:00+08:00", None),
        "下週的講座": ("2026-12-16T09:00:00+08:00", None),
    }
    with mock_aws():
        import boto3

        dynamodb = boto3.resource("dynamodb")
        create_local_table(dynamodb, "events")
        table = dynamodb.Table("events")
        for title, (start, end) in events.items():
            item = {"event_id": title, "title": title, "status": "published", "month": start[:7], "start_at": start}
            table.put_item(Item=item | ({"end_at": end} if end else {}))

        def titles(period):
            return [e["title"] for e in search.find_events_this_week(now, period=period)]

        assert titles("this_week") == ["明天的講座", "書展", "本週結束的展覽"]
        assert titles("next_week") == ["下週的講座", "書展"]
        assert titles("upcoming") == ["明天的講座", "下週的講座", "書展", "本週結束的展覽"]


@pytest.mark.parametrize(
    ("period", "soon", "ongoing_start"),
    [
        ("this_week", "2026-12-10", "2026-11-20"),
        ("upcoming", "2026-12-10", "2026-11-20"),
        ("next_week", "2026-12-15", "2026-12-11"),  # 這週五才開始、跨到下週：對「下週」來說也是進行中
    ],
)
def test_ongoing_events_stay_last_even_when_they_match_more_tags(monkeypatch, period, soon, ongoing_start):
    """LINE 只顯示前 8 個；進行中的活動符合再多標籤，也不能擠掉快開始的活動。"""
    from moto import mock_aws

    import search
    from shared.seed import create_local_table

    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-east-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setattr(search, "EVENTS_TABLE", "events")
    now = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)  # 週三
    end = "2026-12-31T17:00:00+08:00"
    events = [(f"展覽{n}", f"{ongoing_start}T09:00:00+08:00", ["講座", "抽獎"]) for n in range(8)]
    events += [
        ("進行中只符合一個", f"{ongoing_start}T08:00:00+08:00", ["講座"]),
        ("快開始只符合一個", f"{soon}T09:00:00+08:00", ["講座"]),
        ("快開始兩個都符合", f"{soon}T18:00:00+08:00", ["講座", "抽獎"]),
    ]
    with mock_aws():
        import boto3

        dynamodb = boto3.resource("dynamodb")
        create_local_table(dynamodb, "events")
        table = dynamodb.Table("events")
        for title, start, tags in events:
            table.put_item(
                Item={
                    "event_id": title,
                    "title": title,
                    "status": "published",
                    "month": start[:7],
                    "start_at": start,
                    "end_at": end,
                    "tags": tags,
                }
            )
        found = search.search_events(ActivityQuery(period=period, tags=["講座", "抽獎"]), now)

    titles = [e["title"] for e in found]
    assert titles[:2] == ["快開始兩個都符合", "快開始只符合一個"]
    assert set(titles[2:10]) == {f"展覽{n}" for n in range(8)}
    assert titles[10:] == ["進行中只符合一個"]
