// Run with Playwright installed for development; no browser tooling is needed on the Pi.
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {createRequire} from "node:module";
import {mkdir} from "node:fs/promises";
import path from "node:path";
import {fileURLToPath} from "node:url";
import {createInterface} from "node:readline";
import {plotDateMs} from "../loggerhead/static/plots.mjs";

const require = createRequire(import.meta.url);
const engines = require(process.env.LOGGERHEAD_PLAYWRIGHT_MODULE || "playwright");
const engine = process.env.LOGGERHEAD_BROWSER_ENGINE || "chromium";
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const python = process.env.LOGGERHEAD_PYTHON || path.join(root, process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python");
const server = spawn(python, ["scripts/benchmark_plots.py", "--serve", "--rows", "600"], {
  cwd: root, env: {...process.env, PYTHONPATH: root}, stdio: ["pipe", "pipe", "pipe"], windowsHide: true,
});
let browser;
try {
  const address = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("Fixture server startup timed out")), 15000);
    server.on("exit", code => { clearTimeout(timer); reject(new Error(`Fixture server exited: ${code}`)); });
    server.stderr.on("data", data => process.stderr.write(data));
    const lines = createInterface({input: server.stdout});
    lines.on("line", line => {
      if (!line.startsWith("{")) return;
      clearTimeout(timer);
      resolve(JSON.parse(line));
    });
  });
  browser = await engines[engine].launch({headless: true,
    ...(engine === "chromium" && process.env.LOGGERHEAD_BROWSER_EXECUTABLE ? {executablePath: process.env.LOGGERHEAD_BROWSER_EXECUTABLE} : {}),
  });
  const context = await browser.newContext({viewport: {width: 1365, height: 900}, acceptDownloads: true,
    timezoneId: "America/New_York", locale: "en-US"});
  const page = await context.newPage();
  const errors = [], calls = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", entry => { if (entry.type() === "error") console.error("Browser:", entry.text()); });
  page.on("request", request => calls.push(request.url()));
  await page.goto(`http://127.0.0.1:${address.port}`);
  await page.waitForSelector("#heartbeatDot.ok");
  assert.equal(calls.filter(url => url.includes("/api/history")).length, 0);
  assert.equal(calls.filter(url => url.includes("plotly-basic")).length, 0);
  await page.getByRole("button", {name: "Plots", exact: true}).click();
  await page.waitForSelector('#plot[data-state="ready"]');
  await page.locator("#plotSummary").click();
  async function chooseReadings(streams) {
    for (const input of await page.locator("#plotStream input").all()) {
      await input.setChecked(streams.includes(await input.inputValue()));
    }
  }
  await chooseReadings(["temperature.water", "ph.probe", "analog.voltage", "water.level", "equipment.ac1"]);
  await page.waitForFunction(() => document.getElementById("plot").data?.length === 5);
  const chart = () => page.evaluate(() => {
    const element = document.getElementById("plot");
    return {traces: element.data.length, units: [element.layout.yaxis.title.text, element.layout.yaxis2.title.text],
      range: element.layout.xaxis.range, revision: element.layout.uirevision, width: element.getBoundingClientRect().width};
  });
  assert.equal((await chart()).traces, 5);
  assert.equal(await page.locator("#plot .cartesianlayer").first().locator(".scatterlayer .trace").count(), 5);
  const counts = calls.filter(url => url.includes("/api/history")).length;
  await page.locator("#plotStream input").first().evaluate(element => { element.dataset.identity = "preserved"; });
  await page.waitForTimeout(4300);
  assert.equal(calls.filter(url => url.includes("/api/history")).length, counts);
  assert.equal(await page.locator("#plotStream input").first().getAttribute("data-identity"), "preserved");
  await page.evaluate(async () => {
    const chart = document.getElementById("plot"), data = chart.data[0].x;
    await window.Plotly.relayout(chart, {"xaxis.range": [data[2], data[10]], "xaxis.autorange": false});
  });
  const zoomed = (await chart()).range;
  await page.getByRole("button", {name: "Refresh", exact: true}).click();
  await page.waitForSelector('#plot[data-state="ready"]');
  (await chart()).range.forEach((value, index) => {
    assert.ok(Math.abs(plotDateMs(value)-plotDateMs(zoomed[index])) < 1,
      `Refresh must preserve the zoomed time range: ${JSON.stringify({value, before: zoomed[index]})}`);
  });
  await page.locator('#plot [data-title="Pan"]').click();
  assert.equal(await page.evaluate(() => document.getElementById("plot")._fullLayout.dragmode), "pan");
  await page.evaluate(() => window.Plotly.Fx.hover(document.getElementById("plot"), [{curveNumber: 0, pointNumber: 3}]));
  assert.ok(await page.locator("#plot .hovertext").count());
  await page.evaluate(() => window.Plotly.Fx.unhover(document.getElementById("plot")));
  assert.equal(await page.locator('#plot [data-title="Share chart..."]').count(), 0);
  const downloadPromise = page.waitForEvent("download", {timeout: 10000}).catch(error => ({testError: error.message}));
  await page.locator('#plot [data-title="Download plot as a PNG"]').click();
  const download = await downloadPromise;
  if (download.testError) {
    console.error("Export notification:", await page.locator(".plotly-notifier").allTextContents());
    console.error("Page errors:", errors);
    throw new Error(download.testError);
  }
  assert.match(download.suggestedFilename(), /loggerhead-history.*\.png$/);
  assert.equal(await download.failure(), null);
  await page.locator(".plotly-notifier").evaluateAll(elements => elements.forEach(element => element.remove()));
  const screenshots = process.env.LOGGERHEAD_SCREENSHOT_DIR;
  if (screenshots) {
    await mkdir(screenshots, {recursive: true});
    await page.screenshot({path: path.join(screenshots, "plots-desktop.png"), fullPage: true});
  }
  await page.setViewportSize({width: 390, height: 844});
  await page.waitForTimeout(500);
  assert.ok((await chart()).width <= 366);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
  await page.selectOption("#lookback","604800");
  await page.waitForSelector('#plot[data-state="ready"]');
  assert.equal(await page.locator("#plot .rangeslider-container").count(), 0);
  assert.ok(calls.some(url => url.includes("lookback=604800")));
  if (screenshots) await page.screenshot({path: path.join(screenshots, "plots-mobile.png"), fullPage: true});
  await page.route("**/api/history?**", route => route.fulfill({status: 503, json: {ok: false, message: "database busy"}}));
  await page.getByRole("button", {name: "Refresh", exact: true}).click();
  await page.waitForSelector('#plot[data-state="error"]', {state:"attached"});
  assert.equal(await page.locator("#plot").isVisible(),false);
  assert.match(await page.locator("#plotMessage").textContent(), /database busy/);
  await page.unroute("**/api/history?**");
  await page.route("**/api/history?**", route => route.fulfill({json: {"temperature.water": []}}));
  await page.getByRole("button", {name: "Refresh", exact: true}).click();
  await page.waitForSelector('#plot[data-state="empty"]');
  await page.unroute("**/api/history?**");
  const fallPoints = [{ts: Date.parse("2026-11-01T05:30:00Z")/1000, value: 78, unit: "F"},
    {ts: Date.parse("2026-11-01T06:30:00Z")/1000, value: 79, unit: "F"}];
  await page.route("**/api/history?**", route => route.fulfill({json: {"temperature.water": fallPoints}}));
  await chooseReadings(["temperature.water"]);
  await page.waitForFunction(() => document.getElementById("plot").data?.[0]?.x?.length === 2);
  await page.evaluate(() => window.Plotly.relayout(document.getElementById("plot"), {"xaxis.autorange": true}));
  await page.waitForFunction(() => {
    const ticks = document.getElementById("plot").layout.xaxis.ticktext || [];
    return ticks.some(text => text.includes("EDT")) && ticks.some(text => text.includes("EST"));
  });
  assert.equal(await page.evaluate(() => {
    const chart = document.getElementById("plot");
    return Date.parse(chart.data[0].x[1])-Date.parse(chart.data[0].x[0]);
  }), 3600000);
  for (const [index, zone] of [[0, "EDT"], [1, "EST"]]) {
    await page.evaluate(index => window.Plotly.Fx.hover(document.getElementById("plot"), [{curveNumber: 0, pointNumber: index}]), index);
    const hover = await page.locator("#plot .hovertext").allTextContents();
    assert.ok(hover.some(text => text.includes("01:30:00") && text.includes(zone)), hover.join(" "));
    await page.evaluate(() => window.Plotly.Fx.unhover(document.getElementById("plot")));
  }
  const beforeZoom = calls.filter(url => url.includes("/api/history")).length;
  await page.evaluate(() => window.Plotly.relayout(document.getElementById("plot"), {
    "xaxis.range": ["2026-11-01T06:10:00Z", "2026-11-01T06:40:00Z"], "xaxis.autorange": false,
  }));
  await page.waitForFunction(() => document.getElementById("plot").layout.xaxis.ticktext.every(text => text.includes("EST")));
  assert.equal(calls.filter(url => url.includes("/api/history")).length, beforeZoom);
  assert.deepEqual(errors, []);
  // Recovered faults remain visible in Notifications after leaving Active Alarms.
  const diskKey = "health_disk_available_bytes";
  await page.route("**/api/status", async route => {
    const response = await route.fetch();
    const status = await response.json();
    for (const [id,value] of Object.entries({
      [diskKey]:17_345_000_000, health_disk_used_bytes:7_720_000_000,
      health_disk_used:3_121_828, health_disk_available:27_115_056,
      health_memory_used_bytes:176_182_272, health_memory_available:271_465_472, health_memory_total:447_647_744,
      health_swap_used_bytes:0, health_swap_available_bytes:446_689_280, health_swap_total_bytes:446_689_280,
    })) status.readings[id] = {id,value,unit:""};
    status.alarms["sensor:gpio:17:release"] = {active:false,priority:"high",message:"Release refused"};
    status.notifications = [{ts:status.time,category:"alarm_recovered",message:"GPIO 17 recovered",
      payload:JSON.stringify({fault:"Release refused"})}];
    await route.fulfill({json:status});
  });
  await page.getByRole("button",{name:"Dashboard",exact:true}).click();
  await page.locator("#notificationSummary").filter({hasText:"Notifications (1)"}).click();
  assert.match(await page.locator("#notificationList").textContent(), /GPIO 17 recovered.*Release refused/);
  assert.ok(!(await page.locator("#alarms").textContent()).includes("Release refused"));
  await page.getByRole("button",{name:"Diagnostics",exact:true}).click();
  const health = page.locator("#healthGrid");
  assert.equal(await health.getByText("Disk",{exact:true}).count(),1);
  assert.match(await health.textContent(), /7\.7 GB used17\.3 GB available/);
  assert.match(await health.textContent(), /RAM176\.2 MB used271\.5 MB available · 447\.6 MB total/);
  assert.match(await health.textContent(), /Swap0\.0 MB used446\.7 MB available · 446\.7 MB total/);
  assert.doesNotMatch(await health.textContent(), /3,121,828|27,115,056/);
  await page.unroute("**/api/status");
  // Exercise the real configuration endpoint, worker registry and SQLite
  // catalog together. Only the fixture's temporary simulation is reachable.
  const configTab = page.getByRole("button", {name: "Config", exact: true});
  const port = page.locator('#sensePorts [data-port="1"]');
  await configTab.click();
  await port.locator("summary").click();
  const save = async () => {
    const response = page.waitForResponse(r => r.url().endsWith("/api/config") && r.request().method() === "POST");
    await page.locator("#saveConfig").click();
    const body = await (await response).json();
    assert.equal(body.ok, true, body.message);
    await page.waitForFunction(() => !document.getElementById("config").inert);
    return body.config.sense_ports[0];
  };
  await port.getByLabel("Device", {exact:true}).selectOption("analog");
  await port.getByLabel("Name", {exact:true}).fill("Sump voltage");
  await port.getByLabel("Scale", {exact:true}).fill("2");
  assert.equal((await save()).name, "Sump voltage");
  await port.getByLabel("Name", {exact:true}).fill("Return voltage");
  await page.waitForTimeout(2200);
  assert.equal((await save()).name, "Return voltage");
  await port.getByLabel("Device", {exact:true}).selectOption("empty");
  assert.equal(await port.getByLabel("Name", {exact:true}).count(), 0);
  await page.locator("#cancelConfig").click();
  assert.equal(await port.getByLabel("Name", {exact:true}).inputValue(), "Return voltage");
  await port.getByLabel("Device", {exact:true}).selectOption("empty");
  const empty = await save();
  assert.equal(empty.name, "");
  assert.equal(empty.analog_scale, 1);
  const status = await (await page.request.get(`http://127.0.0.1:${address.port}/api/status`)).json();
  assert.equal("sense_port_1_analog" in status.sensor_workers, false);
  await page.reload();
  await page.waitForSelector("#heartbeatDot.ok");
  await configTab.click();
  await port.locator("summary").click();
  assert.match(await port.locator("summary").textContent(), /Port 1 · Empty/);
  await port.getByLabel("Device", {exact:true}).selectOption("hydros_skimmer");
  const desired = port.getByLabel("Desired state for alerts", {exact:true});
  assert.equal(await desired.inputValue(), "dry");
  assert.deepEqual(await desired.locator("option").evaluateAll(options => options.map(option => option.value)), ["dry","wet"]);
  assert.equal((await save()).device, "hydros_skimmer");
  await port.getByLabel("Device", {exact:true}).selectOption("binary");
  assert.equal(await port.getByLabel("Desired state for alerts").inputValue(), "submerged");
  assert.equal(await port.getByLabel("Name", {exact:true}).inputValue(), "");
  await page.locator("#cancelConfig").click();
  await page.getByRole("button", {name:"AC Outlets", exact:true}).click();
  const ac1 = page.getByRole("textbox", {name:"AC1 name", exact:true});
  await ac1.fill("Return pump & UV");
  await page.evaluate(() => window.refresh());
  assert.equal(await ac1.inputValue(), "Return pump & UV");
  await save();
  const renamed = await (await page.request.get(`http://127.0.0.1:${address.port}/api/status`)).json();
  assert.equal(renamed.config.equipment.find(item => item.id === "ac1").name, "Return pump & UV");
  assert.equal(renamed.config.equipment.find(item => item.id === "ac1").pin_or_outlet, "AC1");
  await ac1.fill("Discard this edit");
  await page.locator("#cancelConfig").click();
  assert.equal(await ac1.inputValue(), "Return pump & UV");
  await page.reload();
  await page.getByText("AC1 · Return pump & UV", {exact:true}).waitFor();
  assert.deepEqual(errors, []);
  assert.equal(calls.filter(url => url.startsWith("http") && new URL(url).hostname !== "127.0.0.1").length, 0);
  console.log("Browser checks passed: local assets, polling isolation, selection, multiple axes, zoom, pan, hover, PNG, desktop/mobile, errors, empty data, local timezone and DST.");
} finally {
  await browser?.close();
  const exited = new Promise(resolve => server.once("exit", resolve));
  if (server.exitCode === null) {
    server.stdin.on("error", () => {});
    server.stdin.end("shutdown\n");
    const timeout = setTimeout(() => server.kill(), 3000);
    try { await exited; } finally { clearTimeout(timeout); }
  }
}
