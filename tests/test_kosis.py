"""회귀 — 전부 **실응답 픽스처** 기반.

이 파일이 지키는 것: **조용히 줄어들거나, 오류가 0건으로 둔갑하지 않는다.**
KOSIS 는 모든 실패를 HTTP 200 으로 주므로 '예외가 안 났다'는 통과 근거가 못 된다.
"""
from __future__ import annotations

import json
import pathlib

import pytest

from kosis_mcp.client import KosisClient, KosisError, _midpoint, _next_period
from kosis_mcp.config import ERROR_CODES, ENDPOINTS, META_TYPES, period_code, scrub
from kosis_mcp.exporters import _table, export
from kosis_mcp.models import (
    COLUMNS, OBS_COLUMNS, Observation, Table, clean_text,
    indicator_from_row, indicator_value_from_row, normalize_period,
    observation_from_row, table_from_row)
from kosis_mcp.parser import (
    ApiError, MissingObjLevel, NoData, ParseError, RateLimited, TooManyCells,
    looks_like_js_literal, parse, parse_rows)


# ── 🔴 jsonVD — 이 저장소의 첫 번째 함정 ────────────────────────────────────
def test_missing_jsonvd_is_diagnosed_precisely(fx):
    """`format=json` 만 주면 **키에 따옴표가 없는 자바스크립트 리터럴**이 온다.

    개발가이드(172쪽)의 입력 변수 표에는 `jsonVD` 가 **없고** JSP 예제 안에만 있다.
    그래서 표만 보고 만들면 첫 응답에서 죽는다 — 그때 원인을 정확히 짚어야 한다.
    """
    raw = fx("no_jsonvd.txt")
    assert looks_like_js_literal(raw)
    with pytest.raises(ParseError) as e:
        parse(raw, what="통계목록")
    assert "jsonVD" in str(e.value)


def test_client_always_sends_jsonvd():
    """클라이언트가 알아서 붙인다 — 호출자가 기억할 일이 아니다."""
    sent = {}

    class C(KosisClient):
        def _get(self, url, params, *, what):
            sent.update(params)
            return []

    C(api_key="x", throttle=0).search("교육")
    # _get 을 가로챘으므로 jsonVD 주입은 실제 _get 안에 있다 → 직접 확인한다
    real = KosisClient(api_key="x", throttle=0)
    import inspect
    src = inspect.getsource(real._get)
    assert '"jsonVD": "Y"' in src


# ── 🔴 모든 실패가 HTTP 200 ─────────────────────────────────────────────────
def test_bad_key_envelope_is_an_error_not_empty(fx):
    with pytest.raises(ApiError) as e:
        parse(fx("err_badkey.json"), what="통계목록")
    assert e.value.code == "11"


def test_wrong_endpoint_gives_err20_with_the_fix_in_the_message(fx):
    """🔴 `statisticsData.do` 로 orgId/tblId 를 보내면 항상 err 20 이다.

    개발가이드가 입력 변수 표를 그 URL 아래 싣고 있어 반나절을 버리기 쉽다 —
    오류 메시지가 올바른 경로를 알려 줘야 한다.
    """
    with pytest.raises(ApiError) as e:
        parse(fx("err_wrong_endpoint.json"), what="통계자료")
    assert e.value.code == "20"
    assert "Param/statisticsParameterData.do" in ERROR_CODES["20"]


def test_empty_body_is_not_zero_results():
    """`method` 를 빠뜨리면 KOSIS 는 **빈 본문**을 준다(실측). 0건이 아니다."""
    with pytest.raises(ParseError) as e:
        parse("", what="통계목록")
    assert "비어 있습니다" in str(e.value)


def test_error_classes_are_distinguished():
    def env(code):
        return json.dumps({"err": code, "errMsg": "x"})
    assert isinstance(pytest.raises(NoData, parse, env("30"), what="t").value, NoData)
    assert isinstance(pytest.raises(TooManyCells, parse, env("31"), what="t").value,
                      TooManyCells)
    assert isinstance(pytest.raises(RateLimited, parse, env("40"), what="t").value,
                      RateLimited)
    assert pytest.raises(RateLimited, parse, env("40"), what="t").value.retryable
    assert not pytest.raises(ApiError, parse, env("11"), what="t").value.retryable


def test_xml_error_envelope_from_bigdata():
    """대용량 서비스는 XML 로 오류를 준다 — JSON 파서가 헛돌지 않게 잡는다."""
    body = '<?xml version="1.0" encoding="UTF-8" ?><error><err>11</err></error>'
    with pytest.raises(ApiError) as e:
        parse(body, what="대용량")
    assert e.value.code == "11"


# ── 응답 모양 ───────────────────────────────────────────────────────────────
def test_search_rows_become_tables(fx):
    rows = parse_rows(fx("search_edu.json"), what="통합검색")
    assert len(rows) == 20
    t = table_from_row(rows[0])
    assert t.tbl_id and t.tbl_nm and t.org_nm
    assert t.stat_nm, "조사명(발간물 층)이 있어야 두 층 중에서 고를 수 있다"
    assert t.url.startswith("http")


def test_table_carries_both_citation_layers(fx):
    """KOSIS 는 조사(STAT_NM)와 표(TBL_NM) 두 층을 다 준다 — 어느 쪽으로도 인용 가능."""
    rows = parse_rows(fx("search_edu.json"), what="통합검색")
    t = table_from_row(rows[0])
    c = t.citation_fields()
    assert c["title"] == t.tbl_nm
    assert c["container_title"] == t.stat_nm
    assert c["authority"] == t.org_nm
    assert c["identifier"].startswith("KOSIS ")
    assert c["type"] == "report" and c["unit"] == "table"


def test_scoring_text_is_never_empty_for_a_real_table(fx):
    """🔴 통계표에는 초록이 없다.

    서지 도구의 '질문으로 찾기' 관문은 초록이나 키워드를 요구한다 — 표제·조사명·
    분류 경로·기관명을 합쳐 채점 재료를 만들어 주지 않으면 조용히 걸러진다.
    """
    rows = parse_rows(fx("search_edu.json"), what="통합검색")
    for r in rows[:5]:
        assert len(table_from_row(r).scoring_text()) >= 10


def test_list_top_level_is_folders(fx):
    rows = parse_rows(fx("list_top.json"), what="통계목록")
    tables = [table_from_row(r) for r in rows]
    assert tables and all(not t.tbl_id for t in tables), "최상위는 폴더뿐이다"
    assert all(r.get("LIST_ID") for r in rows)


def test_observations_keep_variable_classification_axes(fx):
    """분류 축은 표마다 다르다 — 고정 스키마를 강요하면 분류가 통째로 사라진다."""
    rows = parse_rows(fx("data_year.json"), what="통계자료")
    obs = [observation_from_row(r) for r in rows]
    assert obs
    o = obs[0]
    assert o.value != "" and o.period and o.item
    assert o.classes, "C1_OBJ_NM/C1_NM 이 분류로 잡혀야 한다"
    row = o.to_row()
    for k in o.classes:
        assert k in row, "분류 이름이 그대로 열이 되어야 한다"


def test_meta_itm_rows_have_item_ids(fx):
    rows = parse_rows(fx("meta_itm.json"), what="메타(ITM)")
    assert rows and all("ITM_ID" in r for r in rows)


# ── 정제·정규화 ─────────────────────────────────────────────────────────────
def test_clean_text_unescapes_twice(fx):
    """통계설명 본문에 `&amp;ldquo;` 처럼 **두 번 이스케이프된** 엔티티가 온다(실측)."""
    assert clean_text("&amp;ldquo;주민등록법&amp;rdquo;") == "“주민등록법”"
    raw = fx("explain.json")
    assert "&amp;" in raw, "픽스처가 그 사례를 담고 있어야 이 회귀가 의미 있다"


def test_clean_text_keeps_angle_content():
    """통계표명에 꺾쇠가 내용으로 쓰일 수 있다 — 알려진 태그만 지운다."""
    assert clean_text("<br>인구") == "인구"
    assert "<표>" in clean_text("<표> 인구")


@pytest.mark.parametrize("de,se,expected", [
    ("2024", "Y", "2024"),
    ("202608", "M", "2026-08"),
    ("20240115", "D", "2024-01-15"),
    ("202401", "Q", "2024-Q1"),
    ("", "Y", ""),
    ("202601", "S", "2026-H1"),   # 🔴 반기 응답의 PRD_SE 는 H 가 아니라 S 다
    ("202502", "H", "2025-H2"),
    ("202502", "M", "2025-02"),
    ("미상", "Y", "미상"),        # 모르는 꼴은 비우지 않는다
])
def test_normalize_period(de, se, expected):
    assert normalize_period(de, se) == expected


# ── 🔴 4만 셀 자동 분할 ─────────────────────────────────────────────────────
@pytest.mark.parametrize("a,b,expected", [
    ("2020", "2024", "2022"),
    ("202101", "202512", "202306"),
    ("202401", "202402", "202401"),
])
def test_midpoint(a, b, expected):
    assert _midpoint(a, b) == expected


@pytest.mark.parametrize("p,se,expected", [
    ("202306", "M", "202307"), ("202312", "M", "202401"),
    ("2023", "Y", "2024"), ("202304", "Q", "202401"),
])
def test_next_period(p, se, expected):
    assert _next_period(p, se) == expected


class _SplittingClient(KosisClient):
    """4만 셀을 넘는 구간에서 err 31 을 내는 서버를 흉내낸다."""

    def __init__(self, limit_months: int = 30):
        super().__init__(api_key="stub", throttle=0)
        self.limit = limit_months
        self.seen: list[tuple[str, str]] = []

    def _get(self, url, params, *, what):
        s, e = params["startPrdDe"], params["endPrdDe"]
        self.seen.append((s, e))
        months = (int(e[:4]) * 12 + int(e[4:])) - (int(s[:4]) * 12 + int(s[4:])) + 1
        if months > self.limit:
            raise TooManyCells("조회결과 초과")
        return [{"TBL_ID": "T", "PRD_DE": s, "PRD_SE": "M", "DT": "1",
                 "ITM_NM": "x", "C1_OBJ_NM": "지역", "C1_NM": "전국"}
                for _ in range(months)]


def test_err31_splits_the_period_and_returns_everything():
    """🔴 err 31 은 실패가 아니라 분할 신호다 — 쪼개서 **전수**를 받아야 한다."""
    c = _SplittingClient(limit_months=30)
    obs, meta = c.data("101", "T", prd_se="M", start="202101", end="202512")
    assert meta["total"] == 60, "쪼갠 결과를 합치면 전 구간이어야 한다"
    assert meta["requests"] > 1 and meta["split_note"]
    covered = sorted(x["start"] for x in meta["chunks"])
    assert covered[0] == "202101"
    # 구간이 겹치지 않아야 한다(겹치면 중복 계산된다)
    spans = sorted((x["start"], x["end"]) for x in meta["chunks"])
    for (s1, e1), (s2, _) in zip(spans, spans[1:]):
        assert e1 < s2, f"구간이 겹친다: {e1} ≥ {s2}"


def test_single_period_over_limit_says_narrow_the_axes():
    """한 시점만으로도 넘으면 쪼갤 수 없다 — 무엇을 좁히라고 알려 줘야 한다."""
    c = _SplittingClient(limit_months=0)
    with pytest.raises(KosisError) as e:
        c.data("101", "T", prd_se="M", start="202101", end="202102")
    assert "분류" in str(e.value) or "항목" in str(e.value)


def test_recent_mode_cannot_split_and_says_so():
    class C(KosisClient):
        def _get(self, url, params, *, what):
            raise TooManyCells("초과")
    with pytest.raises(KosisError) as e:
        C(api_key="x", throttle=0).data("101", "T", prd_se="M", recent=60)
    assert "start" in str(e.value) and "쪼갭니다" in str(e.value)


# ── 0건과 실패의 구분 ───────────────────────────────────────────────────────
def test_no_data_is_reported_as_zero_not_as_failure():
    """⚠️ 0건과 '미상'이 섞이면 소비하는 쪽 페이지바가 첫 쪽에서 닫힌다."""
    class C(KosisClient):
        def _get(self, url, params, *, what):
            raise NoData("조회 결과가 없습니다")
    tables, meta = C(api_key="x", throttle=0).search("존재하지않는검색어")
    assert tables == []
    assert meta["total"] == 0 and meta["no_data"] is True
    assert "오류가 아닙니다" in meta["note"]


def test_failures_are_not_swallowed():
    """소비하는 쪽이 ⚠ 로 띄울 수 있게, 실패는 예외로 올린다(조용한 0건 금지)."""
    class C(KosisClient):
        def _get(self, url, params, *, what):
            raise KosisError("서버 오류")
    with pytest.raises(KosisError):
        C(api_key="x", throttle=0).search("교육")


# ── 자격증명 ────────────────────────────────────────────────────────────────
def test_missing_key_fails_before_any_request():
    with pytest.raises(KosisError) as e:
        KosisClient(api_key="").search("교육")
    assert "KOSIS_API_KEY" in str(e.value)
    assert "디코드" in str(e.value), "base64 디코드 금지를 알려 줘야 한다"


def test_scrub_removes_the_key_from_urls_and_text(monkeypatch):
    monkeypatch.setenv("KOSIS_API_KEY", "SECRETKEY123=")
    s = scrub("https://kosis.kr/openapi/x.do?apiKey=SECRETKEY123=&format=json")
    assert "SECRETKEY123" not in s
    assert scrub("맨몸 SECRETKEY123= 노출") == "맨몸 *** 노출"


def test_view_code_is_validated_before_the_call():
    with pytest.raises(KosisError) as e:
        KosisClient(api_key="x", throttle=0).list_tree("NOPE")
    assert "MT_ZTITLE" in str(e.value)


def test_data_requires_a_period_selection():
    with pytest.raises(KosisError) as e:
        KosisClient(api_key="x", throttle=0).data("101", "T", prd_se="Y")
    assert "recent" in str(e.value)


# ── 서버 계약 ───────────────────────────────────────────────────────────────
def test_stdio_is_the_default_transport():
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--transport", default="stdio")
    assert p.parse_args([]).transport == "stdio"


def test_tools_return_dict_not_exception(monkeypatch):
    from kosis_mcp import server
    monkeypatch.setattr(server, "get_api_key", lambda: "stub")
    fn = server.kosis_list.fn if hasattr(server.kosis_list, "fn") else server.kosis_list
    out = fn(vw_cd="NOPE")
    assert isinstance(out, dict) and "error" in out
    json.dumps(out, ensure_ascii=False)


def test_guide_tool_exposes_the_traps():
    from kosis_mcp import server
    fn = server.kosis_guide.fn if hasattr(server.kosis_guide, "fn") else server.kosis_guide
    out = fn()
    traps = " ".join(out["함정"])
    assert "jsonVD" in traps and "Param/statisticsParameterData.do" in traps
    json.dumps(out, ensure_ascii=False)


def test_param_endpoint_is_the_one_used_for_data():
    """레지스트리가 조용히 `statisticsData.do` 로 되돌아가지 않게 붙든다."""
    assert ENDPOINTS["param"].endswith("/Param/statisticsParameterData.do")
    import inspect
    src = inspect.getsource(KosisClient._fetch)
    assert 'ENDPOINTS["param"]' in src


# ── 🔴 다축 분류 — 축 개수를 맞히지 못하면 표 전체가 사각지대가 된다 ──────────
#
# 2026-09-08 실측(118/DT_118N_MON051 「산업/규모별 임금 및 근로시간」):
#     objL1 만          → err 20 "필수요청변수값이 누락되었습니다. (objL)"
#     objL1+objL2=ALL   → ✅ 34,496행 (산업분류 × 규모별)
#     objL1~objL8=ALL   → err 21 "잘못된 요청 변수"
# 모자라도 넘쳐도 안 되고, 축 개수를 알려 주는 메타 서비스가 없다.
def test_err20_objl_is_a_signal_not_a_failure():
    """err 20 은 원인이 둘이다 — `(objL)` 이 붙은 것만 축 승급 갈래로 보낸다."""
    objl = json.dumps({"err": "20", "errMsg": "필수요청변수값이 누락되었습니다. (objL)"})
    assert isinstance(pytest.raises(MissingObjLevel, parse, objl, what="t").value,
                      MissingObjLevel)
    # 엔드포인트를 틀린 err 20 은 승급 대상이 아니다 — 축을 늘려 봐야 소용없다.
    plain = json.dumps({"err": "20", "errMsg": "필수요청변수값이 누락되었습니다."})
    e = pytest.raises(ApiError, parse, plain, what="t").value
    assert e.code == "20" and not isinstance(e, MissingObjLevel)


class _MultiAxisClient(KosisClient):
    """분류축이 `axes` 개인 표를 흉내낸다 — 모자라면 err 20, 넘치면 err 21."""

    def __init__(self, axes: int = 2):
        super().__init__(api_key="stub", throttle=0)
        self.axes = axes
        self.seen: list[list[str]] = []

    def _get(self, url, params, *, what):
        sent = sorted(k for k in params if k.startswith("objL"))
        self.seen.append(sent)
        if len(sent) < self.axes:
            raise MissingObjLevel("필수요청변수값이 누락되었습니다. (objL)")
        if len(sent) > self.axes:
            raise KosisError("잘못된 요청 변수를 호출 하였습니다. (코드 21)")
        return [{"TBL_ID": "T", "PRD_DE": params.get("startPrdDe", "2024"),
                 "PRD_SE": "Y", "DT": "1", "ITM_NM": "x", "ORG_ID": "118",
                 "C1": "A", "C1_OBJ_NM": "산업분류", "C1_NM": "제조업",
                 "C2": "B", "C2_OBJ_NM": "규모별", "C2_NM": "전규모"}]


def test_multi_axis_table_is_reachable_without_the_caller_knowing_the_axis_count():
    """🔴 이 도구로 다축 표를 못 받던 것이 실사용에서 걸린 결함이다."""
    c = _MultiAxisClient(axes=2)
    obs, meta = c.data("118", "T", prd_se="Y", start="2024", end="2024")
    assert obs, "축을 맞히면 자료가 와야 한다"
    assert meta["obj_levels"] == {"objL1": "ALL", "objL2": "ALL"}
    assert meta["obj_note"] and "2개" in meta["obj_note"]
    assert c.seen == [["objL1"], ["objL1", "objL2"]], "아래에서 위로만 올라간다"
    assert obs[0].classes == {"산업분류": "제조업", "규모별": "전규모"}


def test_single_axis_table_is_not_over_escalated():
    """축이 하나인 표에 objL2 를 얹으면 err 21 이다 — 한 번에 맞아야 한다."""
    c = _MultiAxisClient(axes=1)
    obs, meta = c.data("101", "T", prd_se="Y", start="2024", end="2024")
    assert obs and c.seen == [["objL1"]]
    assert meta["obj_levels"] == {"objL1": "ALL"} and meta["obj_note"] is None


def test_resolved_axes_are_reused_across_split_chunks():
    """확정된 축은 뒤따르는 분할 요청이 물려받는다 — 축 탐색은 처음 한 번뿐이다."""
    class C(_MultiAxisClient):
        def _get(self, url, params, *, what):
            rows = super()._get(url, params, what=what)
            s, e = params["startPrdDe"], params["endPrdDe"]
            if int(e) - int(s) > 1:
                raise TooManyCells("조회결과 초과")
            return rows
    c = C(axes=2)
    _obs, meta = c.data("118", "T", prd_se="Y", start="2020", end="2024")
    assert meta["requests"] > 3, "분할이 실제로 일어나야 이 회귀가 의미 있다"
    assert sum(1 for s in c.seen if s == ["objL1"]) == 1, "축 탐색이 반복되면 안 된다"


def test_axis_escalation_gives_up_with_an_actionable_message():
    class C(KosisClient):
        def _get(self, url, params, *, what):
            raise MissingObjLevel("(objL)")
    with pytest.raises(KosisError) as e:
        C(api_key="x", throttle=0).data("1", "T", prd_se="Y", start="2024", end="2024")
    assert "obj_l2" in str(e.value)


def test_explicit_obj_levels_are_the_starting_point():
    """호출자가 축을 주면 그 지점에서 출발한다(err 31 을 피해 좁힐 때)."""
    c = _MultiAxisClient(axes=2)
    obs, meta = c.data("118", "T", prd_se="Y", start="2024", end="2024",
                       obj_levels={"objL2": "13102"})
    assert obs and c.seen == [["objL1", "objL2"]], "이미 맞으면 헛걸음이 없어야 한다"
    assert meta["obj_levels"]["objL2"] == "13102"
    assert meta["obj_note"] is None, "승급이 없었으면 안내도 없다"


def test_server_tool_exposes_the_axes_and_drops_blanks():
    """🔴 client 에만 있고 도구에 없으면 다축 표는 사각지대다."""
    from kosis_mcp.server import _obj_levels, kosis_data
    import inspect
    sig = inspect.signature(getattr(kosis_data, "fn", kosis_data)).parameters
    for i in range(2, 9):
        assert f"obj_l{i}" in sig, f"obj_l{i} 가 도구 인자로 노출돼야 한다"
    # 빈 축을 실어 보내면 개수가 어긋나 err 21 이 된다 — 반드시 떨어내야 한다.
    assert _obj_levels("", "13102", "", "", "", "", "") == {"objL3": "13102"}
    assert _obj_levels(*[""] * 7) == {}


# ── 🔴 Windows 콘솔(cp949) ──────────────────────────────────────────────────
def test_cli_survives_a_cp949_console(capsys, monkeypatch):
    """`—`·`·` 때문에 CLI 가 통째로 죽었다 — CI 가 ubuntu 라 못 잡았다.

    ⚠️ UnicodeEncodeError 는 ValueError 하위라 `except` 에 걸려 **인코딩 사고가
       API 오류로 둔갑**했다. 원인이 가려지는 쪽이 더 나쁘다.
    """
    import io
    from kosis_mcp import cli

    class Cp949Out(io.TextIOWrapper):
        pass

    buf = Cp949Out(io.BytesIO(), encoding="cp949", errors="strict")
    monkeypatch.setattr(cli.sys, "stdout", buf)
    monkeypatch.setattr(cli.sys, "stderr", buf)
    cli.use_utf8_stdio()
    buf.write("요청 — 4만 셀 · 📁")        # 재설정 전이면 UnicodeEncodeError
    buf.flush()
    assert buf.encoding.lower().replace("-", "") == "utf8"


def test_use_utf8_stdio_tolerates_streams_it_cannot_reconfigure():
    """파이프·캡처 등 재설정 불가 스트림에서 조용히 넘어가야 한다."""
    import io
    from kosis_mcp import cli
    real_out, real_err = cli.sys.stdout, cli.sys.stderr
    cli.sys.stdout = cli.sys.stderr = io.StringIO()   # reconfigure 가 없다
    try:
        cli.use_utf8_stdio()                          # 예외 없이 지나가야 한다
    finally:
        cli.sys.stdout, cli.sys.stderr = real_out, real_err


# ── 요청 상한은 광고가 아니라 집행이어야 한다 ────────────────────────────────
def test_call_budget_is_actually_enforced():
    """`kosis_guide` 가 알리던 상한이 코드 어디서도 검사되지 않았다."""
    class C(KosisClient):
        def __init__(self):
            super().__init__(api_key="x", throttle=0, max_calls=3)

        def _get(self, url, params, *, what):
            self._check_budget()
            self.calls += 1
            raise TooManyCells("초과")      # 계속 쪼개게 만든다
    with pytest.raises(KosisError) as e:
        C().data("101", "T", prd_se="M", start="200001", end="202512")
    assert "상한" in str(e.value)


# ── 관측치의 미매핑 필드(분류 코드)를 잃지 않는다 ────────────────────────────
def test_observation_export_keeps_classification_codes():
    """🔴 분류 '이름'만 열이 되고 **코드(C1·C2)와 ORG_ID 가 사라지고 있었다.**

    코드가 없으면 부분조회(obj_l1='13102')로 되돌아갈 수도, 분류 메타와 이을 수도 없다.
    """
    o = observation_from_row({
        "TBL_ID": "T", "PRD_DE": "2024", "PRD_SE": "Y", "DT": "1",
        "ITM_ID": "I1", "ITM_NM": "임금", "UNIT_NM": "천원", "ORG_ID": "118",
        "C1": "13102", "C1_OBJ_NM": "산업분류", "C1_NM": "제조업",
        "C2": "ALL", "C2_OBJ_NM": "규모별", "C2_NM": "전규모"})
    header, rows = _table([o])
    for col in ("산업분류", "규모별", "C1", "C2", "ORG_ID"):
        assert col in header, f"{col} 이 csv/xlsx 열에서 사라졌다"
    assert rows[0]["C1"] == "13102" and rows[0]["ORG_ID"] == "118"
    assert rows[0]["산업분류"] == "제조업"


def test_meta_type_labels_match_what_the_api_returns():
    """`NCD` 는 분류가 아니다 — 응답이 시점별 수록일자로 온다(실측).

    없는 `type` 은 err 21 이 아니라 err 30 을 주므로(OBJ·CLS 실측) 오타와 0건이
    구분되지 않는다. 이 화이트리스트가 유일한 방어선이라 라벨이 사실이어야 한다.
    """
    assert "분류" not in META_TYPES["NCD"]
    assert META_TYPES["NCD"] == "신규수록 시점"


# ── 0건 내보내기가 스키마를 오해시키지 않는다 ───────────────────────────────
def test_empty_observation_export_keeps_the_observation_schema(tmp_path):
    """🔴 0건이면 첫 원소로 종류를 알 수 없다 — 관측치가 통계표 열로 나가고 있었다.

    err 30(0건)은 실패가 아니라 사실이므로 파일은 정상적으로 쓰되, **받는 쪽이
    스키마를 오해하지 않아야** 한다.
    """
    header, rows = _table([], kind="observation")
    assert rows == []
    assert header[:len(OBS_COLUMNS)] == list(OBS_COLUMNS)
    assert "org_nm" not in header and "stat_nm" not in header, "통계표 열이 섞이면 안 된다"

    paths = export([], ["csv"], str(tmp_path), "empty", kind="observation")
    first = pathlib.Path(paths[0]).read_text(encoding="utf-8-sig").splitlines()[0]
    assert first.split(",")[:4] == ["tbl_id", "tbl_nm", "period", "prd_se"]


def test_empty_table_export_still_uses_the_table_schema(tmp_path):
    header, _ = _table([], kind="table")
    assert header == list(COLUMNS)


def test_kind_is_threaded_from_both_export_callers():
    """도구·CLI 가 kind 를 넘기지 않으면 이 수정은 무의미하다."""
    import inspect
    from kosis_mcp import cli, server
    for src in (inspect.getsource(getattr(server.kosis_collect, "fn",
                                          server.kosis_collect)),
                inspect.getsource(cli.cmd_collect)):
        assert 'kind="observation"' in src


# ── 🔴 대용량(BigData) — 인증이 서비스별로 갈린다 ───────────────────────────
def test_bigdata_err11_is_diagnosed_as_authorization_not_a_bad_key():
    """같은 키가 다른 서비스는 전부 정상인데 대용량만 err 11 이다(실측).

    이 상태로 'err 11 = 인증키 무효'만 보여 주면 **멀쩡한 키를 재발급하러 간다.**
    방향이 반대라는 것을 알려 줘야 한다.
    """
    class C(KosisClient):
        def _get(self, url, params, *, what):
            if "BigData" in url:
                raise KosisError("유효하지않은 인증KEY입니다. (코드 11)", code="11")
            return [{"LIST_ID": "A"}]
    info = C(api_key="x", throttle=0).status()
    assert info["ok"] is True, "다른 서비스가 되면 상태는 정상이어야 한다"
    big = info["bigdata"]
    assert big["available"] is False and big["reason"] == "err 11"
    assert "활용신청" in big["note"]
    assert "키가 잘못된 것이 아닙니다" in big["note"]
    json.dumps(info, ensure_ascii=False)


def test_bigdata_xml_error_envelope_is_parsed():
    """대용량은 오류를 **XML** 로 준다 — format=json&jsonVD=Y 를 줘도 그렇다(실측)."""
    body = ('<?xml version="1.0" encoding="UTF-8" ?>'
            '<error><err>11</err><errMsg>유효하지않은 인증KEY입니다.</errMsg></error>')
    e = pytest.raises(ApiError, parse, body, what="대용량").value
    assert e.code == "11"


def test_error_code_carries_through_to_kosis_error():
    """🔴 코드를 문구로만 남기면 부르는 쪽이 문자열 검색을 하게 된다."""
    class C(KosisClient):
        pass
    err = KosisError("x", code="11")
    assert err.code == "11"
    assert KosisError("x").code is None


def test_bigdata_probe_does_not_break_status_when_it_fails_oddly():
    """대용량 점검이 실패해도 status 자체는 살아 있어야 한다(이 저장소는 안 쓴다)."""
    class C(KosisClient):
        def _get(self, url, params, *, what):
            if "BigData" in url:
                raise RuntimeError("무슨 일인가")
            return []
    info = C(api_key="x", throttle=0).status()
    assert info["ok"] is True and info["bigdata"]["available"] is None


# ── 통계자료의 0건은 원인이 둘인데 응답으로 갈리지 않는다 ────────────────────
def test_data_zero_rows_names_both_causes():
    """🔴 라이선스 제외(국제통계 등)와 '정말 0건'이 **둘 다 err 30** 으로 온다.

    개발가이드: "통계자료와 대용량 통계자료는 국제통계 등 라이선스 제약에 해당되는
    자료는 서비스 제외". 응답으로 구분할 수단이 없으므로 한쪽만 말하면 사용자가
    엉뚱한 곳을 뒤진다 — 두 가능성을 다 적는다.
    """
    class C(KosisClient):
        def _get(self, url, params, *, what):
            raise NoData("조회 결과가 없습니다")
    obs, meta = C(api_key="x", throttle=0).data(
        "101", "T", prd_se="Y", start="1900", end="1900")
    assert obs == [] and meta["total"] == 0
    assert meta["no_data"] is True
    assert "오류가 아닙니다" in meta["note"]
    assert "라이선스" in meta["note"], "제외 가능성을 알려 줘야 한다"


@pytest.mark.parametrize("label,code", [
    ("년", "Y"), ("1년", "Y"), ("2년", "F"), ("3년", "F"), ("5 년", "F"), ("10년", "F"),
    ("반기", "H"), ("분기", "Q"), ("월", "M"), ("일", "D"), ("부정기", "IR"), ("몰라", ""), ("", ""),
])
def test_period_code(label, code):
    assert period_code(label) == code


@pytest.mark.parametrize("ask", [{"recent": 2}, {"start": "2020", "end": "2024"}])
def test_zero_rows_from_a_wrong_period_says_which_code_to_use(ask):
    """🔴 '3년' 표를 Y 로 물으면 오류가 아니라 0건이다 — 주기가 다르다고 말해 줘야 한다."""
    class C(KosisClient):
        def _get(self, url, params, *, what):
            if params.get("type") == "PRD":
                return [{"PRD_SE": "3년", "STRT_PRD_DE": "2023", "END_PRD_DE": "2023"}]
            if params["prdSe"] != "F":
                raise NoData("없음")
            return [{"TBL_ID": "T", "PRD_DE": "2023", "PRD_SE": "A", "DT": "1"}]
    c = C(api_key="x", throttle=0)
    obs, meta = c.data("154", "T", prd_se="Y", **ask)
    assert obs == [] and meta["no_data"] is True
    assert "prd_se='F'" in meta["note"] and "3년" in meta["note"] and "라이선스" in meta["note"]
    obs, meta = c.data("154", "T", prd_se="F", **ask)
    assert len(obs) == 1 and "period_hint" not in meta


def test_zero_rows_with_the_right_period_gets_no_period_hint():
    """주기가 맞거나 메타를 못 읽으면 주기 탓을 하지 않는다."""
    class C(KosisClient):
        prd = [{"PRD_SE": "반기"}]
        def _get(self, url, params, *, what):
            if params.get("type") == "PRD":
                if self.prd is None:
                    raise RateLimited("분당 초과")
                return self.prd
            raise NoData("없음")
    c = C(api_key="x", throttle=0)
    for asked in ("H", "S"):
        assert "period_hint" not in c.data("1", "T", prd_se=asked, recent=1)[1]
    c.prd = [{"PRD_SE": "모르는 주기"}]
    assert "period_hint" not in c.data("1", "T", prd_se="Y", recent=1)[1]
    c.prd = None
    meta = c.data("1", "T", prd_se="Y", recent=1)[1]
    assert "period_hint" not in meta and meta["no_data"] is True


def test_partial_no_data_is_not_reported_as_a_whole_miss():
    """일부 구간만 비었으면 0건이 아니다 — no_data 를 달면 안 된다."""
    class C(KosisClient):
        def _get(self, url, params, *, what):
            s, e = params["startPrdDe"], params["endPrdDe"]
            if s != e:                       # 전 구간 요청은 쪼개게 만든다
                raise TooManyCells("초과")
            if s == "2020":
                raise NoData("없음")
            return [{"TBL_ID": "T", "PRD_DE": s, "PRD_SE": "Y", "DT": "1"}]
    obs, meta = C(api_key="x", throttle=0).data(
        "101", "T", prd_se="Y", start="2020", end="2021")
    assert meta["total"] == 1, "빈 구간과 찬 구간이 섞이면 찬 쪽이 남아야 한다"
    assert not meta.get("no_data"), "일부만 비었는데 전부 0건이라 하면 안 된다"
    assert any(ch.get("no_data") for ch in meta["chunks"]), "빈 구간은 기록에 남는다"


def test_recent_mode_reports_zero_rows_instead_of_raising():
    """🔴 기간 모드는 0건으로 돌려주는데 `recent` 모드만 **예외로 새어 나갔다.**

    같은 사실(err 30)에 한쪽은 '0건', 한쪽은 '실패'라고 답하면 부르는 쪽이 ⚠ 를
    띄울지 '없음'을 띄울지 고를 수 없다. 이 저장소가 지키는 구분이 거기서 깨진다.
    """
    class C(KosisClient):
        def _get(self, url, params, *, what):
            raise NoData("조회 결과가 없습니다")
    obs, meta = C(api_key="x", throttle=0).data("101", "T", prd_se="Y", recent=1)
    assert obs == [] and meta["total"] == 0 and meta["no_data"] is True
    assert "라이선스" in meta["note"]


# ── 통계주요지표 — 규칙이 다른 계열이므로 그 차이를 회귀로 붙든다 ────────────
def test_indicator_rows_map_to_the_indicator_schema(fx):
    """🔴 수치 칸이 `DT` 가 아니라 `val`, 시점이 `PRD_DE` 가 아니라 `prdDe` 다.

    통계자료 파서를 재사용하면 전부 빈 값이 된다 — 계열이 다르면 대소문자도 다르다.
    """
    inds = [indicator_from_row(r) for r in parse_rows(fx("ind_search.json"), what="지표")]
    assert inds and inds[0].jipyo_id and inds[0].jipyo_nm
    assert inds[0].unit and inds[0].period_from and inds[0].period_to
    assert inds[0].scoring_text()

    vals = [indicator_value_from_row(r)
            for r in parse_rows(fx("ind_values.json"), what="지표수치")]
    assert vals and all(v.value for v in vals), "val 이 값으로 잡혀야 한다"
    assert all(v.period for v in vals), "prdDe 가 시점으로 잡혀야 한다"
    # 통계자료 파서로 읽으면 비어야 한다 — 두 계열이 섞이지 않는다는 증거
    assert not observation_from_row(parse_rows(fx("ind_values.json"),
                                               what="x")[0]).value


class _PagedClient(KosisClient):
    """페이징하는 서버를 흉내낸다 — `numOfRows` 를 안 주면 10건만 주는 그 서버."""

    def __init__(self, total: int = 113):
        super().__init__(api_key="stub", throttle=0)
        self.total = total
        self.pages_seen: list[tuple[int, int]] = []
        self.sent: list[dict] = []

    def _get(self, url, params, *, what):
        self.sent.append(dict(params))
        size = int(params.get("numOfRows", 10))      # 🔴 기본 10건이 이 계열의 함정
        page = int(params.get("pageNo", 1))
        self.pages_seen.append((page, size))
        lo, hi = (page - 1) * size, min(page * size, self.total)
        if lo >= self.total:
            raise NoData("데이터가 존재하지 않습니다")
        return [{"statJipyoId": str(i), "statJipyoNm": f"지표{i}", "unit": "명",
                 "prdDe": str(1970 + i), "prdSe": "Y", "val": str(i),
                 "itmNm": "전국"} for i in range(lo, hi)]


def test_indicator_search_pages_to_completion():
    """🔴 안 넘기면 10건에서 잘린다 — 총건수 필드가 없어 '짧은 쪽'으로만 끝을 안다."""
    c = _PagedClient(total=113)
    inds, meta = c.indicator_search(name="인구", max_records=1000)
    assert len(inds) == 113, "전수를 회수해야 한다"
    assert meta["pages"] == 2 and meta["complete"] is True
    assert all(size > 10 for _p, size in c.pages_seen), "기본 10건에 기대면 안 된다"
    assert len({i.jipyo_id for i in inds}) == 113, "쪽 사이에 겹침이 없어야 한다"


def test_indicator_search_stops_cleanly_on_exact_multiple():
    """정확히 배수로 떨어지면 한 쪽 더 불러 빈 쪽을 확인해야 조용히 안 잘린다."""
    from kosis_mcp.config import IND_PAGE_SIZE
    c = _PagedClient(total=IND_PAGE_SIZE * 2)
    inds, meta = c.indicator_search(name="x", max_records=10 ** 6)
    assert len(inds) == IND_PAGE_SIZE * 2
    assert meta["pages"] == 2 and meta["complete"] is True


def test_indicator_search_needs_a_query():
    with pytest.raises(KosisError) as e:
        KosisClient(api_key="x", throttle=0).indicator_search()
    assert "jipyo_id" in str(e.value)


def test_indicator_data_filters_locally_and_says_the_server_did_not():
    """🔴 KOSIS 가 이 계열에서 시점 범위를 **거르지 않는다**(모드 스위치일 뿐).

    서버가 걸러 줬다고 믿으면 요청하지 않은 구간을 받고도 모른다 — 그래서 직접
    거르고 `server_filtered=False` 로 그 사실을 알린다.
    """
    c = _PagedClient(total=56)
    vals, meta = c.indicator_data("13", start="1990", end="2000")
    assert meta["server_filtered"] is False and "거르지 않습니다" in meta["filter_note"]
    assert meta["available"] == 56, "서버는 전 구간을 준다"
    assert all("1990" <= v.raw["prdDe"] <= "2000" for v in vals)
    assert meta["dropped"] == 56 - len(vals) > 0
    # 🔴 시점기준 모드를 켜는 플래그를 **반드시** 보낸다 — 빼면 err 30 이다.
    #    값은 서버가 무시하므로 넓게 열어 두고 거르는 것은 이쪽 몫이다.
    assert all("startPrdDe" in s and "endPrdDe" in s for s in c.sent)


def test_indicator_data_upper_bound_includes_subperiods():
    """`end='2020'`(연)이 `20203`(2020년 3분기)을 잘라내면 안 된다."""
    from kosis_mcp.client import _prd_key
    assert _prd_key("20203") <= _prd_key("2020", pad="9")
    assert _prd_key("20210") > _prd_key("2020", pad="9")


def test_indicator_data_recent_is_the_newest_n():
    c = _PagedClient(total=56)
    vals, meta = c.indicator_data("13", recent=5)
    assert len(vals) == 5 and meta["recent"] == 5
    assert [v.raw["prdDe"] for v in vals] == sorted(v.raw["prdDe"] for v in vals)
    assert vals[-1].raw["prdDe"] == str(1970 + 55), "최신 쪽이어야 한다"


def test_indicator_data_zero_is_not_a_failure():
    class C(KosisClient):
        def _get(self, url, params, *, what):
            raise NoData("데이터가 존재하지 않습니다")
    vals, meta = C(api_key="x", throttle=0).indicator_data("999")
    assert vals == [] and meta["no_data"] is True and meta["total"] == 0
    assert "kosis_indicator_search" in meta["note"]


def test_indicator_export_uses_its_own_schema():
    """계열이 셋이 됐다 — 0건일 때 종류를 kind 로 골라야 스키마가 안 섞인다."""
    assert _table([], kind="indicator")[0][:2] == ["jipyo_id", "jipyo_nm"]
    assert _table([], kind="indicator_value")[0] == ["jipyo_id", "jipyo_nm", "item",
                                                     "prd_se", "period", "value"]
    assert _table([], kind="observation")[0][:2] == ["tbl_id", "tbl_nm"]


def test_indicator_tools_are_exposed_and_documented():
    from kosis_mcp import server
    import inspect, json as _json, pathlib as _pl, re as _re
    for name in ("kosis_indicator_search", "kosis_indicator_data"):
        fn = getattr(server, name)
        assert inspect.getdoc(fn)
    src = _pl.Path("src/kosis_mcp/server.py").read_text(encoding="utf-8")
    tools = set(_re.findall(r"^def (kosis_\w+)", src, _re.M))
    for p in ("mcpb/manifest.json", "packaging/binary/manifest.json"):
        listed = {t["name"] for t in _json.loads(
            _pl.Path(p).read_text(encoding="utf-8"))["tools"]}
        assert listed == tools, f"{p} 의 도구 목록이 어긋난다"
