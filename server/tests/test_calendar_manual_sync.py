import json
from datetime import date
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base
from app.models import AuditLog, SysCalendar
from app.services.calendar_service import sync_upcoming_calendar_holidays


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def holiday_response(name="元旦"):
    return BytesIO(json.dumps({
        "code": 0, "holiday": {"01-01": {"holiday": True, "name": name}},
    }).encode())


@pytest.mark.parametrize("today,years", [
    (date(2026, 11, 10), [2026, 2027]),
    (date(2026, 12, 31), [2026, 2027]),
    (date(2027, 1, 1), [2027, 2028]),
])
def test_manual_sync_fetches_both_years_and_audits_operator(db, today, years):
    with patch("urllib.request.urlopen", side_effect=[holiday_response(), holiday_response()]) as fetch:
        result = sync_upcoming_calendar_holidays(db, "测试管理员", today)

    assert result["years"] == years
    assert [row["status"] for row in result["results"]] == ["success", "success"]
    assert [call.args[0].full_url for call in fetch.call_args_list] == [
        f"http://timor.tech/api/holiday/year/{year}/" for year in years
    ]
    for year in years:
        day = db.query(SysCalendar).filter(SysCalendar.date == date(year, 1, 1)).one()
        assert day.source == "sync"
        assert not day.is_working_day
    audits = db.query(AuditLog).all()
    assert [audit.detail["year"] for audit in audits] == years
    assert all(audit.user_name == "测试管理员" for audit in audits)


def test_manual_sync_refreshes_previously_synced_years(db):
    today = date(2026, 11, 10)
    with patch("urllib.request.urlopen", side_effect=[holiday_response(), holiday_response()]):
        sync_upcoming_calendar_holidays(db, "测试管理员", today)
    with patch("urllib.request.urlopen", side_effect=[holiday_response("修订假日"), holiday_response()]):
        sync_upcoming_calendar_holidays(db, "测试管理员", today)

    assert db.query(SysCalendar).filter(SysCalendar.date == date(2026, 1, 1)).one().holiday_name == "修订假日"
    assert db.query(AuditLog).count() == 4


@pytest.mark.parametrize("failed_response", [
    BytesIO(b'{"code":0,"holiday":{}}'),
    OSError("upstream unavailable"),
])
def test_next_year_failure_preserves_committed_current_year(db, failed_response):
    with patch("urllib.request.urlopen", side_effect=[holiday_response(), failed_response]):
        result = sync_upcoming_calendar_holidays(db, "测试管理员", date(2026, 11, 10))

    assert [row["status"] for row in result["results"]] == ["success", "failed"]
    assert "2027年同步失败" in result["detail"]
    with Session(db.bind) as saved:
        assert saved.query(SysCalendar).count() == 365
        assert saved.query(SysCalendar).filter(SysCalendar.date == date(2026, 1, 1)).one().source == "sync"
        assert saved.query(AuditLog).one().detail["year"] == 2026


def test_current_year_failure_still_syncs_next_year(db):
    with patch("urllib.request.urlopen", side_effect=[TimeoutError(), holiday_response()]):
        result = sync_upcoming_calendar_holidays(db, "测试管理员", date(2026, 11, 10))

    assert [row["status"] for row in result["results"]] == ["failed", "success"]
    with Session(db.bind) as saved:
        assert saved.query(SysCalendar).count() == 365
        assert saved.query(SysCalendar).filter(SysCalendar.date == date(2027, 1, 1)).one().source == "sync"
        assert saved.query(AuditLog).one().detail["year"] == 2027


def test_failed_year_rolls_back_its_pending_changes(db):
    invalid_response = BytesIO(b'{"code":0,"holiday":{"01-01":{"holiday":true},"invalid":{"holiday":true}}}')
    with patch("urllib.request.urlopen", side_effect=[holiday_response(), invalid_response]):
        result = sync_upcoming_calendar_holidays(db, "测试管理员", date(2026, 11, 10))

    assert [row["status"] for row in result["results"]] == ["success", "failed"]
    with Session(db.bind) as saved:
        assert saved.query(SysCalendar).count() == 365
        assert saved.query(SysCalendar).filter(SysCalendar.date >= date(2027, 1, 1)).count() == 0
        assert saved.query(AuditLog).one().detail["year"] == 2026


@pytest.mark.parametrize("failure,message", [
    (TimeoutError("timed out"), "节假日服务请求超时（10秒）"),
    (URLError(TimeoutError("timed out")), "节假日服务请求超时（10秒）"),
    (HTTPError("http://timor.tech/", 403, "Forbidden", {}, None), "节假日服务返回 HTTP 403"),
    (URLError("name resolution failed"), "无法连接节假日服务"),
    (BytesIO(b'<html>upstream error</html>'), "节假日服务返回的数据不是有效的 JSON"),
    (BytesIO(b'[]'), "节假日服务返回的数据格式无效"),
])
def test_upstream_failure_reports_specific_reason(db, caplog, failure, message):
    with patch("urllib.request.urlopen", side_effect=[failure, TimeoutError()]):
        result = sync_upcoming_calendar_holidays(db, "测试管理员", date(2026, 11, 10))

    assert result["results"][0] == {"year": 2026, "status": "failed", "detail": f"同步失败：{message}"}
    assert result["results"][1]["status"] == "failed"
    assert "http://timor.tech/api/holiday/year/2026/" in caplog.text
    assert db.query(SysCalendar).count() == 0
    assert db.query(AuditLog).count() == 0
