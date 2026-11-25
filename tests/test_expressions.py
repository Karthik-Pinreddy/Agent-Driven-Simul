"""Power Fx and Workflow Definition Language evaluators."""
import pytest

from copilot_sim.expr import powerfx, wdl


@pytest.fixture
def scope():
    roots = {
        "Topic": {"Flag": "true", "Country": "india", "Answer": "x", "Items": [{"Value": "a"}, {"Value": "b"}], "Rec": {"SearchQuery": "leave"}},
        "Global": {"FeedbackPending": None, "isHR": True, "isManager": False,
                   "RegionMap": [{"Country": "INDIA", "Region": "APAC"}, {"Country": "GLOBAL", "Region": "GLOBAL"}]},
        "System": {"User": {"FirstName": "Alex", "Email": "alex@example.com"}, "Activity": {"Text": "hi", "Value": {"cardId": None}}},
    }
    return powerfx.Scope(roots, warn=lambda m: None)


@pytest.mark.parametrize("expr,expected", [
    ('=Topic.Flag = "true"', True),
    ("=Global.FeedbackPending = true", False),
    ("=!IsBlank(Topic.Answer)", True),
    ('=If(Global.isHR, "HR", If(Global.isManager, "PL", "TM"))', "HR"),
    ("=IsBlank(Global.Country) || Global.isSessionActive = false", True),
    ('=LookUp(Global.RegionMap, Country = Upper(Topic.Country), Region)', "APAC"),
    ('=Concat(Filter(Global.RegionMap, Region = "APAC"), Country, ", ")', "INDIA"),
    ("=CountRows(Topic.Items) > 1 And Not IsBlank(Topic.Answer)", True),
    ('=$"Hello {System.User.FirstName}!"', "Hello Alex!"),
    ('="a" & 1 & true', "a1true"),
    ('=Index(Split("a,b,c", ","), 2).Value', "b"),
    ("=Topic.Rec.SearchQuery", "leave"),
    ('=ParseJSON("{""x"":{""y"":2}}").x.y', 2),
    ('=Substitute("hello world", "world", "there")', "hello there"),
    ("=Mod(7, 3)", 1.0),
    ("=1 + 2 // comment", 3.0),
    ("=/* block */ Len(Trim(\"  a b \"))", 3.0),
    ('=Coalesce(Global.Missing, "fallback")', "fallback"),
    ('=Topic.Country in ["india", "usa"]', True),
    ('=IsMatch("abc123", "^[a-z]+\\d+$")', True),
    ("=Text(Value(\"12.50\"))", "12.5"),
    ('={a: 1, b: "x"}.b', "x"),
])
def test_powerfx(scope, expr, expected):
    assert powerfx.evaluate(expr, scope) == expected


def test_powerfx_interpolation(scope):
    assert powerfx.interpolate("Hi {System.User.FirstName}, {Topic.Country} {{lit}}", scope) == "Hi Alex, india {lit}"


def test_powerfx_literal_passthrough(scope):
    assert powerfx.evaluate("plain text", scope) == "plain text"


def test_powerfx_unknown_function_warns():
    warnings = []
    sc = powerfx.Scope({"Topic": {}}, warn=warnings.append)
    assert powerfx.evaluate("=NoSuchFunction(1)", sc) is None
    assert warnings and "NoSuchFunction" in warnings[0]


def test_powerfx_table_literal_and_sort(scope):
    rows = powerfx.evaluate('=Table({Country:"B", Region:"X"}, {Country:"A", Region:"Y"})', scope)
    assert [r["Country"] for r in rows] == ["B", "A"]
    assert powerfx.evaluate("=First(SortByColumns(Table({n:2},{n:1}), \"n\")).n", scope) == 1


@pytest.fixture
def ctx():
    c = wdl.FlowContext({"text": " a@b.com ", "text_1": "x", "flag": True},
                        {"EV_Azure_APIBaseURL (pc_EV_Azure_APIBaseURL)": "mock://api", "EV_Azure_TenantId": "t1"}, warn=lambda m: None)
    c.outputs["Compose_isManager"] = True
    c.outputs["Invoke"] = {"statusCode": 200, "body": {"data": [{"Country": "INDIA"}], "total": 1}}
    c.outputs["Run_a_prompt"] = {"body": {"responsev2": {"predictionOutput": {"text": "Benefits"}}}}
    c.variables["WDErrorMessage"] = ""
    c.results["Try"] = {"status": "Failed"}
    return c


@pytest.mark.parametrize("tpl,expected", [
    ("@{parameters('EV_Azure_APIBaseURL (pc_EV_Azure_APIBaseURL)')}/api/x/@{encodeUriComponent(trim(triggerBody()['text']))}", "mock://api/api/x/a%40b.com"),
    ("@coalesce(outputs('Compose_isManager'), false)", True),
    ("@{if(not(empty(variables('WDErrorMessage'))), 'false', 'true')}", "true"),
    ("@body('Invoke')?['data']?[0]?['Country']", "INDIA"),
    ("@{body('Invoke')['total']}", "1"),
    ("https://login.microsoftonline.com/@{parameters('EV_Azure_TenantId')}/oauth2/v2.0/token", "https://login.microsoftonline.com/t1/oauth2/v2.0/token"),
    ("@outputs('Run_a_prompt')?['body/responsev2/predictionOutput/text']", "Benefits"),
    ("@equals(actions('Try').status, 'Failed')", True),
    ("@json('{\"a\": 1}')?['a']", 1),
    ("@@literal", "@literal"),
    ("@concat('a', string(1), 'b')", "a1b"),
    ("@length(body('Invoke')?['data'])", 1),
    ("@triggerBody()?['flag']", True),
    ("@formatDateTime('2026-01-02T03:04:05Z', 'yyyy-MM-dd')", "2026-01-02"),
    ("@greater(sub(ticks('2026-01-02T00:00:00Z'), ticks('2026-01-01T00:00:00Z')), 0)", True),
    ("@first(split('a,b', ','))", "a"),
    ("@addProperty(json('{}'), 'k', 'v')", {"k": "v"}),
])
def test_wdl(ctx, tpl, expected):
    assert wdl.evaluate_template(tpl, ctx) == expected


def test_wdl_nested_structures(ctx):
    assert wdl.evaluate_template({"k": "@triggerBody()?['text_1']", "n": ["@length(body('Invoke')?['data'])"]}, ctx) == {"k": "x", "n": [1]}


def test_wdl_items_in_loop(ctx):
    ctx.items.append(("Loop", {"Status": "Failed"}))
    assert wdl.evaluate_template("@or(equals(item()?['Status'], 'Failed'), equals(items('Loop')?['Status'], 'TimedOut'))", ctx) is True


def test_wdl_unknown_function_warns():
    warnings = []
    c = wdl.FlowContext({}, {}, warn=warnings.append)
    assert wdl.evaluate_template("@noSuchFn(1)", c) is None
    assert any("noSuchFn" in w for w in warnings)
