import base64
import hashlib
import hmac
import io
import json
import shutil
import subprocess
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

import mini_app
from permit_reminders import matching_releases
import sierra_permits
import telegram_handler


TOKEN = "unit-test-token"
USER = {"id": 123, "first_name": "Test Camper"}
NOW = 1700000000


def signed_data(token=TOKEN, **overrides):
    fields = {"user": json.dumps(USER), "auth_date": str(NOW), "query_id": "test", **overrides}
    message = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    key = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
    return urlencode({**fields, "hash": hmac.digest(key, message.encode(), hashlib.sha256).hex()})


@pytest.fixture(autouse=True)
def app_environment(monkeypatch):
    monkeypatch.setattr(mini_app.time, "time", lambda: NOW)
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", str(USER["id"]))


@pytest.fixture
def app():
    storage = {"searches": [], "version": "1.0"}
    load = Mock(side_effect=lambda *_: storage)
    save = Mock(side_effect=lambda _bucket, _user, config: storage.update(config) is None)
    check = Mock()
    fetch_available = Mock(return_value={
        "days": [], "sites": [], "total_open_sites": 0,
    })

    def request(method="GET", action=None, body=None, *, auth=True, query=None, path=None, v2=False,
                endpoint_options=None, **extra):
        event = {
            "queryStringParameters": {**(query or {}), **({"api": action} if action is not None else {})},
            "headers": {"x-TELEGRAM-init-DATA": signed_data() if auth is True else auth or ""},
            "body": json.dumps(body),
            **extra,
        }
        if v2:
            event.update(rawPath=path or "/", requestContext={"http": {"method": method}})
        else:
            event.update(httpMethod=method, path=path or "/prod")
        return mini_app.handle_mini_app_request(event, TOKEN, "bucket", load, save, check,
                                               fetch_available=fetch_available, **(endpoint_options or {}))

    request.fetch_available = fetch_available
    return request, load, save, check, storage


@pytest.fixture
def valid_search():
    start = datetime.now(timezone.utc).date() + timedelta(days=1)
    return {
        "name": "Upper Pines", "park_id": "232447", "start_date": start.isoformat(),
        "end_date": (start + timedelta(days=3)).isoformat(),
    }


def test_valid_init_data():
    assert mini_app.validate_telegram_init_data(signed_data(), TOKEN) == USER


@pytest.mark.parametrize("data", [
    "", "not-a-query", signed_data("wrong-token"), signed_data() + "&user=duplicate",
    signed_data().replace("query_id=test", "query_id=tampered"),
    signed_data(auth_date=str(NOW - 86401)), signed_data(auth_date=str(NOW + 1)),
    signed_data(auth_date="yesterday"), signed_data(user="null"), signed_data(user="{"),
    signed_data(user='{"id": true}'),
])
def test_invalid_init_data(data):
    with pytest.raises(ValueError):
        mini_app.validate_telegram_init_data(data, TOKEN)


def test_init_data_max_age_is_configurable():
    with pytest.raises(ValueError, match="expired"):
        mini_app.validate_telegram_init_data(signed_data(auth_date=str(NOW - 6)), TOKEN, 5)


def test_html_preflight_and_unknown_routes(app, monkeypatch):
    monkeypatch.delenv("ALLOWED_TELEGRAM_USER_IDS")
    request, *_ = app
    html = request(auth=False)
    assert html["statusCode"] == 200
    assert html["headers"]["Content-Type"] == "text/html; charset=utf-8"
    assert "telegram-web-app.js" in html["body"]
    assert "My Searches" in html["body"]
    assert 'id="allow-mixed-sites" type="checkbox"' in html["body"]
    assert "Allow splitting across sites" in html["body"]
    assert 'id="radar-view"' in html["body"]
    assert '<option value="combined">' in html["body"]
    assert '<option value="campgrounds">' in html["body"]
    assert 'id="radar-horizon"' in html["body"]
    assert '<option value="24">6 months' in html["body"]
    assert 'id="camp-browse-results"' in html["body"]
    assert 'id="favorite-add"' not in html["body"]
    assert 'id="permit-next-month"' not in html["body"]
    assert html["body"].count("Fri–Sat Telegram alerts") == 2
    assert html["body"].count("Filter calendar:<br>Fri–Sat") == 2
    for prefix in ("camp", "permit"):
        for name in ("browse-query", "browse-results", "browse-chips", "favorites-expand", "alert-explainer"):
            assert f'id="{prefix}-{name}"' in html["body"]
    browse = html["body"].index('id="explore-permit"')
    settings = html["body"].index('id="settings-panel"')
    assert browse < html["body"].index('id="permit-reminders-enabled"') < settings
    for marker in ('class="bottom-nav"', 'data-filter="active"', 'data-filter="archived"',
                   'data-explore-kind="permit"', 'id="favorite-permit-alerts"',
                   'id="permit-view"', 'id="edit-dialog"', 'id="add-all-favorites"'):
        assert marker in html["body"]
    preflight = request("OPTIONS", v2=True, path="/prod/api/searches", auth=False)
    assert preflight["statusCode"] == 204
    assert preflight["body"] == ""
    assert "X-Telegram-Init-Data" in preflight["headers"]["Access-Control-Allow-Headers"]
    assert request(path="/prod/api/missing")["statusCode"] == 404
    assert request(path="/prod/api/")["statusCode"] == 404
    assert request(action="")["statusCode"] == 404
    assert request("GET", "delete")["statusCode"] == 405


def test_search_form_builds_campground_and_permit_payloads(app):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the inline search form.")
    request, *_ = app
    html = request()["body"]
    payload = html[html.index("  function searchPayload("):html.index("  form.addEventListener('submit'")]
    direct_id = html[html.index("  function directId("):html.index("  function permitDetails(")]
    script = """
      const assert = require('node:assert/strict');
      const nameInput = {value: 'Weekend'}, start = {value: '2027-01-01'}, end = {value: '2027-01-03'};
      const nights = {value: '2'}, weekends = {checked: true}, selectedParks = new Map();
      const campground = {value: '', focus() {}}, permitInput = {value: '445856', focus() {}};
      const controls = {'allow-mixed-sites': {checked: true}, 'group-size': {value: '3'},
        'permit-weekends': {checked: false}, 'manual-permit': {}, 'division-ids': {focus() {}}};
      const get = (id) => controls[id];
      let kind = 'campground', ids = ['8561', '8562'], editing;
      const divisionIds = () => ids;
    """ + direct_id + payload + """
      assert.throws(searchPayload, /Select a campground/);
      selectedParks.set('232471', {});
      selectedParks.set('232447', {});
      campground.value = 'https://www.recreation.gov/camping/campgrounds/232471';
      assert.deepEqual(searchPayload(), {name: 'Weekend', start_date: '2027-01-01', end_date: '2027-01-03',
        parks: ['232471', '232447'], weekends_only: true, allow_mixed_sites: true, nights: 2});
      nights.value = '';
      assert.equal(Object.hasOwn(searchPayload(), 'nights'), false);
      editing = {name: 'Weekend'};
      assert.equal(searchPayload().nights, null);
      end.value = '';
      assert.throws(searchPayload, /Choose both dates/);
      end.value = start.value;
      assert.throws(searchPayload, /Check-out must be after check-in/);
      end.value = '2027-01-03';
      kind = 'permit';
      assert.deepEqual(searchPayload(), {name: 'Weekend', start_date: '2027-01-01', end_date: '2027-01-03',
        search_type: 'permit', permit_id: '445856', division_ids: ['8561', '8562'], group_size: 3, weekends_only: false});
      ids = ['invalid'];
      assert.throws(searchPayload, /numeric division IDs/);
      assert.equal(controls['manual-permit'].open, true);
    """
    completed = subprocess.run([node, "-"], input=script, text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr


def test_enter_searches_permits_without_submitting_the_form(app):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the permit lookup.")
    request, *_ = app
    html = request()["body"]
    handler = html[html.index("  get('permit-query').addEventListener('keydown'"):
                   html.index("  for (const control of form.querySelectorAll('[data-permit-region]'))")]
    script = """
      const assert = require('node:assert/strict');
      let callback, searches = 0, prevented = 0;
      const get = () => ({addEventListener: (_event, handler) => callback = handler});
      const lookupPermits = () => searches++;
      const event = {preventDefault: () => prevented++};
    """ + handler + """
      callback({...event, key: 'Escape'});
      callback({...event, key: 'Enter', isComposing: true});
      assert.equal(searches, 0);
      assert.equal(prevented, 0);
      callback({...event, key: 'Enter'});
      assert.equal(searches, 1);
      assert.equal(prevented, 1);
    """
    completed = subprocess.run([node, "-"], input=script, text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr


def test_search_overflow_menu_opens_above_the_bottom_navigation_when_needed(app):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the search menu.")
    request, *_ = app
    html = request()["body"]
    placement = html[html.index("  function positionSearchMenu("):html.index("  function searchCard(")]
    script = """
      const assert = require('node:assert/strict');
      let bottom = 700, opensUp;
      const document = {querySelector: () => ({getBoundingClientRect: () => ({top: 736})})};
      const overflow = {
        open: true, getBoundingClientRect: () => ({bottom}),
        classList: {toggle: (name, value) => { assert.equal(name, 'opens-up'); opensUp = value; }},
      };
      const menu = {getBoundingClientRect: () => ({height: 150})};
    """ + placement + """
      positionSearchMenu(overflow, menu);
      assert.equal(opensUp, true);
      bottom = 400;
      positionSearchMenu(overflow, menu);
      assert.equal(opensUp, false);
      overflow.open = false;
      bottom = 700;
      positionSearchMenu(overflow, menu);
      assert.equal(opensUp, false);
    """
    completed = subprocess.run([node, "-"], input=script, text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr


def test_calendar_edits_only_the_end_of_an_ongoing_search(app):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise date selection.")
    request, *_ = app
    html = request()["body"]
    selection = html[html.index("  function hasPastStart("):html.index("  function renderCalendar(")]
    script = """
      const assert = require('node:assert/strict');
      const today = () => '2027-01-10';
      const start = {value: ''}, end = {value: ''}, presets = [];
      const dateSummary = () => {};
      const get = () => ({querySelector: () => null});
      let editing, kind, pickingEnd = false;
    """ + selection + """
      for (kind of ['campground', 'permit']) {
        editing = {start_date: '2027-01-05'};
        start.value = editing.start_date;
        end.value = '2027-01-12';
        chooseCalendarDate('2027-01-09');
        assert.equal(end.value, '2027-01-12');
        chooseCalendarDate('2027-01-15');
        assert.equal(start.value, editing.start_date);
        assert.equal(end.value, '2027-01-15');
        chooseCalendarDate(today());
        assert.equal(start.value, editing.start_date);
        assert.equal(end.value, kind === 'permit' ? today() : '2027-01-15');
        chooseCalendarDate('2027-01-11');
        assert.equal(start.value, editing.start_date);
        assert.equal(end.value, '2027-01-11');
        start.value = end.value = '';
        chooseCalendarDate('2027-01-11');
        assert.equal(start.value, '2027-01-11');
        assert.equal(end.value, '');
        chooseCalendarDate('2027-01-13');
        assert.equal(end.value, '2027-01-13');
      }
      editing = null;
      kind = 'campground';
      start.value = end.value = '';
      chooseCalendarDate(today());
      assert.equal(start.value, today());
    """
    completed = subprocess.run([node, "-"], input=script, text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr


def test_mobile_theme_colors_preserve_readable_contrast(app):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise inline theme handling.")
    request, *_ = app
    html = request()["body"]
    helpers = html[html.index("  function colorChannels("):html.index("  const syncTheme")]
    script = "const assert = require('node:assert/strict');\n" + helpers + """
      const ratio = (a, b) => (Math.max(luminance(a), luminance(b)) + .05) / (Math.min(luminance(a), luminance(b)) + .05);
      const color = colorChannels;
      const white = color('#fff'), black = color('#000');
      assert.deepEqual(readableColor(white, black), white);
      assert.equal(color('transparent'), null);
      for (const [fg, ...backgrounds] of [
        ['#fff', '#5288c1'], ['#fff', '#4795d2'], ['#d65d64', '#fff', '#f1f5f2'],
        ['#51685e', '#182923', '#24332d'], ['#db5e62', '#282e37'],
      ]) {
        const bg = backgrounds.map(color), adjusted = readableColor(color(fg), ...bg);
        assert.ok(bg.every((surface) => ratio(adjusted, surface) >= 4.5));
      }
    """
    completed = subprocess.run([node, "-"], input=script, text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr


def test_explore_filters_cached_nights_and_sites_without_refetching(app):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the inline Explore script.")
    request, *_ = app
    html = request()["body"]
    radar = html[html.index("  function radarRange("):html.index("  function renderCombined(")]
    handlers = html[html.index("  get('radar-weekends').addEventListener"):
                    html.index("  get('radar-view').addEventListener")]
    script = """
      const assert = require('node:assert/strict');
      const day = 86400000, today = () => '2027-01-01';
      const iso = (time) => new Date(time).toISOString().slice(0, 10);
      const favorites = [{id: '1'}], calls = [];
      let radarData, radarVersion = 0, radarDate = '', radarView = 'combined', loaded = true, weeks = 4;
      let browsePark, radarRequest;
      let display, simulateError = false;
      const checkbox = {checked: false, addEventListener: (_type, handle) => checkbox.change = handle};
      const horizon = {addEventListener: (_type, handle) => horizon.change = handle};
      const radar = {replaceChildren() {}, append() {}};
      const get = (id) => ({'radar-weekends': checkbox, 'radar-horizon': horizon, radar})[id];
      const element = () => ({append() {}});
      const button = () => ({});
      const skeleton = () => ({});
      const days = ['2027-01-01', '2027-01-02', '2027-01-03', '2027-01-18']
        .map((date) => ({date, open_count: 1}));
      const sites = [
        {site_id: '1', available_dates: days.slice(0, 3).map(({date}) => date)},
        {site_id: '2', available_dates: ['2027-01-18']},
      ];
      async function api(action, _data, query) {
        assert.equal(action, 'availability');
        assert.equal(query.weekends_only, 'false');
        assert.equal(query.include_all_sites, 'true');
        calls.push(query);
        if (simulateError) throw new Error('offline');
        return {days, sites};
      }
      const renderCombined = (_radar, range, jobs) => { display = {range, jobs}; };
    """ + radar + handlers + """
      async function check() {
        await refreshRadar();
        assert.equal(calls.length, 1);
        assert.equal(display.jobs[0].result.total_open_sites, 2);
        checkbox.checked = true;
        checkbox.change();
        assert.equal(calls.length, 1);
        const weekend = display.jobs[0].result;
        assert.deepEqual(weekend.days.map(({date}) => date), ['2027-01-01', '2027-01-02']);
        assert.equal(weekend.total_open_sites, 1);
        assert.deepEqual(weekend.sites[0].stretches, [{start: '2027-01-01', end: '2027-01-03'}]);
        checkbox.checked = false;
        checkbox.change();
        assert.equal(display.jobs[0].result.total_open_sites, 2);
        horizon.change({target: {value: '2'}});
        assert.equal(calls.length, 1);
        assert.equal(display.range.end_date, '2027-01-15');
        assert.equal(display.jobs[0].result.total_open_sites, 1);
        horizon.change({target: {value: '6'}});
        assert.equal(calls.length, 2);
        await new Promise(setImmediate);
        favorites[0] = {id: '2'};
        simulateError = true;
        await refreshRadar();
        assert.equal(calls.length, 3);
        assert.equal(display.jobs[0].error, 'offline');
        checkbox.change();
        assert.equal(calls.length, 3);
        simulateError = false;
        await refreshRadar(true);
        assert.equal(calls.length, 4);
        favorites.pop();
        await refreshRadar();
        assert.equal(calls.length, 4);
        assert.deepEqual(radarData.jobs, []);
      }
      check().catch((error) => { console.error(error); process.exitCode = 1; });
    """
    completed = subprocess.run([node, "-"], input=script, text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr


def test_permit_overview_shares_requests_and_filters_cached_quotas(app):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the permit overview.")
    request, *_ = app
    html = request()["body"]
    source = html[html.index("  function shownPermits("):html.index("  function permitLink(")]
    helpers = html[html.index("  function radarRange("):html.index("  function filterRadarResult(")]
    script = """
      const assert = require('node:assert/strict');
      const day = 86400000, today = () => '2027-01-01';
      const iso = (time) => new Date(time).toISOString().slice(0, 10);
      const favoritePermits = [{permit_id: '1', division_id: '10'}, {permit_id: '1', division_id: '11'},
        {permit_id: '2', division_id: '20'}];
      const permitAvailability = new Map(), permitDivisionsLoaded = new Set(), trailheadNames = new Map(), calls = [];
      let exploreKind = 'campground', browsePermit, permitWeeks = 4, permitRadarVersion = 0, permitRequest;
      let closePermitDetails, renders = 0, offline = false;
      const get = () => ({replaceChildren() {}}), skeleton = () => ({});
      const renderPermitRadar = () => renders++;
      async function api(action, _data, query) {
        calls.push({action, ...query});
        if (offline) throw new Error('offline');
        return action === 'permit_divisions' ? {divisions: [{id: '30', name: 'Pass'}]} : {days: []};
      }
    """ + helpers + source + """
      async function check() {
        await refreshPermitRadar();
        assert.equal(calls.length, 0);
        exploreKind = 'permit';
        await refreshPermitRadar();
        assert.deepEqual(calls.map(({permit_id}) => permit_id), ['1', '2']);
        assert.equal(calls[0].end_date, '2027-01-28');
        browsePermit = favoritePermits[0];
        permitWeeks = 2;
        await refreshPermitRadar(true);
        assert.equal(calls.length, 2);
        permitWeeks = 8;
        offline = true;
        await refreshPermitRadar();
        assert.equal(calls.length, 3);
        assert.equal(permitAvailability.get('1').error, 'offline');
        await refreshPermitRadar();
        assert.equal(calls.length, 3);
        offline = false;
        await refreshPermitRadar(true);
        assert.equal(calls.length, 4);
        browsePermit = {permit_id: '3'};
        await refreshPermitRadar();
        await refreshPermitRadar();
        assert.deepEqual(calls.slice(4).map(({action}) => action), ['permit_availability', 'permit_divisions']);
        assert.equal(trailheadNames.get('3:30'), 'Pass');

        const days = ['2027-01-01', '2027-01-03', '2027-01-20'].map((date) => ({date, divisions: [
          {division_id: '10', remaining: 1}, {division_id: '11', remaining: 4}]}));
        const dates = (permit, weekends, size) =>
          [...permitOpenings(permit, days, radarRange(today(), 2, weekends), size).keys()];
        assert.deepEqual(dates(favoritePermits[1], false, 2), ['2027-01-01', '2027-01-03']);
        assert.deepEqual(dates(favoritePermits[1], true, 2), ['2027-01-01']);
        assert.deepEqual(dates(favoritePermits[0], false, 2), []);
        assert.equal(permitOpenings({permit_id: '1'}, days, radarRange(today(), 2, false), 1).get('2027-01-01').length, 2);
      }
      check().catch((error) => { console.error(error); process.exitCode = 1; });
    """
    completed = subprocess.run([node, "-"], input=script, text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr


def test_activity_is_scoped_to_authenticated_user_and_shows_health(app):
    request, *_ = app
    health = {"state": "throttled", "status": 429, "retry_until": NOW + 300}
    entry = {"type": "permit", "title": "Permit opened", "message": "Open", "timestamp": "2026-01-01T00:00:00Z"}
    load = Mock(return_value=[entry])
    options = {"load_notifications_fn": load, "get_api_health_fn": Mock(return_value=health)}
    assert request(path="/prod/api/activity", auth=False, endpoint_options=options)["statusCode"] == 401
    load.assert_not_called()
    response = request(path="/prod/api/activity", endpoint_options=options)
    assert json.loads(response["body"]) == {"notifications": [entry], "api_health": health}
    load.assert_called_once_with("bucket", USER["id"])
    load.return_value = []
    assert json.loads(request(action="activity", endpoint_options=options)["body"])["notifications"] == []
    assert json.loads(request(action="searches", endpoint_options=options)["body"])["api_health"] == health
    load.side_effect = OSError
    assert request(action="activity", endpoint_options=options)["statusCode"] == 502


def test_settings_defaults_and_partial_updates(app):
    request, _, save, _, storage = app
    assert json.loads(request(action="searches")["body"])["settings"] == mini_app.SETTINGS_DEFAULTS
    response = request("POST", "settings", {
        "theme": "dark", "quiet_hours": {"enabled": False}, "default_group_size": 4,
        "notifications": {"api_alerts": False},
    })
    settings = json.loads(response["body"])["settings"]
    assert response["statusCode"] == 200
    assert settings == {"theme": "dark", "quiet_hours": {"enabled": False, "start_hour": 23, "end_hour": 6},
                        "default_group_size": 4, "notifications": {"api_alerts": False, "error_alerts": True}}
    assert storage["settings"] == settings and storage["searches"] == []
    save.return_value = False
    save.side_effect = None
    assert request("POST", "settings", {"theme": "system"})["statusCode"] == 500


@pytest.mark.parametrize("patch", [
    {"theme": "blue"}, {"default_group_size": True}, {"default_group_size": 0},
    {"quiet_hours": {"start_hour": 24}}, {"quiet_hours": "off"},
    {"notifications": {"error_alerts": 1}}, {"wrong": True},
])
def test_settings_reject_invalid_updates(app, patch):
    request, _, save, *_ = app
    assert request("POST", "settings", patch)["statusCode"] == 400
    save.assert_not_called()


def test_campground_lookup_filters_and_formats_results(app, monkeypatch):
    request, *_ = app
    rows = [
        {"entity_id": "2991", "entity_type": "recarea", "name": "Yosemite"},
        {"entity_id": "232447", "entity_type": "campground", "name": "Upper Pines",
         "parent_name": "Yosemite", "city": "Yosemite Valley", "state_code": "California"},
    ]
    upstream = Mock(side_effect=lambda *_args, **_kwargs: io.StringIO(json.dumps({"results": rows})))
    monkeypatch.setattr(mini_app, "urlopen", upstream)
    assert json.loads(request(action="campgrounds")["body"]) == {"results": []}
    upstream.assert_not_called()
    response = request(v2=True, path="/prod/api/campgrounds", query={"q": "Upper Pines"})
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"results": [{
        "id": "232447", "name": "Upper Pines", "parent_name": "Yosemite",
        "city": "Yosemite Valley", "state": "California",
        "url": "https://www.recreation.gov/camping/campgrounds/232447",
    }]}
    upstream_request = upstream.call_args.args[0]
    assert upstream_request.get_header("User-agent").startswith("Mozilla/")
    assert parse_qs(urlsplit(upstream_request.full_url).query) == {
        "q": ["Upper Pines"], "size": ["15"], "entity_type": ["campground"], "fq": ["entity_type:campground"],
    }
    upstream.side_effect = OSError
    assert request(action="campgrounds", query={"q": "Upper Pines"})["statusCode"] == 502


@pytest.mark.parametrize("query", ["232447", "https://www.recreation.gov/camping/campgrounds/232447/?tab=info"])
def test_direct_campground_match(monkeypatch, query):
    rows = [
        {"entity_type": "campground", "entity_id": "123", "name": "Wrong campground"},
        {"entity_type": "campground", "entity_id": "232447", "name": "Upper Pines"},
    ]
    upstream = Mock(side_effect=lambda *_args, **_kwargs: io.StringIO(json.dumps({"results": rows})))
    monkeypatch.setattr(mini_app, "urlopen", upstream)
    assert [row["name"] for row in mini_app.search_campgrounds(query, limit=1)] == ["Upper Pines"]
    upstream.side_effect = OSError
    assert [row["id"] for row in mini_app.search_campgrounds(query, limit=1)] == ["232447"]


@pytest.mark.parametrize(("query", "permit_id", "division_id"), [
    ("Mount Whitney", "233262", "512"), ("Fishhook Arete", "233262", "512"),
    ("Positive Vibrations", "445856", "8562"), ("Mosquito Flat", "233262", "451"),
    ("Bubbs Creek", "445857", "44585704"), ("Humboldt Toiyabe", "445856", "8562"),
    ("https://www.recreation.gov/permits/233260/registration", "233260", "166"),
])
def test_permit_lookup_matches_objectives_routes_and_permits(app, query, permit_id, division_id):
    request, load, *_ = app
    response = request(path="/prod/api/permits", query={"q": query}, v2=True)
    assert response["statusCode"] == 200
    assert any((permit["permit_id"], permit["division_id"]) == (permit_id, division_id)
               for permit in json.loads(response["body"])["results"])
    load.assert_not_called()


def test_permit_region_filters_overlapping_objectives_and_empty_results(app):
    request, *_ = app
    for region, expected in [(sierra_permits.EAST, ["233262"]), (sierra_permits.WEST, ["445857"]),
                             ("", ["233262", "445857"])]:
        result = request(action="permits", query={"q": "Charlotte Dome", "region": region})
        rows = json.loads(result["body"])["results"]
        assert [row["permit_id"] for row in rows] == expected
        if region:
            assert all(row["region"] == region for row in rows)
    for query in [{"q": "nothing matches"}, {"q": "233262", "region": sierra_permits.WEST}]:
        assert json.loads(request(action="permits", query=query)["body"]) == {"results": []}
    assert len(sierra_permits.search_permits(limit=2)) == 2


def test_permit_lookup_accepts_uncatalogued_ids(app):
    request, *_ = app
    lookup_content = Mock(return_value={"permit_name": "Another wilderness"})
    result = sierra_permits.search_permits("123456", fetch_permit_content=lookup_content)
    find_permits = Mock(return_value=result)
    response = request(action="permits", query={"q": "123456"}, endpoint_options={"find_permits": find_permits})
    lookup_content.assert_called_once_with("123456")
    find_permits.assert_called_once_with("123456", region="")
    assert json.loads(response["body"]) == {"results": [
        {"name": "Another wilderness", "permit_id": "123456", "permit_name": "Another wilderness"},
    ]}


def test_permit_divisions_reuses_shared_metadata_cache(app, monkeypatch):
    request, load, *_ = app
    cache = {}
    monkeypatch.setattr(sierra_permits.recgov, "_read", cache.get)
    monkeypatch.setattr(sierra_permits.recgov, "_write", cache.__setitem__)
    fetch_json = Mock(return_value={"payload": {
        "name": "Mt. Whitney",
        "divisions": {"166": {"name": "Mt. Whitney Trail (Overnight)"}, "406": {}, "789": {"name": " Trail "}},
    }})

    def find(permit_id):
        return sierra_permits.fetch_permit_divisions(permit_id, fetch_json_fn=fetch_json)

    for permit_id in ("https://www.recreation.gov/permits/233260", "233260"):
        response = request(path="/prod/api/permit_divisions", query={"permit_id": permit_id},
                           endpoint_options={"find_permit_divisions": find})
        assert response["statusCode"] == 200
        assert json.loads(response["body"]) == {
            "permit_id": "233260", "permit_name": "Mt. Whitney", "divisions": [
                {"id": "166", "name": "Mt. Whitney Trail (Overnight)"}, {"id": "406", "name": "406"},
                {"id": "789", "name": "Trail"},
            ],
        }
    assert fetch_json.call_count == 1
    assert fetch_json.call_args.args[0].full_url == "https://www.recreation.gov/api/permitcontent/233260"
    assert list(cache) == ["metadata/permit-233260.json"]
    load.assert_not_called()


def test_permit_endpoint_validation_and_fallback(app, monkeypatch):
    request, *_ = app
    unavailable = Mock(side_effect=OSError("offline"))
    monkeypatch.setattr(mini_app, "fetch_json", unavailable)
    response = request(action="permit_divisions", query={"permit_id": "445856"})
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["divisions"] == [
        {"id": "8562", "name": "Little Slide Canyon"}, {"id": "8561", "name": "Robinson Creek"},
    ]
    assert request(action="permit_divisions", query={"permit_id": "123456"})["statusCode"] == 502
    assert request(action="permit_divisions")["statusCode"] == 400
    assert request(action="permit_divisions", query={"permit_id": "not a permit"})["statusCode"] == 400
    for action in ("permits", "permit_divisions"):
        response = request("POST", action)
        assert response["statusCode"] == 405
        assert response["headers"]["Allow"] == "GET"
    assert request(action="permits", query={"q": "123456"})["statusCode"] == 502
    assert unavailable.call_count == 3


def test_search_lifecycle(app, valid_search):
    request, load, save, check, storage = app
    first = request(action="searches")
    assert first["statusCode"] == 200
    assert json.loads(first["body"]) == {
        "searches": [], "archived_searches": [], "favorites": [], "user": USER,
        "favorite_weekend_alerts": {"enabled": False, "weeks": 12},
        "favorite_permits": [],
        "favorite_permit_weekend_alerts": {"enabled": False, "weeks": 12, "group_size": 2},
        "settings": mini_app.SETTINGS_DEFAULTS, "api_health": mini_app.recgov.get_api_health(),
        "is_admin": True, "limits": {"max_searches": 5, "max_favorites": 10},
    }
    load.assert_called_once_with("bucket", USER["id"])

    added = request("POST", "searches", valid_search)
    assert added["statusCode"] == 201
    search = json.loads(added["body"])["search"]
    assert search == {
        "name": "Upper Pines", "enabled": True, "parks": ["232447"],
        "start_date": valid_search["start_date"], "end_date": valid_search["end_date"],
        "campsite_type": None, "campsite_ids": [], "nights": 3, "weekends_only": False,
        "allow_mixed_sites": False,
        "priority": "normal", "created_at": search["created_at"], "last_availability_state": None,
    }
    assert storage == {"version": "1.0", "searches": [search]}
    assert json.loads(request(action="searches")["body"])["searches"] == [search]
    assert request("POST", "searches", {**valid_search, "name": "upPER pines"})["statusCode"] == 409
    assert save.call_count == 1

    toggled = request("POST", body={"name": "upper pines"}, path="/prod/api/toggle", v2=True)
    assert toggled["statusCode"] == 200
    assert json.loads(toggled["body"])["searches"] == [{**search, "enabled": False}]
    assert request("POST", "toggle", {"name": "not found"})["statusCode"] == 404
    assert request("POST", "delete", {"name": "not found"})["statusCode"] == 404

    assert json.loads(request("POST", "check")["body"]) == {"ok": True, "results": []}
    check.assert_called_once_with(USER["id"], TOKEN, "bucket", USER["id"])
    removed = request("POST", "delete", {"name": "UPPER PINES"})
    assert removed["statusCode"] == 200
    assert json.loads(removed["body"]) == {"searches": []}
    assert storage["searches"] == []


def test_weekend_drops_switch_is_off_and_editable_with_release_reminders_off(app):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the weekend drops switch.")
    request, *_ = app
    html = request()["body"]
    controls = html[html.index("  function syncPermitReminderControls("):
                    html.index("  async function loadPermitReminders(")]
    script = """
      const assert = require('node:assert/strict');
      const inputs = new Map();
      const get = (id) => {
        if (!inputs.has(id)) inputs.set(id, {querySelectorAll: () => [], replaceChildren() {}});
        return inputs.get(id);
      };
      let busy = false, permitRemindersLoading = false, permitReminders;
      const element = () => ({});
    """ + controls + """
      const weekend = get('permit-reminders-weekends');
      syncPermitReminderControls();
      assert.equal(weekend.disabled, true);
      permitReminders = {enabled: false, weekend_drops: true, targets: [], permits: []};
      renderPermitReminders();
      assert.equal(weekend.disabled, false);
      assert.equal(weekend.checked, false);
      permitReminders.enabled = true;
      renderPermitReminders();
      assert.equal(weekend.checked, true);
      busy = true;
      syncPermitReminderControls();
      assert.equal(weekend.disabled, true);
    """
    completed = subprocess.run([node, "-"], input=script, text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr

    payload = {"action": "settings", "weekend_drops": False}
    assert request("POST", "permit_reminders", payload)["statusCode"] == 200
    saved = json.loads(request(action="permit_reminders")["body"])
    assert saved["enabled"] is False
    assert saved["weekend_drops"] is False


def test_turning_on_weekend_drops_enables_release_reminders(app):
    request, _, _, _, storage = app
    storage["favorite_permits"] = [
        {"id": "233262", "permit_id": "233262", "name": "Inyo Wilderness"},
    ]
    assert json.loads(request(action="permit_reminders")["body"])["enabled"] is False

    response = request("POST", "permit_reminders", {"action": "settings", "weekend_drops": True})
    assert response["statusCode"] == 200
    state = json.loads(request(action="permit_reminders")["body"])
    assert json.loads(response["body"]) == state
    assert state["enabled"] is True
    assert state["weekend_drops"] is True
    assert matching_releases(storage, date(2026, 5, 1)) == {
        "233262": {"6-month rolling": {date(2026, 10, 31)}, "2-week walk-up": {date(2026, 5, 15)}},
    }

    response = request("POST", "permit_reminders", {"action": "settings", "weekend_drops": False})
    assert response["statusCode"] == 200
    state = json.loads(response["body"])
    assert state["enabled"] is True
    assert state["weekend_drops"] is False
    assert matching_releases(storage, date(2026, 5, 1)) == {}


def test_permit_reminder_settings_and_target_lifecycle(app):
    request, _, save, _, storage = app
    storage["favorite_permits"] = [
        {"id": "876543:52", "permit_id": "876543", "division_id": "52",
         "name": "Favorite trailhead", "permit_name": "Favorite Wilderness"},
    ]
    state = json.loads(request(action="permit_reminders")["body"])
    assert state["enabled"] is False
    assert state["weekend_drops"] is True
    assert state["targets"] == []
    assert state["min_entry_date"] == "2026-01-02"
    names = {permit["permit_id"]: permit["name"] for permit in state["permits"]}
    assert names["876543"] == "Favorite Wilderness"
    assert names["445859"] == "Yosemite National Park Wilderness Permits"
    assert "233260" not in names and names["445860"] == "Mt. Whitney"
    save.assert_not_called()

    def change(**data):
        response = request("POST", "permit_reminders", data)
        assert response["statusCode"] == 200, response
        return json.loads(response["body"])

    assert change(action="settings", enabled=True)["enabled"] is True
    assert change(action="settings", weekend_drops=False)["weekend_drops"] is False
    assert storage["permit_release_reminders"] is True
    assert storage["permit_reminder_weekend_drops"] is False
    storage["permit_target_reminders"] = [{"permit_id": "445859", "entry_date": "2025-12-31"}]
    add = {"action": "add", "permit_id": "876543", "entry_date": "2026-07-17"}
    target = {"permit_id": "876543", "entry_date": "2026-07-17", "permit_name": "Favorite Wilderness"}
    assert change(**add)["targets"] == [target]
    assert storage["permit_target_reminders"] == [target]
    assert change(**add)["targets"] == [target]
    storage["favorite_permits"] = []
    assert change(**{**add, "action": "remove"})["targets"] == []
    assert storage["permit_target_reminders"] == []


@pytest.mark.parametrize("data", [
    {"action": "settings", "enabled": "on"},
    {"action": "settings", "weekend_drops": 1},
    {"action": "add", "permit_id": "445859", "entry_date": "2026-01-01"},
    {"action": "add", "permit_id": "445859", "entry_date": "2026-2-30"},
    {"action": "add", "permit_id": "123456", "entry_date": "2026-07-17"},
    {"action": "remove", "permit_id": "445859"},
    {"action": "unknown"},
])
def test_permit_reminders_reject_invalid_updates(app, data):
    request, _, save, *_ = app
    assert request("POST", "permit_reminders", data)["statusCode"] == 400
    save.assert_not_called()


@pytest.mark.parametrize(("today", "hour", "permit_id", "entry", "expected"), [
    (date(2026, 1, 1), 12, "445859", "2026-01-04", 400),
    (date(2026, 1, 1), 12, "445859", "2026-01-08", 400),
    (date(2026, 1, 1), 6, "445859", "2026-01-08", 200),
    (date(2026, 6, 25), 12, "233262", "2026-07-15", 200),
    (date(2026, 6, 25), 12, "445856", "2026-06-27", 400),
    (date(2026, 1, 1), 12, "233262", "2026-04-30", 400),
    (date(2026, 2, 28), 12, "445857", "2026-08-31", 200),
    (date(2026, 3, 1), 12, "445857", "2026-08-31", 400),
    (date(2026, 4, 23), 12, "445860", "2026-07-15", 400),
    (date(2026, 4, 21), 12, "445860", "2026-07-15", 200),
])
def test_target_date_requires_upcoming_release(app, monkeypatch, today, hour, permit_id, entry, expected):
    request, _, save, _, storage = app
    now = datetime(today.year, today.month, today.day, hour, tzinfo=mini_app.recgov.PACIFIC)
    monkeypatch.setattr(mini_app.recgov, "now", lambda: now)

    response = request("POST", "permit_reminders", {"action": "add", "permit_id": permit_id, "entry_date": entry})

    assert response["statusCode"] == expected
    if expected == 400:
        assert json.loads(response["body"])["error"] == (
            "No upcoming release window for this permit and entry date. Choose another date."
        )
        save.assert_not_called()
    else:
        assert storage["permit_target_reminders"][0]["entry_date"] == entry
        save.assert_called_once()


def test_searches_includes_archived_searches(app):
    request, _, _, _, storage = app
    archived = {"name": "Past trip", "enabled": False, "archived_at": "2025-05-10T00:00:00"}
    storage["archived_searches"] = [archived]
    assert json.loads(request(action="searches")["body"]) == {
        "searches": [], "archived_searches": [archived], "favorites": [], "user": USER,
        "favorite_weekend_alerts": {"enabled": False, "weeks": 12},
        "favorite_permits": [],
        "favorite_permit_weekend_alerts": {"enabled": False, "weeks": 12, "group_size": 2},
        "settings": mini_app.SETTINGS_DEFAULTS, "api_health": mini_app.recgov.get_api_health(),
        "is_admin": True, "limits": {"max_searches": 5, "max_favorites": 10},
    }


def test_update_campground_search(app, valid_search):
    request, _, save, _, storage = app
    existing = mini_app.new_search(valid_search, valid_search["name"])
    existing.update(enabled=False, last_availability_state={"has_sites": True}, priority="high")
    storage["searches"] = [existing]
    dates = {
        "start_date": (date.fromisoformat(existing["start_date"]) + timedelta(days=7)).isoformat(),
        "end_date": (date.fromisoformat(existing["end_date"]) + timedelta(days=7)).isoformat(),
    }
    update = {"original_name": "upper pines", "name": "Yosemite", "parks": [
        "232471", "https://www.recreation.gov/camping/campgrounds/232447", "232471",
    ], **dates, "nights": 2, "weekends_only": True, "allow_mixed_sites": True}
    response = request("POST", path="/api/update", body=update)
    expected = {
        **existing, "name": "Yosemite", "parks": ["232471", "232447"], **dates, "nights": 2,
        "weekends_only": True, "allow_mixed_sites": True, "last_availability_state": None,
    }
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"search": expected, "searches": [expected]}
    assert existing["last_availability_state"] == {"has_sites": True}
    fallback = request("POST", "update", {"name": "Yosemite", "park_id": "42"})
    assert json.loads(fallback["body"])["search"]["parks"] == ["42"]
    assert storage["searches"][0]["created_at"] == existing["created_at"]
    assert save.call_count == 2


@pytest.mark.parametrize("cleared_nights", [None, ""])
@pytest.mark.parametrize("days, weekends_only, expected_nights", [
    (1, False, 1), (5, False, 5), (1, True, 1), (5, True, 2),
])
def test_update_resets_cleared_nights(app, valid_search, cleared_nights, days, weekends_only, expected_nights):
    request, _, _, _, storage = app
    existing = mini_app.new_search({**valid_search, "nights": 3}, valid_search["name"])
    storage["searches"] = [existing]
    end = date.fromisoformat(existing["start_date"]) + timedelta(days=days)
    response = request("POST", "update", {
        "original_name": existing["name"], "end_date": end.isoformat(),
        "weekends_only": weekends_only, "nights": cleared_nights,
    })
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["search"]["nights"] == expected_nights
    assert storage["searches"][0]["nights"] == expected_nights


def test_update_permit_search(app, valid_search):
    request, _, _, _, storage = app
    dates = {key: valid_search[key] for key in ("start_date", "end_date")}
    end = date.fromisoformat(dates["end_date"]) + timedelta(days=7)
    existing = mini_app.new_search({**dates, "search_type": "permit", "permit_id": "445856",
                                    "division_ids": ["8562"]}, "Hulk")
    storage["searches"] = [existing]
    response = request("POST", "update", {
        "original_name": "Hulk", "permit_id": "233262", "division_ids": ["451"],
        "group_size": 4, "weekends_only": True, "end_date": end.isoformat(),
    })
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["search"] == {
        **existing, "permits": ["233262"], "division_ids": ["451"], "group_size": 4,
        "weekends_only": True, "end_date": end.isoformat(),
    }


def test_update_can_keep_the_original_start_date_of_an_ongoing_search(app, valid_search):
    request, _, save, _, storage = app
    existing = mini_app.new_search(valid_search, valid_search["name"])
    start = date.fromisoformat(existing["start_date"]) - timedelta(days=7)
    storage["searches"] = [{**existing, "start_date": start.isoformat()}]
    response = request("POST", "update", {"name": existing["name"], "nights": 2})
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["search"]["start_date"] == start.isoformat()
    assert request("POST", "update", {
        "name": existing["name"], "start_date": (start - timedelta(days=1)).isoformat(),
    })["statusCode"] == 400
    assert save.call_count == 1


def test_update_rejects_duplicate_missing_and_invalid_searches(app, valid_search):
    request, _, save, _, storage = app
    first = mini_app.new_search(valid_search, valid_search["name"])
    storage["searches"] = [first, {**first, "name": "Other"}]
    for change, status in [
        ({"original_name": first["name"], "name": "oThEr"}, 409),
        ({"original_name": "missing"}, 404),
        ({"original_name": first["name"], "parks": []}, 400),
        ({}, 400),
    ]:
        assert request("POST", "update", change)["statusCode"] == status
    save.assert_not_called()
    assert storage["searches"][0] == first
    save.return_value = False
    save.side_effect = None
    assert request("POST", "update", {"name": first["name"]})["statusCode"] == 500


def test_create_deduplicates_campgrounds(app, valid_search):
    request, *_ = app
    response = request("POST", "searches", {**valid_search, "parks": ["42", "43", 42]})
    assert response["statusCode"] == 201
    assert json.loads(response["body"])["search"]["parks"] == ["42", "43"]


def test_permit_availability_calendar_filters_and_fills_days(app, monkeypatch):
    request, load, _, _, _ = app
    fetch = Mock(return_value={
        "8561": {"2026-07-03": 4, "2026-07-04": 1, "2026-07-05": 4},
        "8562": {"2026-07-03": 2, "2026-07-05": 4},
    })
    monkeypatch.setattr(mini_app.RecreationClient, "get_permit_availability", fetch)
    query = {"permit_id": "https://www.recreation.gov/permits/445856", "division_id": "8562",
             "start_date": "2026-07-02", "end_date": "2026-07-05", "group_size": "2",
             "weekends_only": "true"}
    response = request(path="/api/permit_availability", query=query)
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {
        "permit_id": "445856", "division_id": "8562", "start_date": "2026-07-02",
        "end_date": "2026-07-05",
        "days": [
            {"date": "2026-07-03", "open_count": 1, "divisions": [{"division_id": "8562", "remaining": 2}]},
            {"date": "2026-07-04", "open_count": 0, "divisions": []},
        ],
        "total_open_days": 1, "permit_url": "https://www.recreation.gov/permits/445856",
    }
    fetch.assert_called_once_with("445856", datetime(2026, 7, 2), datetime(2026, 7, 5))
    response = request(action="permit_availability", query={
        **query, "division_id": "", "start_date": "2026-07-03", "end_date": "2026-07-03",
    })
    assert json.loads(response["body"])["days"][0]["open_count"] == 2
    load.assert_not_called()


def test_permit_availability_empty_invalid_and_upstream_error(app):
    request, *_ = app
    fetch = Mock(side_effect=mini_app.RecreationRequestError(429, "Rate limited"))
    options = {"fetch_permit_available": fetch}
    query = {"permit_id": "445856", "start_date": "2026-07-03", "end_date": "2026-07-04"}
    for change in ({"permit_id": ""}, {"division_id": "x"}, {"group_size": "0"},
                   {"end_date": "2026-07-02"}):
        assert request(action="permit_availability", query={**query, **change},
                       endpoint_options=options)["statusCode"] == 400
    fetch.assert_not_called()
    assert request(action="permit_availability", query=query, endpoint_options=options)["statusCode"] == 502
    empty = mini_app.fetch_permit_availability_calendar("445856", "2026-07-05", "2026-07-05",
                                                       weekends_only=True, fetch_permit_avail=lambda *_: {})
    assert empty["days"] == []
    assert empty["total_open_days"] == 0


def test_favorite_permits_lifecycle(app):
    request, _, save, _, storage = app
    hulk = {"permit_id": "445856", "division_id": "8562", "name": "Incredible Hulk",
            "division_name": "Little Slide Canyon", "permit_name": "Humboldt-Toiyabe Wilderness",
            "trailhead": "Twin Lakes", "region": "Eastern Sierra"}
    favorite = {**hulk, "id": "445856:8562"}
    wild = {"permit_id": "233262", "name": "Inyo"}
    response = request("POST", "favorite_permits", {"action": "add", "permit": hulk})
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"favorite_permits": [favorite]}
    response = request("POST", "favorite_permits", {"action": "add_many", "permits": [hulk, wild, wild]})
    assert json.loads(response["body"])["favorite_permits"] == [
        favorite, {**wild, "id": "233262", "division_id": None},
    ]
    assert json.loads(request(action="searches")["body"])["favorite_permits"] == storage["favorite_permits"]
    too_many = [{"permit_id": str(i), "name": "Permit"} for i in range(11)]
    for payload in ({"action": "add_many", "permits": too_many}, {"action": "add", "permit": {}},
                    {"action": "remove", "id": "bad"}):
        assert request("POST", "favorite_permits", payload)["statusCode"] == 400
    assert save.call_count == 2
    storage["favorite_permit_weekend_alerts"] = {
        "enabled": True, "last_availability_states": {"445856": {"has_sites": True}, "233262": {}},
    }
    assert request("POST", "favorite_permits", {"action": "remove", "id": favorite["id"]})["statusCode"] == 200
    assert storage["favorite_permit_weekend_alerts"]["last_availability_states"] == {"233262": {}}
    response = request("POST", "favorite_permits", {"action": "remove", "permit_id": "233262"})
    assert json.loads(response["body"]) == {"favorite_permits": []}


@pytest.mark.parametrize("division_id", ["8562", None])
def test_removing_favorite_permit_preserves_other_trailheads(app, division_id):
    request, _, _, _, storage = app
    permit_id = "445856"
    removed = {"permit_id": permit_id, "division_id": division_id, "name": "Incredible Hulk"}
    remaining = {"permit_id": permit_id, "division_id": "85621", "name": "Other trailhead"}
    assert request("POST", "favorite_permits", {
        "action": "add_many", "permits": [removed, remaining],
    })["statusCode"] == 200
    remaining_date = "85621:2026-07-04"
    state = {
        "has_sites": True, "site_count": 2,
        "favorite_permit_dates": ["8562:2026-07-03", remaining_date],
    }
    unrelated = {"has_sites": False}
    storage["favorite_permit_weekend_alerts"] = {
        "enabled": True, "last_availability_states": {permit_id: state, "233262": unrelated},
    }
    response = request("POST", "favorite_permits", {
        "action": "remove", "permit_id": permit_id, "division_id": division_id,
    })
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {
        "favorite_permits": [{**remaining, "id": "445856:85621"}],
    }
    expected = {"233262": unrelated}
    if division_id:
        expected[permit_id] = {**state, "favorite_permit_dates": [remaining_date]}
    assert storage["favorite_permit_weekend_alerts"]["last_availability_states"] == expected


def test_favorite_permit_alert_settings(app):
    request, _, save, _, storage = app
    assert request("POST", "favorite_permit_alerts", {"enabled": True})["statusCode"] == 200
    settings = {"enabled": True, "weeks": 12, "group_size": 2}
    assert storage["favorite_permit_weekend_alerts"] == settings
    storage["favorite_permit_weekend_alerts"]["last_availability_states"] = {"445856": {"has_sites": True}}
    assert request("POST", "favorite_permit_alerts", settings)["statusCode"] == 200
    assert "last_availability_states" in storage["favorite_permit_weekend_alerts"]
    response = request("POST", "favorite_permit_alerts", {**settings, "group_size": 3})
    assert json.loads(response["body"]) == {"favorite_permit_weekend_alerts": {**settings, "group_size": 3}}
    for invalid in ({"enabled": 1}, {"weeks": 0}, {"weeks": 25}, {"group_size": 0}, {"group_size": True}):
        assert request("POST", "favorite_permit_alerts", {**settings, **invalid})["statusCode"] == 400
    assert save.call_count == 3


def test_campground_availability_across_months(app, monkeypatch):
    request, *_ = app
    seen = set()

    def upstream(req, timeout):
        url = urlsplit(req.full_url)
        assert url.path.endswith("/campground/232447/month")
        month = parse_qs(url.query)["start_date"][0]
        seen.add(month)
        dates = {"2027-01-31T00:00:00Z": "Available"} if "-01-01" in month else {
            "2027-02-01T00:00:00Z": "Available", "2027-02-02T00:00:00Z": "Reserved",
        }
        return io.StringIO(json.dumps({"campsites": {"12": {
            "availabilities": dates, "site": "A12", "loop": "A", "campsite_type": "TENT", "max_num_people": 6,
        }}}))

    monkeypatch.setattr(mini_app, "urlopen", upstream)
    request.fetch_available.side_effect = mini_app.fetch_campground_availability
    query = {"park_id": "232447", "start_date": "2027-01-31", "end_date": "2027-02-03"}
    response = request(action="availability", query=query)
    assert response["statusCode"] == 200
    result = json.loads(response["body"])
    assert seen == {"2027-01-01T00:00:00.000Z", "2027-02-01T00:00:00.000Z"}
    assert result["days"] == [
        {"date": "2027-01-31", "open_count": 1}, {"date": "2027-02-01", "open_count": 1},
        {"date": "2027-02-02", "open_count": 0},
    ]
    assert result["total_open_sites"] == 1
    assert result["sites"][0]["stretches"] == [{"start": "2027-01-31", "end": "2027-02-02", "nights": 2}]
    assert result["sites"][0]["booking_url"] == "https://www.recreation.gov/camping/campsites/12"
    weekend = request(action="availability", query={**query, "weekends_only": "true"})
    assert json.loads(weekend["body"])["sites"] == []
    assert request(action="availability", query={**query, "end_date": "2027-05-01"})["statusCode"] == 200
    request.fetch_available.side_effect = OSError
    assert request(action="availability", query=query)["statusCode"] == 502


def test_favorites_add_remove_and_list(app):
    request, _, save, *_ = app
    park = {"id": "232447", "name": "Upper Pines", "state": "CA"}
    data = {"action": "add", "park": park}
    assert request("POST", "favorites", {"action": "add", "park": {}})["statusCode"] == 400
    save.assert_not_called()
    assert json.loads(request("POST", "favorites", data)["body"]) == {"favorites": [park]}
    assert json.loads(request("POST", "favorites", data)["body"]) == {"favorites": [park]}
    assert json.loads(request(action="searches")["body"])["favorites"] == [park]
    removed = request("POST", "favorites", {"action": "remove", "park_id": park["id"]})
    assert json.loads(removed["body"]) == {"favorites": []}


def test_seven_calendar_months_and_full_site_details(app):
    request, *_ = app
    fetch_month = Mock(return_value={
        str(site): {"availabilities": {"2027-08-01T00:00:00Z": "Available"}}
        for site in range(1, 42)
    })
    request.fetch_available.side_effect = lambda *args, **kwargs: mini_app.fetch_campground_availability(
        *args, **kwargs, fetch_month=fetch_month,
    )
    query = {"park_id": "232447", "start_date": "2027-02-20", "end_date": "2027-09-01"}
    result = json.loads(request(action="availability", query=query)["body"])
    assert result["total_open_sites"] == 41
    assert len(result["sites"]) == 40
    assert result["days"][-31] == {"date": "2027-08-01", "open_count": 41}
    assert fetch_month.call_count == 7
    result = json.loads(request(action="availability", query={**query, "include_all_sites": "true"})["body"])
    assert len(result["sites"]) == 41
    rejected = request(action="availability", query={**query, "end_date": "2027-09-02"})
    assert rejected["statusCode"] == 400
    assert "seven calendar months" in json.loads(rejected["body"])["error"]


def test_favorites_add_many_is_atomic_and_skips_duplicate_ids(app):
    request, _, save, _, storage = app
    park = {"id": "232447", "name": "Upper Pines"}
    storage["favorites"] = [park]
    second = {"id": "232471", "name": "Jumbo Rocks"}
    third = {"id": "232472", "name": "Indian Cove"}
    assert request("POST", "favorites", {"action": "add_many", "parks": [second, {}]})["statusCode"] == 400
    assert request("POST", "favorites", {"action": "add_many", "parks": second})["statusCode"] == 400
    too_many = [{"id": str(i), "name": "Campground"} for i in range(100, 112)]
    assert request("POST", "favorites", {"action": "add_many", "parks": too_many})["statusCode"] == 400
    save.assert_not_called()
    assert storage["favorites"] == [park]
    added = request("POST", "favorites", {"action": "add_many", "parks": [park, second, second, third]})
    assert json.loads(added["body"]) == {"favorites": [park, second, third]}
    save.assert_called_once()
    empty = request("POST", "favorites", {"action": "add_many", "parks": []})
    assert json.loads(empty["body"]) == {"favorites": [park, second, third]}


def test_favorite_alert_settings_lifecycle(app):
    request, _, save, _, storage = app
    assert request("GET", "favorite_alerts")["statusCode"] == 405
    assert request("POST", "favorite_alerts", {"enabled": True}, auth=False)["statusCode"] == 401
    for invalid in ({}, {"enabled": 1}, *(
        {"enabled": True, "weeks": weeks} for weeks in (0, 25, True, "12", 2.5)
    )):
        assert request("POST", "favorite_alerts", invalid)["statusCode"] == 400
    save.assert_not_called()
    enabled = request("POST", "favorite_alerts", {"enabled": True, "weeks": 24})
    assert json.loads(enabled["body"]) == {"favorite_weekend_alerts": {"enabled": True, "weeks": 24}}
    assert json.loads(request(action="searches")["body"])["favorite_weekend_alerts"] == storage["favorite_weekend_alerts"]
    storage["favorite_weekend_alerts"]["last_availability_state"] = {"has_sites": True}
    request("POST", "favorite_alerts", {"enabled": True})
    assert storage["favorite_weekend_alerts"]["last_availability_state"] == {"has_sites": True}
    disabled = request("POST", "favorite_alerts", {"enabled": False})
    assert json.loads(disabled["body"]) == {"favorite_weekend_alerts": {"enabled": False, "weeks": 24}}
    save.side_effect = None
    save.return_value = False
    assert request("POST", "favorite_alerts", {"enabled": True})["statusCode"] == 500


def test_check_returns_live_results_and_handles_upstream_errors(app, valid_search):
    request, _, _, notify, _ = app
    request("POST", "searches", valid_search)
    request("POST", "searches", {**valid_search, "name": "Paused search"})
    request("POST", "toggle", {"name": "Paused search"})
    results = json.loads(request("POST", "check", {})["body"])["results"]
    assert [(row["name"], row["park_id"]) for row in results] == [("Upper Pines", "232447")]
    notify.assert_called_once_with(USER["id"], TOKEN, "bucket", USER["id"])
    notify.reset_mock()
    request.fetch_available.side_effect = OSError
    named = json.loads(request("POST", "check", {"name": "Paused search"})["body"])
    notify.assert_not_called()
    assert named["ok"]
    assert named["results"][0]["name"] == "Paused search"
    assert named["results"][0]["error"] == mini_app.AVAILABILITY_ERROR


@pytest.mark.parametrize("permit_id, options", [
    (233262, {}),
    ("233262", {}),
    ("https://www.recreation.gov/permits/233262/registration?date=2027-07-10",
     {"division_ids": ["10", "11"], "group_size": 4}),
])
def test_create_and_list_permit_search(app, valid_search, permit_id, options):
    request, _, _, _, _ = app
    start = valid_search["start_date"]
    response = request("POST", "searches", {
        "name": "Wilderness trip", "search_type": "permit", "permit_id": permit_id,
        "start_date": start, "end_date": start, **options,
    })
    assert response["statusCode"] == 201
    search = json.loads(response["body"])["search"]
    assert search == {
        "name": "Wilderness trip", "search_type": "permit", "permits": ["233262"],
        "division_ids": options.get("division_ids", []), "group_size": options.get("group_size", 1),
        "start_date": start, "end_date": start, "enabled": True,
        "created_at": search["created_at"], "last_availability_state": None,
    }
    assert json.loads(request(action="searches")["body"])["searches"] == [search]


@pytest.mark.parametrize("weekends_only", [True, False])
def test_permit_search_preserves_explicit_weekends_only(app, valid_search, weekends_only):
    request, *_ = app
    start = date.fromisoformat(valid_search["start_date"])
    friday = (start + timedelta(days=(4 - start.weekday()) % 7)).isoformat()
    valid_search.update(start_date=friday, end_date=friday)
    response = request("POST", "searches", {
        **valid_search, "search_type": "permit", "permit_id": "233262", "weekends_only": weekends_only,
    })
    assert response["statusCode"] == 201
    assert json.loads(request(action="searches")["body"])["searches"][0]["weekends_only"] is weekends_only


@pytest.mark.parametrize("duration", [0, 4])
def test_weekends_only_permit_search_requires_friday_or_saturday(app, valid_search, duration):
    request, _, save, *_ = app
    start = date.fromisoformat(valid_search["start_date"])
    sunday = start + timedelta(days=(6 - start.weekday()) % 7)
    payload = {
        **valid_search, "search_type": "permit", "permit_id": "233262", "weekends_only": True,
        "start_date": sunday.isoformat(), "end_date": (sunday + timedelta(days=duration)).isoformat(),
    }
    response = request("POST", "searches", payload)
    assert response["statusCode"] == 400
    assert json.loads(response["body"]) == {
        "error": "Weekends-only permit searches must include at least one Friday or Saturday.",
    }
    save.assert_not_called()
    assert request("POST", "searches", {**payload, "weekends_only": False})["statusCode"] == 201


def test_sunday_this_weekend_preset_clears_permit_weekends_only(app):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the inline date preset script.")
    request, *_ = app
    html = request()["body"]
    set_preset = html[html.index("  function setPreset("):html.index("  function setKind(")]
    script = """
      const assert = require('node:assert/strict');
      const day = 86400000, kind = 'permit', today = () => '2027-01-03';
      const iso = (time) => new Date(time).toISOString().slice(0, 10);
      const start = {}, end = {}, weekends = {checked: true}, presets = [];
      const get = (id) => { assert.equal(id, 'permit-weekends'); return weekends; };
      const monthAt = () => 0, dateSummary = () => {}, nightSummary = () => {};
      let calendarMonth, pickingEnd;
    """ + set_preset + """
      setPreset('next-weekend');
      assert.equal(weekends.checked, true);
      assert.equal(start.value, '2027-01-08');
      setPreset('this-weekend');
      assert.equal(start.value, '2027-01-03');
      assert.equal(end.value, '2027-01-03');
      assert.equal(weekends.checked, false);
    """
    completed = subprocess.run([node, "-"], input=script, text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("key, value", [
    ("permit_id", None), ("permit_id", "https://example.com/permits/1"), ("permit_id", True),
    ("division_ids", "10,11"), ("division_ids", ["10", 11]), ("division_ids", ["invalid"]),
    ("group_size", 0), ("group_size", True), ("group_size", 1.5), ("group_size", "2"),
    ("end_date", "2020-01-01"),
    ("weekends_only", "true"), ("weekends_only", 1),
])
def test_invalid_permit_search(app, valid_search, key, value):
    request, _, save, _, _ = app
    response = request("POST", "searches", {
        **valid_search, "search_type": "permit", "permit_id": "233262", key: value,
    })
    assert response["statusCode"] == 400
    save.assert_not_called()


def test_toggle_and_delete_preserve_spacing_in_existing_names(app):
    request, _, _, _, storage = app
    plain, spaced = {"name": "Upper Pines", "enabled": True}, {"name": " Upper Pines ", "enabled": True}
    storage["searches"] = [plain, spaced]

    toggled = request("POST", "toggle", {"name": " upper pines "})
    assert toggled["statusCode"] == 200
    assert json.loads(toggled["body"])["searches"] == [plain, {**spaced, "enabled": False}]
    removed = request("POST", "delete", {"name": " UPPER PINES "})
    assert removed["statusCode"] == 200
    assert json.loads(removed["body"])["searches"] == [plain]
    for action in ("toggle", "delete"):
        assert request("POST", action, {"name": " "})["statusCode"] == 400


def test_create_search_with_mixed_sites_enabled(app, valid_search):
    request, _, _, _, storage = app
    response = request("POST", "searches", {**valid_search, "allow_mixed_sites": True})
    assert response["statusCode"] == 201
    assert json.loads(response["body"])["search"]["allow_mixed_sites"] is True
    assert storage["searches"][0]["allow_mixed_sites"] is True


def test_toggle_mixed_sites_on_existing_search_preserves_spacing(app):
    request, _, _, _, storage = app
    plain = {"name": "Upper Pines", "enabled": True}
    spaced = {"name": " Upper Pines ", "enabled": False}
    storage["searches"] = [plain, spaced]

    enabled = request("POST", "toggle_mixed_sites", {"name": " upper pines "})
    assert enabled["statusCode"] == 200
    assert json.loads(enabled["body"])["searches"] == [plain, {**spaced, "allow_mixed_sites": True}]
    disabled = request("POST", body={"name": " UPPER PINES "}, path="/prod/api/toggle_mixed_sites", v2=True)
    assert disabled["statusCode"] == 200
    assert json.loads(disabled["body"])["searches"] == [plain, {**spaced, "allow_mixed_sites": False}]
    assert request("POST", "toggle_mixed_sites", {"name": "missing"})["statusCode"] == 404


def test_search_accepts_parks_nights_weekends_and_base64_body(app, valid_search):
    request, *_ = app
    data = {**valid_search, "parks": [232447, "https://recreation.gov/camping/campgrounds/232448"],
            "nights": 2, "weekends_only": True, "park_name": "Optional display name"}
    response = mini_app.handle_mini_app_request({
        "rawPath": "/api/searches", "requestContext": {"http": {"method": "POST"}},
        "headers": {"X-Telegram-Init-Data": signed_data()},
        "body": base64.b64encode(json.dumps(data).encode()).decode(), "isBase64Encoded": True,
    }, TOKEN, "bucket", app[1], app[2])
    assert response["statusCode"] == 201
    search = json.loads(response["body"])["search"]
    assert (search["parks"], search["nights"], search["weekends_only"]) == (["232447", "232448"], 2, True)
    assert request("POST", "check")["statusCode"] == 200


@pytest.mark.parametrize(("extra", "duration", "expected"), [
    ({}, 3, 2), ({"nights": ""}, 3, 2), ({"nights": None}, 3, 2), ({}, 1, 1),
])
def test_weekend_search_defaults_to_at_most_two_nights(app, valid_search, extra, duration, expected):
    request, *_ = app
    end = date.fromisoformat(valid_search["start_date"]) + timedelta(days=duration)
    response = request("POST", "searches", {
        **valid_search, "end_date": end.isoformat(), "weekends_only": True, **extra,
    })
    assert response["statusCode"] == 201
    assert json.loads(response["body"])["search"]["nights"] == expected


def test_weekend_search_rejects_more_than_two_nights(app, valid_search):
    request, _, save, *_ = app
    response = request("POST", "searches", {**valid_search, "weekends_only": True, "nights": 3})
    assert response["statusCode"] == 400
    assert json.loads(response["body"]) == {
        "error": "Weekends-only searches support at most 2 consecutive nights.",
    }
    save.assert_not_called()


def test_permit_dates_cannot_end_before_today_utc(app, valid_search, monkeypatch):
    request, _, save, *_ = app
    now = datetime(2027, 1, 2, 0, 30, tzinfo=timezone.utc)
    frozen_datetime = Mock(wraps=datetime)
    frozen_datetime.now.side_effect = lambda tz=None: now.astimezone(tz)
    monkeypatch.setattr(mini_app, "datetime", frozen_datetime)
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    permit = {
        **valid_search, "search_type": "permit", "permit_id": "233262", "start_date": yesterday,
    }
    rejected = request("POST", "searches", {**permit, "end_date": yesterday})
    assert rejected["statusCode"] == 400
    assert json.loads(rejected["body"]) == {"error": "End date cannot be in the past."}
    save.assert_not_called()
    assert request("POST", "searches", {**permit, "end_date": now.date().isoformat()})["statusCode"] == 201


def test_check_in_allows_one_day_timezone_buffer(app, valid_search, monkeypatch):
    request, *_ = app
    now = datetime(2027, 1, 2, 0, 30, tzinfo=timezone.utc)
    frozen_datetime = Mock(wraps=datetime)
    frozen_datetime.now.side_effect = lambda tz=None: now.astimezone(tz)
    monkeypatch.setattr(mini_app, "datetime", frozen_datetime)
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    two_days_ago = (now.date() - timedelta(days=2)).isoformat()
    dates = {**valid_search, "end_date": now.date().isoformat()}
    accepted = request("POST", "searches", {**dates, "start_date": yesterday})
    assert accepted["statusCode"] == 201
    frozen_datetime.now.assert_any_call(timezone.utc)
    rejected = request("POST", "searches", {**dates, "start_date": two_days_ago})
    assert rejected["statusCode"] == 400
    assert json.loads(rejected["body"]) == {"error": "Check-in cannot be in the past."}


@pytest.mark.parametrize(("key", "value"), [
    ("name", " "), ("name", 7), ("start_date", "2000-01-01"), ("start_date", "20270101"),
    ("start_date", "2027-02-30"), ("end_date", "2000-01-01"),
    ("park_id", "https://fake.recreation.gov/camping/campgrounds/232447"), ("parks", []),
    ("nights", 0), ("nights", 4), ("nights", True), ("weekends_only", "false"),
    ("allow_mixed_sites", "false"),
])
def test_invalid_create_requests(app, valid_search, key, value):
    request, load, save, *_ = app
    assert request("POST", "searches", {**valid_search, key: value})["statusCode"] == 400
    load.assert_not_called()
    save.assert_not_called()


@pytest.mark.parametrize(("method", "action"), [
    ("GET", "campgrounds"), ("GET", "searches"), ("POST", "searches"), ("POST", "toggle"), ("POST", "delete"),
    ("POST", "toggle_mixed_sites"), ("POST", "check"),
    ("GET", "permits"), ("GET", "permit_divisions"),
    ("POST", "update"), ("GET", "permit_availability"),
    ("POST", "favorite_permits"), ("POST", "favorite_permit_alerts"),
    ("GET", "permit_reminders"), ("POST", "permit_reminders"),
])
def test_api_routes_require_signed_allowlisted_identity(app, monkeypatch, method, action):
    request, load, save, check, *_ = app
    lookup = Mock()
    monkeypatch.setattr(mini_app, "search_campgrounds", lookup)
    assert request(method, action, auth=False)["statusCode"] == 401
    assert request(method, action, auth=signed_data("wrong-token"))["statusCode"] == 401
    other_user = signed_data(user=json.dumps({"id": 321}))
    forbidden = request(method, action, auth=other_user)
    assert forbidden["statusCode"] == 403
    assert json.loads(forbidden["body"]) == {"error": "Unauthorized Telegram user"}
    load.assert_not_called()
    save.assert_not_called()
    check.assert_not_called()
    lookup.assert_not_called()


def test_allowlist_accepts_numeric_ids_and_ignores_other_values(app, monkeypatch):
    request, *_ = app
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", " 321 , bad-id, 123 , ")
    assert request(action="searches")["statusCode"] == 200


@pytest.mark.parametrize("allowlist", [None, "", "foo, +123, １２３, -123, , 123abc"])
def test_allowlist_fails_closed(app, monkeypatch, allowlist):
    request, load, *_ = app
    if allowlist is None:
        monkeypatch.delenv("ALLOWED_TELEGRAM_USER_IDS")
    else:
        monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", allowlist)
    response = request(action="searches")
    assert response["statusCode"] == 403
    assert json.loads(response["body"]) == {"error": "Unauthorized Telegram user"}
    load.assert_not_called()


def test_invalid_json_and_storage_errors(app, valid_search):
    request, load, save, _, storage = app
    assert request("POST", "searches", ["not", "an object"])["statusCode"] == 400
    assert request("POST", "searches", isBase64Encoded=True)["statusCode"] == 400
    save.side_effect = lambda *_: False
    assert request("POST", "searches", valid_search)["statusCode"] == 500
    assert storage["searches"] == []
    load.side_effect = lambda *_: None
    assert request(action="searches")["statusCode"] == 500
    response = mini_app.handle_mini_app_request({
        "httpMethod": "POST", "path": "/api/check", "headers": {"X-Telegram-Init-Data": signed_data()},
    }, TOKEN, "bucket", load_config_fn=load)
    assert json.loads(response["body"]) == {"ok": True, "results": []}


@pytest.fixture
def webhook(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("CONFIG_BUCKET", "bucket")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", str(USER["id"]))
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "test-webhook-secret")
    monkeypatch.delenv("MINI_APP_URL", raising=False)
    send = Mock()
    menu = Mock()
    monkeypatch.setattr(telegram_handler, "send_telegram_notification", send)
    monkeypatch.setattr(telegram_handler, "set_chat_menu_button", menu)
    return send, menu


@pytest.mark.parametrize("command", ["/start", "/help", "/app"])
def test_webhook_opens_mini_app(webhook, command):
    send, menu = webhook
    event = {
        "httpMethod": "POST", "requestContext": {"stage": "prod"},
        "headers": {"Host": "api.example.com", "X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"},
        "body": json.dumps({"message": {"from": {"id": 123}, "chat": {"id": 123}, "text": command}}),
    }
    assert telegram_handler.telegram_bot_handler(event, None)["statusCode"] == 200
    assert send.call_args.args[3] == {"inline_keyboard": [[{
        "text": "🏕️ Open Search Manager", "web_app": {"url": "https://api.example.com/prod"},
    }]]}
    menu.assert_called_once_with(123, TOKEN, "https://api.example.com/prod")


def test_no_web_app_button_in_group(webhook, monkeypatch):
    send, menu = webhook
    monkeypatch.setenv("MINI_APP_URL", "https://example.com/app")
    event = {
        "httpMethod": "POST",
        "headers": {"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"},
        "body": json.dumps({"message": {"from": {"id": 123}, "chat": {"id": -321}, "text": "/start"}}),
    }
    assert telegram_handler.telegram_bot_handler(event, None)["statusCode"] == 200
    assert len(send.call_args.args) == 3
    menu.assert_not_called()


def test_url_override_and_default_stage(webhook, monkeypatch):
    event = {"headers": {"host": "api.example.com"}, "requestContext": {"stage": "$default"}}
    assert telegram_handler.get_mini_app_url(event) == "https://api.example.com/"
    assert telegram_handler.get_mini_app_url({}) is None
    monkeypatch.setenv("MINI_APP_URL", "https://example.com/telegram")
    assert telegram_handler.get_mini_app_url(event) == "https://example.com/telegram"


@pytest.mark.parametrize(("event", "status"), [
    ({"httpMethod": "GET"}, 200),
    ({"httpMethod": "OPTIONS"}, 204),
    ({"httpMethod": "POST", "queryStringParameters": {"api": "delete"}}, 401),
    ({"requestContext": {"http": {"method": "POST"}}, "rawPath": "/prod/api/check"}, 401),
])
def test_webhook_lambda_dispatches_mini_app(webhook, event, status):
    assert telegram_handler.telegram_bot_handler(event, None)["statusCode"] == status
    webhook[0].assert_not_called()


def test_authenticated_browser_post_without_webhook_secret(webhook, monkeypatch):
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET")
    check = Mock()
    monkeypatch.setattr(telegram_handler, "handle_manual_check_request", check)
    monkeypatch.setattr(telegram_handler, "load_user_config", lambda *_: {"searches": []})
    response = telegram_handler.lambda_handler({
        "httpMethod": "POST",
        "queryStringParameters": {"api": "check"},
        "headers": {"X-Telegram-Init-Data": signed_data()},
    }, None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"ok": True, "results": []}
    check.assert_called_once_with(USER["id"], TOKEN, "bucket", USER["id"])
