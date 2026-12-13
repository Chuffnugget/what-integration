/* Headless browser coverage; synthetic HA state/history only, no live server. */
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { chromium } = require('playwright');

test('WHAT Sensor Panel', async t => {
  const browser = await chromium.launch({ headless: true,
    ...(process.env.WHAT_TEST_BROWSER ? { executablePath: process.env.WHAT_TEST_BROWSER } : {}) });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 700, height: 900 } });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const source = fs.readFileSync(path.join(__dirname, '../custom_components/what/frontend/sensor-graph-card.js'), 'utf8');
  await page.route('https://fixture.test/**', route => route.fulfill({
    contentType: route.request().url().includes('.js') ? 'text/javascript' : 'text/html',
    body: route.request().url().includes('.js') ? source : `<!doctype html><html><body style="margin:20px;background:#111318;color:#eee;--primary-text-color:#eee;--secondary-text-color:#a0a7b3;--divider-color:#363b43;--secondary-background-color:#242830;font-family:Arial">
    <what-sensor-graph-card style="display:block;max-width:550px;margin:auto"></what-sensor-graph-card>
    <script type="module" src="/card.js"></script></body></html>`,
  }));
  await page.goto('https://fixture.test/');
  await page.waitForFunction(() => customElements.get('what-sensor-graph-card'));
  await page.clock.install();
  await page.evaluate(() => {
    window.card = document.querySelector('what-sensor-graph-card');
    window.calls = [];
    const now = Date.now();
    const state = (value, unit) => ({ state: String(value), last_updated: new Date(now).toISOString(), attributes: { unit_of_measurement: unit } });
    window.hass = {
      states: { 'sensor.temp': state(59.3284, '°C'), 'sensor.load': state(24.2, '%'), 'sensor.ram': state(42.1, '%') },
      locale: { language: 'en' },
      entities: Object.fromEntries(['sensor.temp', 'sensor.load', 'sensor.ram'].map(id => [id, { device_id: 'module' }])),
      devices: { module: { name: 'WHAT · RAR-D1 · HWiNFO', via_device_id: 'pc' }, pc: { name: 'WHAT · RAR-D1' } },
      callWS: async request => {
        calls.push(request);
        return Object.fromEntries(request.entity_ids.map((id, j) => [id, Array.from({ length: 61 }, (_, i) => ({
          s: String(40 + j * 7 + Math.sin(i / 3) * (5 + j * 2)), lu: (now - 3600000 + i * 59000) / 1000,
          a: { unit_of_measurement: j ? '%' : '°C' },
        }))]));
      },
    };
    window.config = { slots: [{ entity: 'sensor.temp' }, { entity: 'sensor.load' }, { entity: 'sensor.ram' }] };
    card.setConfig(config); card.hass = hass;
  });
  // Native intersection callbacks run on a real layout pass, outside Playwright's clock.
  await page.waitForFunction(() => card._inView, undefined, { polling: 20 });
  await page.clock.runFor(1100);
  const initialPages = await page.evaluate(() => calls.length);

  await t.test('picker, numeric values, real compressed history and desktop layout', async () => {
    assert.deepEqual(await page.locator('.value').allTextContents(), ['59.3', '24.2', '42.1']);
    assert.equal(await page.locator('h2').textContent(), 'Sensors');
    assert.ok(initialPages > 1);
    const request = await page.evaluate(() => calls[0]);
    assert.equal(Date.parse(request.end_time) - Date.parse(request.start_time), 60000);
    assert.equal(request.type, 'history/history_during_period');
    assert.deepEqual(request.entity_ids, ['sensor.temp', 'sensor.load', 'sensor.ram']);
    assert.equal(request.minimal_response, false);
    assert.equal(request.no_attributes, false);
    assert.equal(request.significant_changes_only, false);
    assert.equal(await page.evaluate(() => card._hostname()), 'RAR-D1');
    const lines = await page.locator('.trace').evaluateAll(nodes => nodes.map(n => n.getAttribute('d')));
    assert.ok(lines.every(line => line.includes('L') && !/NaN|Infinity/.test(line)));
    assert.equal(await page.evaluate(() => window.customCards.filter(c => c.type === 'what-sensor-graph-card').length), 1);
    await page.evaluate(() => import('/card.js?second'));
    assert.equal(await page.evaluate(() => window.customCards.filter(c => c.type === 'what-sensor-graph-card').length), 1);
    const output = process.env.WHAT_CARD_ARTIFACTS || os.tmpdir();
    await page.locator('what-sensor-graph-card').screenshot({ path: path.join(output, 'sensor-graph-desktop.png') });
  });

  await t.test('an unchanged viewport reuses traces and a new sample redraws only its unit group', async () => {
    const changes = await page.evaluate(() => {
      const originalNow = Date.now;
      const now = originalNow();
      Date.now = () => now;
      const original = hass.states['sensor.temp'];
      try {
        card._paint();
        const observers = card._paths.map(({ line }) => {
          const observer = new MutationObserver(() => {});
          observer.observe(line, { attributes: true, attributeFilter: ['d'] });
          return observer;
        });
        card._paint();
        const unchanged = observers.map(o => o.takeRecords().length);
        hass.states['sensor.temp'] = { ...original, state: '60', last_updated: new Date(now).toISOString() };
        card.hass = hass;
        card._paint();
        const updated = observers.map(o => { const n = o.takeRecords().length; o.disconnect(); return n; });
        return { unchanged, updated };
      } finally {
        Date.now = originalNow;
        hass.states['sensor.temp'] = original;
        card.hass = hass;
      }
    });
    assert.deepEqual(changes.unchanged, [0, 0, 0]);
    assert.deepEqual(changes.updated, [1, 0, 0]);
  });

  await t.test('an exact window boundary replaces the preceding level and gap', async () => {
    const result = await page.evaluate(async () => {
      const { compactPoints } = await import('/card.js');
      return [999, null].map(v => {
        const points = [{ t: 0, v }, { t: 1, v: 3 }, { t: 2, v: 4 }];
        const panel = document.createElement('what-sensor-graph-card');
        panel._series.set('sensor.test', points.slice());
        return [compactPoints(points, 1, 2, 100), panel._view('sensor.test', 1, 2).points];
      });
    });
    for (const pair of result) for (const points of pair) assert.deepEqual(points, [{ t: 1, v: 3 }, { t: 2, v: 4 }]);
  });

  await t.test('an unavailable first page leaves the unit unresolved until a numeric sample arrives', async () => {
    for (const unit of ['°C', '']) {
      const result = await page.evaluate(async unit => {
        const panel = document.createElement('what-sensor-graph-card');
        const id = 'sensor.room', now = Date.now(), start = now - 180000;
        panel.setConfig({ slots: [{entity: id}] });
        await panel._mergeHistory(id, [{s: 'unavailable', lu: start / 1000}],
          start, start + 60000, start, () => true);
        const resolved = panel._seriesUnits.has(id);
        await panel._mergeHistory(id, [23, 24].map((v, i) => ({
          s: String(v), a: {unit_of_measurement: unit}, lu: (start + 60000 * (i + 1)) / 1000,
        })), start + 60000, now, start, () => true);
        return [resolved, panel._seriesUnits.get(id), panel._series.get(id).map(p => p.v)];
      }, unit);
      assert.deepEqual(result, [false, unit, [null, 23, 24]]);
    }
  });

  await t.test('offline units follow the newest reading across pages without replacing live units', async () => {
    const result = await page.evaluate(async () => {
      const id = 'sensor.power', start = Math.floor(Date.now() / 120000) * 120000 - 120000;
      const rows = [10, 11, 1, 1.5].map((v, i) => ({
        lu: start / 1000 + 15 + i * 30, s: String(v), a: {unit_of_measurement: i < 2 ? 'W' : 'kW'},
      }));
      async function load(chunks, live) {
        const panel = document.createElement('what-sensor-graph-card');
        panel.setConfig({ slots: [{entity: id}], points_per_hour: 120 });
        if (live) {
          panel._hass = {states: {[id]: {state: '13', attributes: {unit_of_measurement: 'W'},
            last_updated: new Date(start + 120000).toISOString()}}};
          panel._capture();
        }
        for (const [lo, hi] of chunks) {
          await panel._mergeHistory(id, rows.slice(lo, hi), start + lo * 30000, start + hi * 30000, start, () => true);
        }
        return [panel._seriesUnits.get(id), panel._series.get(id).map(p => p.v)];
      }
      const cases = [await load([[0, 4]]), await load([[0, 2], [2, 4]]),
        await load([[2, 4], [0, 2]]), await load([[0, 2], [2, 4]], true)];
      rows[3].a.unit_of_measurement = 'W';
      cases.push(await load([[0, 4]]), await load([[0, 2], [2, 3], [3, 4]]));
      return cases;
    });
    assert.deepEqual(result[0], ['kW', [null, null, 1, 1.5]]);
    assert.deepEqual(result[1], result[0]);
    assert.deepEqual(result[2], result[0]);
    assert.deepEqual(result[3], ['W', [10, 11, null, null, 13]]);
    assert.deepEqual(result[4], ['W', [10, 11, null, 1.5]]);
    assert.deepEqual(result[5], result[4]);
  });

  await t.test('unit changes within a bucket retain the peak and genuine gap across page boundaries', async () => {
    const results = await page.evaluate(async () => {
      const start = Math.floor(Date.now() / 120000) * 120000 - 120000, id = 'sensor.power';
      async function load(split, gap) {
        const panel = document.createElement('what-sensor-graph-card');
        panel.setConfig({ slots: [{entity: id}], points_per_hour: 30 });
        const rows = [[5, 10], [10, 20], [20, 99], [30, 12], [40, 1, 'kW'], [70, 11]];
        if (gap) rows.splice(2, 0, [15, 'unavailable']);
        for (const [from, to] of split ? [[0, 60], [60, 120]] : [[0, 120]]) {
          await panel._mergeHistory(id, rows.filter(([s]) => s >= from && s < to).map(([s, v, unit = 'W']) => ({
            lu: start / 1000 + s, s: String(v), a: {unit_of_measurement: unit},
          })), start + from * 1000, start + to * 1000, start, () => true);
        }
        return panel._view(id, start, start + 120000).points.map(p => p.v);
      }
      return [await load(false, false), await load(true, false), await load(false, true), await load(true, true)];
    });
    assert.deepEqual(results[0], [10, 99, null, 11]);
    assert.deepEqual(results[1], results[0]);
    assert.deepEqual(results[2], [10, null, 99, null, 11]);
    assert.deepEqual(results[3], results[2]);
  });

  await t.test('offline history keeps its recorded scales through recovery and label edits', async () => {
    const result = await page.evaluate(async () => {
      const panel = document.createElement('what-sensor-graph-card');
      const now = Date.now();
      const samples = [['sensor.power', 'W', 100], ['sensor.fan', 'RPM', 5000], ['sensor.count', '', 1]];
      const slots = samples.map(([entity]) => ({ entity, unit: 'custom' }));
      panel.setConfig({ slots });
      const offline = { state: 'unavailable', attributes: {}, last_updated: new Date(now - 5000).toISOString() };
      const states = { 'sensor.power': offline, 'sensor.count': offline };
      panel._hass = { states };
      panel._capture();
      for (const [id, unit, value] of samples) {
        const rows = [0, 1].map(i => ({ lu: (now - 200000 + i * 100000) / 1000,
          s: String(value + i * 10), a: unit ? { unit_of_measurement: unit } : {} }));
        await panel._mergeHistory(id, rows, now - 3600000, now, now - 3600000, () => true);
      }
      const ranges = () => {
        panel._capture();
        panel._paint();
        return panel._paths.map(({ low, high }) => [low, high]);
      };
      const history = ranges();
      for (const [id, unit, value] of samples) {
        states[id] = { state: String(value + 20), last_updated: new Date(now).toISOString(),
          attributes: unit ? { unit_of_measurement: unit } : {} };
      }
      const live = ranges();
      const labels = panel._tiles.map(tile => tile.unit.textContent);
      panel.setConfig({ slots: samples.map(([entity]) => ({ entity })) });
      const restored = ranges();
      panel.setConfig({ slots, scale: 'shared' });
      return { history, live, labels, restored, shared: ranges() };
    });
    assert.deepEqual(result.history, [[100, 110], [5000, 5010], [1, 11]]);
    assert.deepEqual(result.live, [[100, 120], [5000, 5020], [1, 21]]);
    assert.deepEqual(result.labels, ['custom', 'custom', 'custom']);
    assert.deepEqual(result.restored, result.live);
    assert.deepEqual(result.shared, [[1, 5020], [1, 5020], [1, 5020]]);
  });

  await t.test('resume after the whole history window expired requests the same boundary as a fresh load', async () => {
    for (const mode of ['fresh', 'hidden', 'offline']) {
      const result = await page.evaluate(async mode => {
        const panel = document.createElement('what-sensor-graph-card');
        const hour = 3600000, now = Date.now(), id = 'sensor.power', requests = [];
        panel.setConfig({ slots: [{entity: id}], hours_to_show: 1 });
        panel._historySpan = hour;
        panel._active = () => true;
        panel._queuePaint = () => {};
        panel._hass = {states: {}, connection: {connected: mode !== 'offline'}, callWS: async request => {
          requests.push(request.include_start_time_state);
          const rows = [{s: '40', lu: (now - hour / 2) / 1000}];
          if (request.include_start_time_state) rows.unshift({s: '100', lu: (now - hour * 1.5) / 1000});
          return {[id]: rows};
        }};
        if (mode !== 'fresh') {
          panel._lastHistory = now - 2 * hour;
          panel._series.set(id, [{t: panel._lastHistory, v: 20}]);
        }
        if (mode === 'offline') {
          await panel._loadHistory();
          panel._view(id, now - hour, now);
          panel._hass.connection.connected = true;
        }
        await panel._loadHistory();
        return [requests, panel._view(id, now - hour, now).points.map(p => p.v)];
      }, mode);
      assert.deepEqual(result, [[true], [100, 40]], mode);
    }
  });

  await t.test('resumed live samples survive empty and lagging history even if unchanged', async () => {
    for (const intermediate of [false, true]) {
      for (const value of [45, 46]) {
        const result = await page.evaluate(async ({ intermediate, value }) => {
          const panel = document.createElement('what-sensor-graph-card');
          const id = 'sensor.cpu', now = Date.now(), old = now - 600000;
          panel.setConfig({ slots: [{ entity: id }], hours_to_show: 0.1 });
          panel._historySpan = 3600000;
          panel._active = () => true;
          panel._queuePaint = () => {};
          const state = (v, t) => ({ state: String(v), last_updated: new Date(t).toISOString(),
            attributes: { unit_of_measurement: '°C' } });
          panel._hass = { states: { [id]: state(45, old) } };
          panel._capture();
          panel._lastHistory = old;
          panel._hass = { states: { [id]: state(value, now - 1000) }, callWS: async () =>
            intermediate ? { [id]: [{ s: '65', lu: (now - 120000) / 1000, a: { unit_of_measurement: '°C' } }] } : {} };
          panel._capture();
          await panel._loadHistory();
          return panel._view(id, now - 360000, now).points.map(p => p.v);
        }, { intermediate, value });
        assert.deepEqual(result, intermediate ? [65, value] : [value]);
      }
    }
  });

  await t.test('a constant live value outlives the history window without bridging recorder gaps', async () => {
    const result = await page.evaluate(async () => {
      const panel = document.createElement('what-sensor-graph-card');
      const id = 'sensor.power', now = Date.now(), old = now - 600000;
      panel.setConfig({ slots: [{ entity: id }], hours_to_show: 0.1, history_interval: 600 });
      panel._active = () => true;
      panel._queuePaint = () => {};
      const state = { state: '42', last_updated: new Date(old).toISOString(), attributes: { unit_of_measurement: 'W' } };
      const views = [];
      for (const response of [{}, { [id]: [] }, { [id]: [{ s: 'unavailable', lu: (now - 60000) / 1000 }] }]) {
        panel._hass = { states: { [id]: state }, callWS: async () => response };
        panel._capture();
        panel._lastHistory = old;
        panel._historySpan = 3600000;
        await panel._loadHistory();
        panel._paint();
        views.push([panel._series.get(id).map(p => p.v), panel._series.get(id)[0]?.t === old,
          panel._paths[0].line.getAttribute('d').includes('L600.00'), panel._tiles[0].value.textContent]);
      }
      panel._hass.states[id] = { ...state, state: 'unavailable', last_updated: new Date(now).toISOString() };
      panel._capture();
      panel._paint();
      return { views, offline: panel._offline, last: panel._series.get(id).at(-1).v };
    });
    assert.deepEqual(result.views, [[[42], true, true, '42.0'], [[42], true, true, '42.0'],
      [[42, null], true, false, '42.0']]);
    assert.equal(result.offline, true);
    assert.equal(result.last, null);
  });

  await t.test('a new history window uses the newest actual boundary sample, including gaps', async () => {
    const rows = await page.evaluate(async () => {
      const id = 'sensor.power', minute = 60000, now = Date.UTC(2026, 0, 1, 12, 6);
      const original = Date.now;
      Date.now = () => now;
      try {
        const result = [];
        for (const expired of [false, true]) {
          for (const [age, s] of [[12, '25'], [12, 'unavailable'], [10, '25'], [8, 'unavailable'], [4, 'unavailable']]) {
            const panel = document.createElement('what-sensor-graph-card');
            panel.setConfig({ slots: [{ entity: id }], hours_to_show: 0.1, history_interval: 600 });
            panel._active = () => true;
            panel._queuePaint = () => {};
            panel._historySpan = 3600000;
            if (expired) panel._lastHistory = now - 10 * minute;
            const a = { unit_of_measurement: 'W' };
            panel._hass = { states: { [id]: { state: '42', last_updated: new Date(now - 10 * minute).toISOString(), attributes: a } },
              callWS: async () => ({ [id]: [{ s, lu: (now - age * minute) / 1000, a }] }) };
            panel._capture();
            await panel._loadHistory();
            const view = panel._view(id, now - 6 * minute, now);
            result.push([view.points.map(p => p.v), (now - panel._series.get(id)[0].t) / minute]);
          }
        }
        return result;
      } finally { Date.now = original; }
    });
    const expected = [[[42], 10], [[42], 10], [[42], 10], [[null], 8], [[42, null], 10]];
    assert.deepEqual(rows, [...expected, ...expected]);
  });

  await t.test('recorded and live temperatures use the displayed unit across unit changes', async () => {
    const readings = await page.evaluate(async () => {
      const panel = document.createElement('what-sensor-graph-card');
      const id = 'sensor.room', now = Date.now();
      panel.setConfig({ slots: [{entity: id}] });
      const sample = (v, unit, t) => ({state: String(v), attributes: {unit_of_measurement: unit}, last_updated: new Date(t).toISOString()});
      panel._hass = {states: {[id]: sample(68, '°F', now - 1000)}};
      panel._capture();
      panel._hass.states[id] = sample(20, '°C', now);
      panel._capture();
      await panel._mergeHistory(id, [
        {s: '68', a: {unit_of_measurement: '°F'}, lu: (now - 5000) / 1000},
        {s: '12', a: {unit_of_measurement: 'W'}, lu: (now - 4000) / 1000},
        {s: '293.15', a: {unit_of_measurement: 'K'}, lu: (now - 3000) / 1000},
      ], now - 6000, now, now - 6000, () => true);
      return panel._series.get(id).map(p => p.v);
    });
    assert.ok(readings.includes(null));
    assert.ok(readings.filter(v => v !== null).length >= 2);
    assert.ok(readings.every(v => v === null || Math.abs(v - 20) < 1e-9), JSON.stringify(readings));
  });

  await t.test('a day of six 1 Hz histories is fetched in bounded windows with peaks and gaps intact', async t => {
    const fixture = await page.evaluateHandle(() => {
      const panel = document.createElement('what-sensor-graph-card');
      const ids = Array.from({ length: 6 }, (_, i) => 'sensor.dense_' + i);
      const f = { panel, pages: [], total: 0, maxRows: 0 };
      panel.setConfig({ slots: ids.map(entity => ({ entity })), hours_to_show: 24,
        points_per_hour: 120, history_interval: 3600 });
      panel.hass = {
        states: Object.fromEntries(ids.map(id => [id, { state: '42', attributes: {} }])),
        callWS: async request => {
          const start = Date.parse(request.start_time), end = Date.parse(request.end_time);
          if (!f.pages.length) f.spike = Math.ceil(start / 1000) + 3601;
          f.pages.push([start, end]);
          const rows = Array.from({ length: Math.ceil(end / 1000) - Math.ceil(start / 1000) }, (_, i) => {
            const lu = Math.ceil(start / 1000) + i;
            return { lu, s: lu === f.spike ? '999' : lu === f.spike + 1 ? 'unavailable' : '42' };
          });
          f.total += rows.length * ids.length;
          f.maxRows = Math.max(f.maxRows, rows.length * ids.length);
          return Object.fromEntries(ids.map(id => [id, rows]));
        },
      };
      document.body.prepend(panel);
      return f;
    });
    t.after(async () => { await fixture.evaluate(f => f.panel.remove()); await fixture.dispose(); });
    await page.waitForFunction(f => f.pages.length > 0, fixture);
    await page.clock.runFor(20000);
    const result = await fixture.evaluate(f => {
      const points = f.panel._series.get('sensor.dense_0');
      return { count: f.pages.length, total: f.total, maxRows: f.maxRows, maxSpan: Math.max(...f.pages.map(p => p[1] - p[0])),
        continuous: f.pages.slice(1).every((p, i) => p[0] === f.pages[i][1]),
        peak: points.some(p => p.t === f.spike * 1000 && p.v === 999),
        gap: points.some(p => p.t === (f.spike + 1) * 1000 && p.v === null) };
    });
    assert.equal(result.total, 86400 * 6);
    t.diagnostic(JSON.stringify(result));
    assert.ok(result.maxRows <= 8192 + 2 * 6 && result.maxSpan <= 1800000 && result.count < 100, JSON.stringify(result));
    assert.ok(result.continuous && result.peak && result.gap);
  });

  await t.test('mobile layout and keyboard more-info action', async () => {
    await page.setViewportSize({ width: 320, height: 800 });
    assert.ok(await page.evaluate(() => {
      const root = card.shadowRoot;
      return [...root.querySelectorAll('.tile')].every(el => el.scrollWidth <= el.clientWidth)
        && root.querySelector('ha-card').getBoundingClientRect().width <= 280;
    }));
    await page.evaluate(() => card.addEventListener('hass-more-info', e => { window.moreInfo = e.detail.entityId; }));
    await page.locator('.tile').first().focus();
    await page.keyboard.press('Enter');
    assert.equal(await page.evaluate(() => moreInfo), 'sensor.temp');
    await page.evaluate(() => card.shadowRoot.activeElement?.blur());
    await page.locator('what-sensor-graph-card').screenshot({ path: path.join(process.env.WHAT_CARD_ARTIFACTS || os.tmpdir(), 'sensor-graph-mobile.png') });
    await page.setViewportSize({ width: 700, height: 900 });
  });

  await t.test('unavailable slots and hostname offline recover without losing history', async () => {
    await page.evaluate(() => {
      hass.states['sensor.temp'] = { ...hass.states['sensor.temp'], state: 'unavailable', last_updated: new Date().toISOString() };
      card.hass = hass;
    });
    await page.clock.runFor(1100);
    assert.equal(await page.locator('.value').first().textContent(), 'Unavailable');
    assert.equal(await page.locator('.graph').evaluate(el => el.classList.contains('offline')), false);
    await page.evaluate(() => {
      hass.states['sensor.load'] = { state: 'NaN', attributes: {} };
      hass.states['sensor.ram'] = { state: 'unknown', attributes: {} };
      card.hass = hass;
    });
    await page.clock.runFor(1100);
    assert.equal(await page.locator('.message strong').textContent(), 'RAR-D1 is offline');
    assert.equal(await page.locator('.message').isVisible(), true);
    assert.ok((await page.locator('.trace').first().getAttribute('d')).includes('L'));
    assert.ok(!(await page.locator('ha-card').textContent()).includes('NaN'));
    await page.locator('what-sensor-graph-card').screenshot({ path: path.join(process.env.WHAT_CARD_ARTIFACTS || os.tmpdir(), 'sensor-graph-offline.png') });
    await page.evaluate(() => {
      hass.states['sensor.temp'] = { state: '61.14', last_updated: new Date().toISOString(), attributes: { unit_of_measurement: '°C' } };
      card.hass = hass;
    });
    await page.clock.runFor(1100);
    assert.equal(await page.locator('.message').isVisible(), false);
    assert.equal(await page.locator('.value').first().textContent(), '61.1');
    assert.equal(await page.evaluate(() => calls.length), initialPages, 'State updates must not fetch history');
  });

  await t.test('idle/unrelated state changes, incremental history and hidden-card suspension', async () => {
    const paint = await page.evaluate(() => {
      for (let i = 0; i < 100; i++) card.hass = { ...hass, states: { ...hass.states, 'sensor.unrelated': { state: String(i) } } };
      return card._paintedAt;
    });
    await page.clock.runFor(5000);
    assert.equal(await page.evaluate(() => card._paintedAt), paint);
    await page.clock.runFor(60000);
    assert.equal(await page.evaluate(() => calls.length), initialPages + 1);
    const [first, second] = await page.evaluate(() => calls.slice(-2));
    assert.equal(Date.parse(second.start_time), Date.parse(first.end_time) - 1000);
    await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, value: true });
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await page.clock.runFor(180000);
    assert.equal(await page.evaluate(() => calls.length), initialPages + 1);
    await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, value: false });
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await page.clock.runFor(1100);
    assert.equal(await page.evaluate(() => calls.length), initialPages + 2);
    await page.evaluate(() => { card.style.marginTop = '2000px'; });
    await page.waitForFunction(() => !card._inView);
    await page.clock.runFor(180000);
    assert.equal(await page.evaluate(() => calls.length), initialPages + 2);
    await page.evaluate(() => { card.style.marginTop = ''; });
    await page.waitForFunction(() => card._inView);
    await page.clock.runFor(1100);
    assert.equal(await page.evaluate(() => calls.length), initialPages + 3);
  });

  await t.test('failed history keeps current values, retry and stale-response protection', async () => {
    await page.evaluate(() => {
      window.originalCall = hass.callWS;
      hass.callWS = async () => { throw new Error('recorder unavailable'); };
      card.hass = hass; card.setConfig({ ...config, hostname: 'Office PC', hours_to_show: 2 });
    });
    await page.clock.runFor(1100);
    assert.equal(await page.locator('.history-note').isVisible(), true);
    assert.equal(await page.locator('.value').first().textContent(), '61.1');
    await page.evaluate(() => { hass.callWS = originalCall; });
    await page.clock.runFor(62000);
    await page.waitForFunction(() => card._pending == null);
    assert.equal(await page.locator('.history-note').isVisible(), false);
    await page.evaluate(() => {
      window.pendingHistory = [];
      hass.callWS = request => new Promise(resolve => pendingHistory.push({ request, resolve }));
      card.setConfig({ ...config, title: 'Old request' });
      card.setConfig({ ...config, title: 'New request', slots: [{ entity: 'sensor.load' }] });
      pendingHistory[0].resolve({ 'sensor.temp': [{ s: '999', lu: Date.now() / 1000 }] });
    });
    await page.clock.runFor(1100);
    assert.equal(await page.evaluate(() => card._series.has('sensor.temp')), false);
    await page.evaluate(() => {
      card.remove();
      pendingHistory.at(-1).resolve({ 'sensor.load': [{ s: '999', lu: Date.now() / 1000 }] });
    });
    await page.clock.runFor(180000);
    assert.ok(!(await page.evaluate(() => card._series.get('sensor.load'))).some(p => p.v === 999));
    await page.evaluate(() => {
      hass.callWS = originalCall;
      document.body.prepend(card); card.setConfig(config); card.hass = hass;
    });
    await page.clock.runFor(1100);
    assert.equal(await page.locator('h2').textContent(), 'Sensors');
  });

  await t.test('cards initially outside the viewport make no history requests', async () => {
    await page.evaluate(() => {
      window.offscreenCalls = 0;
      window.offscreen = document.createElement('what-sensor-graph-card');
      offscreen.style.cssText = 'display:block;position:absolute;top:100000px;width:400px';
      offscreen.setConfig(config);
      offscreen.hass = { ...hass, callWS: async () => { offscreenCalls++; return {}; } };
      document.body.append(offscreen);
    });
    await page.clock.runFor(1500);
    assert.equal(await page.evaluate(() => offscreenCalls), 0);
    await page.evaluate(() => offscreen.remove());
  });

  await t.test('a stalled recorder query keeps one request across refreshes and retries once settled', async t => {
    const fixture = await page.evaluateHandle(() => {
      const panel = document.createElement('what-sensor-graph-card');
      panel.id = 'timeout-panel';
      const fixture = { panel, requests: 0, initialPages: 0 };
      panel.setConfig({ slots: [{ entity: 'sensor.temp' }] });
      panel.hass = {
        states: { 'sensor.temp': { state: '61.14', attributes: { unit_of_measurement: '°C' } } },
        callWS: request => {
          if (request.include_start_time_state) fixture.initialPages++;
          if (++fixture.requests === 1) return new Promise((_, reject) => { fixture.fail = reject; });
          return Promise.resolve({ 'sensor.temp': [{ s: '55', a: { unit_of_measurement: '°C' }, lu: Date.now() / 1000 - 120 }] });
        },
      };
      document.body.prepend(panel);
      return fixture;
    });
    t.after(async () => {
      await fixture.evaluate(({ panel }) => panel.remove());
      await fixture.dispose();
    });
    const panel = page.locator('#timeout-panel');
    // Chromium reports visibility on a layout pass, outside the simulated clock.
    await page.waitForFunction(f => f.requests === 1, fixture, { polling: 20, timeout: 5000 });
    await page.clock.runFor(31000);
    assert.equal(await panel.locator('.history-note').isVisible(), true);
    assert.equal(await panel.locator('.value').textContent(), '61.1');
    await page.clock.runFor(130000);
    assert.equal(await fixture.evaluate(f => f.requests), 1);
    await fixture.evaluate(f => f.fail(new Error('Connection closed')));
    await page.clock.runFor(1100);
    assert.equal(await fixture.evaluate(f => f.initialPages), 2);
    assert.equal(await panel.locator('.history-note').isVisible(), false);
    assert.match(await panel.locator('.trace').getAttribute('d'), /L/);
  });

  await t.test('a replacement socket can fetch while a stale socket is stalled', async t => {
    const fixture = await page.evaluateHandle(() => {
      const panel = document.createElement('what-sensor-graph-card');
      const connection = { connected: true, socket: {} };
      const pending = [];
      const source = { ...hass, connection, callWS: request => new Promise(resolve => pending.push(
        value => resolve({ 'sensor.temp': [{ s: value, a: {unit_of_measurement: '°C'}, lu: Date.parse(request.start_time) / 1000 + 5 }] })
      )) };
      panel.setConfig({ slots: [{ entity: 'sensor.temp' }] });
      panel.hass = source;
      document.body.prepend(panel);
      return { panel, source, pending };
    });
    t.after(async () => { await fixture.evaluate(f => f.panel.remove()); await fixture.dispose(); });
    await page.waitForFunction(f => f.pending.length === 1, fixture);
    await fixture.evaluate(f => {
      f.source.connection.socket = {};
      f.panel.hass = f.source;
      f.pending[0]('999');
    });
    await page.clock.runFor(120000);
    assert.equal(await fixture.evaluate(f => f.pending.length), 2);
    assert.ok(await fixture.evaluate(f => !f.panel._series.get('sensor.temp').some(p => p.v === 999)));
    await fixture.evaluate(f => f.pending[1]('22'));
    await page.clock.runFor(1100);
    assert.ok(await fixture.evaluate(f => f.panel._series.get('sensor.temp').some(p => p.v === 22)));
  });

  await t.test('visual editor selects sensors, colours, order and options without stale resets', async () => {
    await page.evaluate(() => {
      // Native ha-form lives in HA. This fixture tests our selector schema and
      // value-changed/config-changed contract without replacing HA's selectors.
      customElements.define('ha-form', class extends HTMLElement {});
      window.editor = card.constructor.getConfigElement();
      editor.setConfig({ ...config, grid_options: { columns: 6 } }); editor.hass = hass;
      window.edits = [];
      editor.addEventListener('config-changed', event => { edits.push(event.detail.config); editor.setConfig(event.detail.config); });
      document.body.append(editor);
      window.forms = [...editor.shadowRoot.querySelectorAll('ha-form')];
      window.edit = (form, patch) => form.dispatchEvent(new CustomEvent('value-changed', { detail: { value: { ...form.data, ...patch } } }));
      edit(forms[1], { entity: 'sensor.ram', label: 'MEMORY' });
      edit(forms[2], { fill: false, decimals: 0 });
      edit(forms[0], { title: 'Workstation', hostname: 'Office PC' });
      edit(forms.at(-1), { hours_to_show: 2, history_interval: 120, scale: 'shared', show_legend: true });
    });
    await page.evaluate(() => { editor.shadowRoot.querySelector('details[data-slot]').open = true; });
    const hex = page.locator('.hex-value').first();
    await hex.fill('#ff0064'); await hex.press('Enter');
    const latest = await page.evaluate(() => edits.at(-1));
    assert.equal(latest.slots[0].entity, 'sensor.ram');
    assert.equal(latest.slots[0].label, 'MEMORY');
    assert.equal(latest.slots[0].colour, '#ff0064');
    assert.equal(latest.slots[0].fill, false);
    assert.equal(latest.title, 'Workstation');
    assert.equal(latest.hours_to_show, 2);
    assert.equal(latest.hostname, 'Office PC');
    assert.deepEqual(latest.grid_options, { columns: 6 });
    await hex.fill('wrong'); await hex.press('Enter');
    assert.equal(await hex.getAttribute('aria-invalid'), 'true');
    assert.equal(await page.evaluate(() => edits.at(-1).slots[0].colour), '#ff0064');
    await hex.press('Escape');
    await page.locator('.colour-field').first().getByRole('button', { name: 'Mint', exact: true }).click();
    assert.equal(await page.evaluate(() => edits.at(-1).slots[0].colour), '#83d5ad');
    await page.locator('.colour-field').first().getByRole('button', { name: 'Reset colour for slot 1' }).click();
    assert.equal(await page.evaluate(() => edits.at(-1).slots[0].colour), '#ff806b');
    await page.locator('.colour-swatch').first().evaluate(input => {
      input.value = '#aabbcc'; input.dispatchEvent(new Event('input')); input.dispatchEvent(new Event('change'));
    });
    assert.equal(await hex.inputValue(), '#AABBCC');
    assert.equal(await page.evaluate(() => edits.at(-1).slots[0].colour), '#aabbcc');
    await page.locator('.colour-field').first().screenshot({ path: path.join(process.env.WHAT_CARD_ARTIFACTS || os.tmpdir(), 'sensor-panel-colours.png') });
    await page.setViewportSize({ width: 320, height: 900 });
    assert.ok(await page.locator('.colour-field').first().evaluate(field => field.scrollWidth <= field.clientWidth));
    await page.locator('.colour-field').first().screenshot({ path: path.join(process.env.WHAT_CARD_ARTIFACTS || os.tmpdir(), 'sensor-panel-colours-mobile.png') });
    await page.setViewportSize({ width: 700, height: 900 });
    assert.equal(await page.evaluate(() => editor.shadowRoot.querySelector('ha-form') === forms[0]), true, 'Echoed config must preserve active form nodes');
    await page.evaluate(() => {
      const first = editor.shadowRoot.querySelector('details'); first.open = true;
    });
    await page.locator('what-sensor-graph-editor button', { hasText: 'Move down' }).first().click();
    assert.equal(await page.evaluate(() => edits.at(-1).slots[1].label), 'MEMORY');
    await page.locator('what-sensor-graph-editor button', { hasText: 'Add sensor slot' }).click();
    assert.equal(await page.evaluate(() => edits.at(-1).slots.length), 4);
    assert.equal(await page.evaluate(() => edits.at(-1).slots[3].label), '');
    await page.evaluate(() => {
      window.beforeRemove = edits.at(-1);
      const last = editor.shadowRoot.querySelector('details[data-slot="3"]'); last.open = true;
    });
    await page.locator('details[data-slot="3"]').getByRole('button', { name: 'Remove slot' }).click();
    assert.equal(await page.evaluate(() => beforeRemove.slots.length), 4, 'Removing must not mutate the previously emitted config');
    assert.equal(await page.evaluate(() => edits.at(-1).slots.length), 3);
    await page.evaluate(() => {
      card.setConfig({ slots: Array.from({ length: 6 }, () => ({ entity: 'sensor.temp' })) });
    });
    assert.equal(await page.locator('what-sensor-graph-card .tile').count(), 6);
    assert.ok(await page.evaluate(() => card.getGridOptions().min_rows >= 6));
    await page.evaluate(() => { editor.remove(); });
  });

  await t.test('generic slots, optional suggestions and automatic names', async () => {
    const result = await page.evaluate(async () => {
      const { normaliseConfig, sensorSuggestions } = await import('/card.js');
      hass.states['sensor.cpu_temperature'] = { state: '55', attributes: { friendly_name: 'Office CPU temperature', unit_of_measurement: '°C' } };
      hass.states['sensor.pump'] = { state: '1234', attributes: { friendly_name: 'Pump speed', unit_of_measurement: 'rpm' } };
      window.blank = normaliseConfig({});
      editor.setConfig(blank); editor.hass = hass; document.body.append(editor);
      card.setConfig({ slots: [{ entity: 'sensor.pump' }] }); card.hass = hass;
      return { slots: blank.slots, suggestions: sensorSuggestions(hass), name: window.customCards.find(c => c.type === 'what-sensor-graph-card').name };
    });
    assert.ok(result.slots.every(s => s.entity === '' && s.label === ''));
    assert.equal(result.name, 'WHAT Sensor Panel');
    assert.ok(result.suggestions.some(s => s.entity === 'sensor.cpu_temperature'));
    assert.equal(await page.locator('what-sensor-graph-card .label').textContent(), 'Pump speed');
    const suggestions = page.getByRole('combobox', { name: 'Suggested readings for slot 1' });
    await suggestions.focus(); await suggestions.selectOption('sensor.cpu_temperature');
    assert.equal(await page.evaluate(() => edits.at(-1).slots[0].entity), 'sensor.cpu_temperature');
    assert.equal(await page.evaluate(() => edits.at(-1).slots[0].label), '');
    assert.equal(await page.evaluate(() => edits.at(-1).slots[1].entity), '');
    await page.evaluate(() => {
      hass.states['sensor.pump'] = { ...hass.states['sensor.pump'], attributes: { ...hass.states['sensor.pump'].attributes, friendly_name: 'Water pump' } };
      card.hass = hass; editor.remove();
    });
    await page.clock.runFor(1100);
    assert.equal(await page.locator('what-sensor-graph-card .label').textContent(), 'Water pump');
  });

  await t.test('appearance edits keep history and do not refetch; tiles-only skips recorder', async () => {
    await page.evaluate(() => { card.setConfig(config); });
    await page.clock.runFor(1100);
    await page.waitForFunction(() => card._series.get('sensor.temp')?.length >= 20, undefined, { polling: 20, timeout: 5000 });
    const before = await page.evaluate(() => calls.length);
    // The oldest point is clipped as the time window moves. Compare recent samples.
    const recentHistory = () => page.evaluate(() => card._series.get('sensor.temp').slice(-20));
    const history = await recentHistory();
    await page.evaluate(() => {
      for (let i = 0; i < 20; i++) card.setConfig({ ...config, title: 'Title ' + i, slots: config.slots.map(s => ({ ...s, colour: '#aabbcc' })) });
    });
    await page.clock.runFor(1100);
    assert.equal(await page.evaluate(() => calls.length), before);
    assert.deepEqual(await recentHistory(), history);
    await page.evaluate(() => { card.setConfig({ slots: [{ entity: 'sensor.temp', graph: false }] }); });
    await page.clock.runFor(61000);
    assert.equal(await page.evaluate(() => calls.length), before);
    assert.equal(await page.locator('.graph').isVisible(), false);
    assert.equal(await page.evaluate(() => card._series.size), 0);
  });

  await t.test('extreme finite numbers cannot generate invalid SVG coordinates', async () => {
    await page.evaluate(() => {
      card.setConfig({ slots: [{ entity: 'sensor.temp' }] });
      card._series.set('sensor.temp', [{ t: Date.now() - 5000, v: -1e308 }, { t: Date.now() - 3000, v: 1e308 }]);
      card._paint();
    });
    const d = await page.locator('.trace').first().getAttribute('d');
    assert.ok(d.includes('L') && !/NaN|Infinity/.test(d));
  });

  await t.test('last seen uses the matching PC timestamp, ages without requests and survives browser reload', async () => {
    await page.evaluate(() => {
      card.remove();
      window.offlineConfig = { height: 60, slots: [{ entity: 'sensor.temp', graph: false }] };
      window.offlineHass = {
        ...hass,
        states: {
          'sensor.temp': { state: 'unavailable', last_updated: new Date().toISOString(), attributes: {} },
          'sensor.renamed_reception': { state: new Date(Date.now() - 300000).toISOString(), attributes: { device_class: 'timestamp' } },
          'sensor.other_pc_seen': { state: new Date().toISOString(), attributes: { device_class: 'timestamp' } },
        },
        entities: { ...hass.entities,
          'sensor.renamed_reception': { platform: 'what', translation_key: 'app_last_seen', device_id: 'pc' },
          'sensor.other_pc_seen': { platform: 'what', translation_key: 'app_last_seen', device_id: 'other' },
        },
        callWS: async () => { throw new Error('Tiles-only last seen must not request history or registry data'); },
      };
      card = document.createElement('what-sensor-graph-card');
      card.setConfig(offlineConfig); card.hass = offlineHass; document.body.prepend(card);
    });
    await page.waitForFunction(() => card._inView);
    await page.clock.runFor(1100);
    assert.equal(await page.locator('.last-seen').textContent(), 'Last seen: 5 minutes ago');
    assert.match(await page.locator('.last-seen').getAttribute('title'), /^Last communication: /);
    const painted = await page.evaluate(() => card._paintedAt);
    await page.clock.runFor(60000);
    assert.equal(await page.locator('.last-seen').textContent(), 'Last seen: 6 minutes ago');
    assert.equal(await page.evaluate(() => card._paintedAt), painted);
    await page.setViewportSize({ width: 320, height: 800 });
    assert.ok(await page.locator('.message').evaluate(el => el.scrollHeight <= el.clientHeight));
    await page.locator('what-sensor-graph-card').screenshot({ path: path.join(process.env.WHAT_CARD_ARTIFACTS || os.tmpdir(), 'sensor-panel-last-seen.png') });
    await page.evaluate(() => { card.style.marginTop = '3000px'; });
    await page.waitForFunction(() => !card._inView);
    assert.equal(await page.evaluate(() => card._ageTimer), null);
    await page.clock.runFor(60000);
    assert.equal(await page.locator('.last-seen').textContent(), 'Last seen: 6 minutes ago');
    await page.evaluate(() => { card.style.marginTop = ''; });
    await page.waitForFunction(() => card._inView);
    await page.clock.runFor(1100);
    assert.equal(await page.locator('.last-seen').textContent(), 'Last seen: 7 minutes ago');
    await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, value: true });
      document.dispatchEvent(new Event('visibilitychange'));
    });
    assert.equal(await page.evaluate(() => card._ageTimer), null);
    await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, value: false });
      document.dispatchEvent(new Event('visibilitychange'));
      // A new card while the PC is already offline must show the stored value,
      // not the time this browser/card started observing it.
      card.remove(); card = document.createElement('what-sensor-graph-card');
      card.setConfig(offlineConfig); card.hass = offlineHass; document.body.prepend(card);
    });
    await page.waitForFunction(() => card._inView);
    await page.clock.runFor(1100);
    assert.equal(await page.locator('.last-seen').textContent(), 'Last seen: 7 minutes ago');
    await page.evaluate(() => {
      offlineHass.states['sensor.renamed_reception'].state = 'unknown'; card.hass = offlineHass;
    });
    await page.clock.runFor(1100);
    assert.equal(await page.locator('.last-seen').textContent(), 'Last seen: unknown');
    await page.evaluate(() => {
      card.setConfig({ ...offlineConfig, last_seen_entity: 'sensor.other_pc_seen' });
    });
    assert.match(await page.locator('.last-seen').textContent(), /Last seen: \d+ minutes ago/);
    await page.evaluate(() => {
      card.setConfig({ slots: [{ entity: 'sensor.temp', graph: false }, { entity: 'sensor.other', graph: false }] });
      offlineHass.entities = { ...offlineHass.entities, 'sensor.other': { device_id: 'other' } };
      offlineHass.devices = { ...offlineHass.devices, other: { name: 'WHAT · Other PC' } };
      card.hass = offlineHass;
    });
    await page.clock.runFor(1100);
    assert.equal(await page.locator('.last-seen').textContent(), 'Last seen: unknown', 'Never pick one of several PCs');
    await page.evaluate(() => {
      card.setConfig(offlineConfig);
      offlineHass.states['sensor.temp'] = { state: '52', attributes: {} }; card.hass = offlineHass;
    });
    await page.clock.runFor(1100);
    assert.equal(await page.locator('.message').isVisible(), false);
    assert.equal(await page.evaluate(() => card._ageTimer), null);
    const onlinePainted = await page.evaluate(() => card._paintedAt);
    await page.evaluate(() => {
      offlineHass.states['sensor.renamed_reception'].state = new Date().toISOString(); card.hass = offlineHass;
    });
    await page.clock.runFor(1100);
    assert.equal(await page.evaluate(() => card._paintedAt), onlinePainted, 'Online reception timestamps do not repaint graphs');
    await page.setViewportSize({ width: 700, height: 900 });
    await page.evaluate(() => { card.setConfig(config); card.hass = hass; });
  });

  await t.test('last seen rejects invalid timestamps and formats longer absences', async () => {
    const result = await page.evaluate(async () => {
      const { lastSeenTimestamp, lastSeenAge, normaliseConfig } = await import('/card.js');
      const now = Date.now();
      const bad = ['unknown', 'unavailable', 'NaN', '', '1234', new Date(now + 3600000).toISOString(), null].map(s => lastSeenTimestamp(s, now));
      const formatted = [1000, 120000, 7200000, 259200000].map(age => lastSeenAge(now - age, now));
      let rejected = false;
      try { normaliseConfig({ last_seen_entity: 'light.wrong' }); } catch (_) { rejected = true; }
      return { bad, formatted, rejected };
    });
    assert.deepEqual(result.bad, Array(7).fill(null));
    assert.deepEqual(result.formatted, ['less than a minute ago', '2 minutes ago', '2 hours ago', '3 days ago']);
    assert.equal(result.rejected, true);
  });

  await t.test('bounded samples, unavailable gaps, validation and literal text', async () => {
    const result = await page.evaluate(async () => {
      const { compactPoints, numericState, normaliseConfig } = await import('/card.js');
      const points = Array.from({ length: 36001 }, (_, i) => ({ t: i * 100, v: i === 500 ? 99 : Math.sin(i) }));
      points[1000].v = null;
      const compact = compactPoints(points, 0, 3600000, 120000);
      const bad = [NaN, Infinity, '', 'unavailable', 'unknown', null, true, 'NaN'].map(numericState);
      const rejects = [{ slots: [] }, { hours_to_show: 100 }, { slots: [{ colour: 'url(https://bad.test)' }] }, { slots: [{ entity: 'light.test' }] }].map(config => {
        try { normaliseConfig(config); return false; } catch (_) { return true; }
      });
      card.setConfig({ title: '<img src=x onerror=alert(1)>', slots: [{ label: '<script>bad</script>', entity: 'sensor.temp' }] });
      return { count: compact.length, peak: compact.some(p => p.v === 99), gap: compact.some(p => p.v === null), bad, rejects };
    });
    assert.ok(result.count <= 155); assert.ok(result.peak); assert.ok(result.gap);
    assert.deepEqual(result.bad, Array(8).fill(null)); assert.ok(result.rejects.every(Boolean));
    assert.equal(await page.locator('h2').textContent(), '<img src=x onerror=alert(1)>');
    assert.equal(await page.locator('ha-card img').count(), 0);
    assert.deepEqual(errors, []);
  });
});
