// 由 test_ui_browser.py 启动独立 Chrome。只连接该临时 profile 公布的本机 CDP 端口。
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { setTimeout as delay } from "node:timers/promises";

const port = Number(process.argv[2]);
assert(Number.isInteger(port) && port > 0 && port < 65536);
const tabs = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
const page = tabs.find(tab => tab.type === "page" && tab.url === "about:blank");
assert(page, "Missing isolated blank tab");
const ws = new WebSocket(`ws://127.0.0.1:${port}/devtools/page/${page.id}`);
await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
const pending = new Map();
const errors = [];
let nextId = 0;
ws.onmessage = ({ data }) => {
  const { id, method, params, result, error } = JSON.parse(data);
  if (method === "Runtime.exceptionThrown") {
    const details = params.exceptionDetails;
    errors.push(details.exception?.description ?? details.text);
  }
  if (method === "Page.javascriptDialogOpening") {
    errors.push(`Unexpected dialog: ${params.type}`);
    void cdp("Page.handleJavaScriptDialog", { accept: false });
  }
  if (!pending.has(id)) return;
  const { resolve, reject, timer } = pending.get(id);
  clearTimeout(timer);
  pending.delete(id);
  if (error) reject(new Error(error.message)); else resolve(result);
};
function cdp(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++nextId;
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`CDP timeout: ${method}`));
    }, 5000);
    pending.set(id, { resolve, reject, timer });
    ws.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const { result, exceptionDetails } = await cdp("Runtime.evaluate", {
    expression, awaitPromise: true, returnByValue: true,
  });
  if (exceptionDetails) throw new Error(exceptionDetails.exception?.description || exceptionDetails.text);
  return result.value;
}
async function until(condition) {
  const end = Date.now() + 2000;
  do {
    if (await evaluate(condition)) return;
    await delay(20);
  } while (Date.now() < end);
  throw new Error(`Timed out: ${condition}; ${await evaluate("document.body.innerText.slice(0, 180)")}`);
}

// esbuild 只在内存中添加轮询入口和状态读数，不修改渲染和事件处理路径。
function buildUi() {
  const { buildSync } = createRequire(`${process.cwd()}/package.json`)("esbuild");
  const code = readFileSync("main.ts", "utf8") + `
    Object.assign(window.qa, {
      poll: fetchIncrementalEvents, list: refreshMonitorRuns, select: selectRun, theme: applyDocumentTheme,
      toast: showToast,
      fullTrace: () => renderTraceView(currentRun, getMonitorTraceViewState(), { compact: false }),
      state: () => ({
        switching: scopeSwitching, active: activeRunId, current: currentRun?.run_id, pending: monitorSelectionPending,
        view: monitorView, runs: panelRuns.map(r => r.run_id), seq: panelRuns[0]?.latest_seq, model: currentRun?.model,
        draft: followupDrafts.get("thread-A")?.prompt ?? "",
      }),
    });`;
  return buildSync({
    stdin: { contents: code, resolveDir: process.cwd(), loader: "ts" },
    bundle: true, write: false, minify: true, charset: "utf8", target: "es2020", format: "iife",
  }).outputFiles[0].text;
}

// 在 about:blank 加载真实 HTML 和 CSS，CSP 阻止网络；所有请求均由内存夹具应答。
function installHost() {
  const sessions = ["A", "B"].map(id => ({
    session_id: id, title: `会话 ${id}`, project_name: `project-${id}`,
    running_count: 1, total_count: 1, group_count: 1,
  }));
  const started = Date.now() / 1000 - 150;
  const runs = Object.fromEntries(sessions.map(({ session_id: id }) => [id, {
    run_id: id, parent_session_id: id, thread_group_id: `thread-${id}`, turn_index: 1,
    status: "running", backend: "broker", active_turn_id: `turn-${id}`, can_steer_live: true,
    title: "检查界面", prompt: `合成任务 ${id}`, cwd: `/fixture/project-${id}`, mode: "read-only",
    model: "fixture-model", started_at: started, health: "stalled", health_reason: "已较长时间无新输出",
    timeout_sec: 600, context_usage_pct: 70, tokens_used: 345678,
  }]));
  const events = [{ seq: 1, kind: "steer", text: "请检查输入框", actor: "user", ts: 1 }];
  window.q = selector => document.querySelector(selector);
  window.qa = { runs, events, calls: [], unexpected: [] };
  window.fetch = async (url, options) => {
    if (url !== "/api/tool") { qa.unexpected.push("fetch"); throw new Error("Unexpected fetch"); }
    const { name, arguments: args } = JSON.parse(options.body);
    qa.calls.push({ name, ...args });
    const reply = data => Response.json({ structuredContent: data });
    const scope = name === "open_codex_panel" ? "A" : args.parent_session_id;
    const panel = { view: "panel", tab: "subagents", scope_session_id: scope ?? null, latest_session_id: "A",
      active_sessions: sessions, total_unclosed_runs: 2, other_sessions_runs: 1,
      runs: scope ? qa.scopeRuns?.[scope] ?? [runs[scope]] : Object.values(runs) };
    switch (name) {
      case "open_codex_panel": return reply({ ...panel, selected_run_id: "A" });
      case "list_runs":
        if (qa.blockScope === scope) await new Promise(resolve => { qa.release = resolve; });
        return reply(panel);
      case "get_run_events":
        if (qa.holdDetail === args.run_id) await new Promise(resolve => { qa.finishOld = resolve; });
        return reply({ ...runs[args.run_id], latest_seq: events.at(-1).seq,
          events: events.filter(e => e.seq > args.since_seq) });
      case "get_workbench_config": return reply(qa.workbench ?? {});
      case "sync_provider_models":
        if (!qa.limitTest) break;
        return reply({ ok: true, provider: args.provider, remote_models: qa.remoteModels });
      case "apply_catalog_sync":
        if (!qa.limitTest) break;
        await new Promise(resolve => { qa.finishCatalog = resolve; });
        qa.workbench.workbench_config.excluded_models = args.hide ?? [];
        return reply({ ok: true, workbench: qa.workbench });
      case "save_workbench_config":
        if (!qa.limitTest) break;
        Object.assign(qa.workbench.workbench_config, args);
        qa.workbench.max_concurrent_runs = args.mapping.max_concurrent_runs;
        return reply({ ...qa.workbench, saved: qa.workbench.workbench_config });
      case "send_followup":
      case "retry_run":
        if (!qa.capacity) break;
        return reply({ ...qa.capacity, run_id: args.run_id });
      case "get_update_status": return reply({ status: "idle" });
      case "cancel_run":
        if (qa.blockCancel) await new Promise(resolve => { qa.acceptCancel = resolve; });
        return reply({ run_id: args.run_id, status: "interrupting" });
    }
    qa.unexpected.push(name); throw new Error(`Unexpected RPC: ${name}`);
  };
}

const html = readFileSync("index.html", "utf8")
  .replace('<link rel="stylesheet" href="./styles.css" />', () => `
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
    <meta name="agy-codex-surface" content="sidecar">
    <style>${readFileSync("styles.css", "utf8")}</style>`)
  .replace('<script type="module" src="./bundle.js"></script>', "");
const bundle = buildUi();
async function loadPage(width, content) {
  await cdp("Emulation.setDeviceMetricsOverride", { width, height: 800, deviceScaleFactor: 1, mobile: false });
  await cdp("Page.navigate", { url: "about:blank" });
  const { frameTree } = await cdp("Page.getFrameTree");
  await cdp("Page.setDocumentContent", { frameId: frameTree.frame.id, html: content });
}
async function mount(width) {
  await loadPage(width, html);
  await evaluate(`(${installHost})();\n${bundle}`);
  await until(`!qa.state().pending && qa.state().seq === 1 && !!q('.trace-shell-compact')`);
  await evaluate(`qa.theme("light")`);
}

async function test(name, run, width = 420, beforeMount) {
  try {
    errors.length = 0;
    const control = await beforeMount?.(width);
    await mount(width);
    const result = await run(control);
    assert.deepEqual(await evaluate("qa.unexpected"), []);
    assert.deepEqual(errors, []);
    console.log(`PASS ${name}: ${JSON.stringify(result)}`);
  } catch (error) {
    process.exitCode = 1;
    console.error(`FAIL ${name}: ${error.stack}`);
  }
}

async function point(selector) {
  const coords = await evaluate(`(() => {
    const el = q(${JSON.stringify(selector)});
    if (!el?.checkVisibility()) return null;
    const rect = el.getBoundingClientRect();
    const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
    return x > 0 && x < innerWidth && y > 0 && y < innerHeight ? {x, y} : null;
  })()`);
  assert(coords, `Not visible: ${selector}`);
  return coords;
}
const move = coords => cdp("Input.dispatchMouseEvent", { type: "mouseMoved", ...coords });
async function click(selector, onPress) {
  const coords = await point(selector);
  await move(coords);
  const mouse = { ...coords, button: "left", clickCount: 1 };
  await cdp("Input.dispatchMouseEvent", { type: "mousePressed", ...mouse, buttons: 1 });
  try {
    if (onPress) await onPress();
  } finally {
    await cdp("Input.dispatchMouseEvent", { type: "mouseReleased", ...mouse, buttons: 0 });
  }
}

// 通过真实增量轮询入口制造必须渲染的变化，不直接调用 render()。
async function refresh(extra = {}) {
  const updated = await evaluate(`(async () => {
    const run = qa.runs.A;
    run.tokens_used++;
    run.model = "poll-" + run.tokens_used;
    run.health_reason = "已较长时间无新输出 " + run.tokens_used;
    Object.assign(run, ${JSON.stringify(extra)});
    await qa.poll();
    return qa.state().model === run.model;
  })()`);
  assert(updated, "The event poll did not update the active run");
}

// 不预先过滤 isTrusted。记录 Chrome 原生编辑路径的完整证据，区分事件缺失与信任位差异。
async function driveIme(selector, inspect = () => {}) {
  await evaluate(`{
    window.imeNode = q('${selector}');
    window.imeLog = [];
    for (const type of ['compositionstart', 'compositionupdate', 'compositionend', 'beforeinput', 'input']) {
      window.addEventListener(type, e => imeLog.push({
        type: e.type, isTrusted: e.isTrusted, sameNode: e.target === imeNode, data: e.data,
        inputType: e.inputType, isComposing: e.isComposing, value: imeNode.value,
      }), true);
    }
  }`);
  try {
    await inspect("", "", false);
    await click(selector);
    await cdp("Input.insertText", { text: "请先" });
    await inspect("请先", "请先", true);
    for (const text of ["ni", "nihao"]) {
      await cdp("Input.imeSetComposition", { text, selectionStart: text.length, selectionEnd: text.length });
      await inspect(`请先${text}`, "请先", true);
    }
    await cdp("Input.insertText", { text: "你好" });
    await evaluate("new Promise(resolve => requestAnimationFrame(() => resolve()))");
    await inspect("请先你好", "请先你好", true);
    assert.equal(await evaluate("imeNode.value"), "请先你好");
    return await evaluate("imeLog");
  } catch (error) {
    console.error(`IME ${selector}: ${JSON.stringify(await evaluate('imeLog'))}`);
    throw error;
  }
}
async function nativeIme(width) {
  // 独立的空文档，不加载产品 JS/CSS，也不派发合成 DOM 事件。
  await loadPage(width, '<!doctype html><input type="text" id="native-ime" maxlength="4096">');
  await evaluate("void (window.q = selector => document.querySelector(selector))");
  return driveIme("#native-ime");
}
async function checkIme(control) {
  const seen = await driveIme("#steer-prompt", async (value, draft, focused) => {
    await refresh();
    const state = await evaluate(`({
      sameNode: imeNode === q('#steer-prompt') && imeNode.isConnected,
      value: q('#steer-prompt')?.value, draft: qa.state().draft, focused: imeNode === document.activeElement,
    })`);
    assert.deepEqual(state, { sameNode: true, value, draft, focused });
  });
  const details = JSON.stringify({ native: control, sidecar: seen });
  const events = type => seen.filter(e => e.type === type);
  assert(seen.every(e => e.sameNode), details);
  assert.equal(events("compositionstart").length, 1, details);
  assert(events("compositionstart")[0].isTrusted, details);
  for (const text of ["ni", "nihao"]) {
    assert(events("compositionupdate").some(e => e.isTrusted && e.data === text), details);
    assert(events("input").some(e => e.isTrusted && e.isComposing && e.value === `请先${text}`), details);
  }
  assert.equal(events("compositionend").length, 1, details);
  // 提交的事件顺序、信任位、组合状态与输入值都必须和同一浏览器的纯原生对照一致。
  assert.deepEqual(seen, control, details);
  const summary = list => list.filter(e => e.type.startsWith("composition")).map(e => [e.type, e.data, e.isTrusted]);
  return { sameNode: true, value: "请先你好", native: summary(control), sidecar: summary(seen) };
}

async function checkPointer() {
  await evaluate(`{ qa.back = q('#detail-back-overview-btn'); qa.clicks = 0;
    qa.back.addEventListener('click', e => { if (e.isTrusted) qa.clicks++; }); }`);
  await click("#detail-back-overview-btn", async () => {
    await refresh();
    await refresh();
    assert(await evaluate(`qa.back.isConnected && qa.back === q('#detail-back-overview-btn')`),
      "Header replaced while the button was held");
  });
  await until(`q('[data-overview-card="A"]')?.textContent.includes(qa.runs.A.model)`);
  const clicks = await evaluate("qa.clicks");
  assert.equal(clicks, 1);
  return { pollsDuringPress: 2, trustedClicks: clicks };
}

async function checkPopover(kind) {
  const css = `.trace-${kind}-popover`;
  const trigger = `[popovertarget^="trace-${kind}-pop-"]`;
  await click(trigger);
  const opened = `q('${css}')?.matches(':popover-open')`;
  await until(opened);
  const id = await evaluate(`q('${css}').id`);
  // 焦点留在更多菜单按钮上时，页脚可以合法地推迟替换。移开焦点，强制经过保留弹框的路径。
  await evaluate("document.activeElement.blur()");
  assert(await evaluate(opened));
  // model 改写页头，pinned 改写页脚。不能只测一次不改变目标槽的空刷新。
  await refresh({ pinned: true });
  await until(kind === "info"
    ? `q('.trace-model-name').textContent === qa.runs.A.model`
    : `q('${css} [data-pin-next="0"]') !== null`);
  assert.equal(await evaluate(`q('${css}:popover-open')?.id`), id, `${kind} closed on refresh`);
  return id;
}

async function openRail() {
  await move({ x: 300, y: 4 });
  await move(await point(".prompt-rail-tick"));
  await until(`!!q('.prompt-jump-rail.is-open') && q('.prompt-rail-popover').checkVisibility() && getComputedStyle(q('.prompt-rail-popover')).opacity === '1'`);
}
async function checkRailUpdate() {
  await openRail();
  await evaluate(`{
    qa.rail = q('.prompt-jump-rail');
    qa.events.push({ seq: 2, kind: 'steer', actor: 'user', text: '继续检查', ts: 2 });
  }`);
  await refresh();
  await until(`document.querySelectorAll('.prompt-rail-tick').length === 3`);
  assert(await evaluate(`qa.rail === q('.prompt-jump-rail.is-open') &&
    q('.prompt-rail-popover').checkVisibility({visibilityProperty: true, opacityProperty: true})`), "Rail replaced or closed");
  return { ticks: 3, sameNode: true, open: true };
}
async function checkTick() {
  await openRail();
  const { x, y } = await point(".prompt-rail-tick");
  assert(await evaluate(`document.elementFromPoint(${x}, ${y})?.closest('button') === q('.prompt-rail-tick')`),
    "Popover covers the tick center");
  await evaluate(`q('.prompt-rail-tick').addEventListener('click', e => { qa.hit = e.isTrusted; })`);
  await click(".prompt-rail-tick");
  await until(`qa.hit && !!q('.prompt-jump-rail.is-dismissed')`);
  await move({ x: 300, y: 4 });
  await until(`!q('.prompt-jump-rail.is-open') && !q('.prompt-rail-popover').checkVisibility({visibilityProperty: true, opacityProperty: true})`);
  return { x, y, trustedClick: true };
}

async function pressTab() {
  for (const type of ["rawKeyDown", "keyUp"]) {
    await cdp("Input.dispatchKeyEvent", { type, key: "Tab", code: "Tab", windowsVirtualKeyCode: 9 });
  }
}
async function checkRailKeyboard() {
  await move({ x: 300, y: 4 });
  await evaluate(`{
    qa.tick = q('.prompt-rail-tick');
    qa.tick.addEventListener('click', e => { qa.activated = e.isTrusted && e.detail === 0; });
    qa.tick.focus();
  }`);
  const visible = `q('.prompt-rail-popover').checkVisibility()`;
  assert(await evaluate(visible));
  const enter = { key: "Enter", code: "Enter", windowsVirtualKeyCode: 13 };
  await cdp("Input.dispatchKeyEvent", { ...enter, type: "keyDown", text: "\r" });
  await cdp("Input.dispatchKeyEvent", { ...enter, type: "keyUp" });
  await until(`qa.activated && !!q('.prompt-jump-rail.is-dismissed')`);
  assert(await evaluate(`document.activeElement === qa.tick && !${visible}`));
  await pressTab();
  assert(await evaluate(`document.activeElement === qa.tick.nextElementSibling && !${visible}`));
  await evaluate(`q('#steer-prompt').focus()`);
  assert(await evaluate(`!q('.prompt-jump-rail.is-dismissed') && !${visible}`));
  await evaluate(`qa.tick.focus()`);
  assert(await evaluate(visible));
  return { keyboardJump: true, closedWithinRail: true, reopened: true };
}

async function checkNarrowStyles() {
  // 非紧凑页脚在当前监控页默认不显示，使用实际模板单独测量窄栏换行。
  const sizes = await evaluate(`(() => {
    const fixture = document.createElement('div');
    fixture.style.cssText = 'position:fixed;top:0;left:0;width:160px';
    const template = document.createElement('template');
    template.innerHTML = qa.fullTrace();
    const footer = template.content.querySelector('.trace-footer:not(.trace-footer-compact)');
    const input = footer?.querySelector('.steer-form > input');
    const submit = footer?.querySelector('.steer-form > [type="submit"]');
    if (!input || !submit) throw new Error('Missing non-compact steering controls');
    fixture.innerHTML = '<pre><code>block</code></pre><code>inline</code><div class="context-track"></div>';
    fixture.prepend(footer);
    document.body.append(fixture);
    const result = { input: input.clientWidth, wrapped: submit.getBoundingClientRect().top >= input.getBoundingClientRect().bottom,
      block: getComputedStyle(fixture.querySelector('pre > code')).paddingLeft,
      inline: getComputedStyle(fixture.querySelector(':scope > code')).paddingLeft,
      track: getComputedStyle(fixture.querySelector('.context-track')).overflow };
    fixture.style.width = '340px';
    result.sameLine = submit.getBoundingClientRect().top < input.getBoundingClientRect().bottom;
    fixture.remove();
    return result;
  })()`);
  assert(sizes.input > 90 && sizes.wrapped && sizes.sameLine, JSON.stringify(sizes));
  assert.equal(sizes.block, '0px');
  assert.notEqual(sizes.inline, '0px');
  assert.equal(sizes.track, 'hidden');
  await evaluate(`{
    qa.prefix = 'long-provider-'.repeat(10);
    qa.workbench = {
      models: [qa.prefix + '/a', 'other/b'].map(slug => ({slug, display_name:slug, supported_reasoning_levels:['medium']})),
      providers: [], standard_efforts: ['medium'], effective_defaults: {},
      workbench_config: {defaults:{}, mapping:{}, presets:{}, custom_models:[], excluded_models:[]},
    };
  }`);
  await click('.narrow-only-nav[data-nav-tab="models"]');
  await until(`!!q('#manage-models-btn')`);
  await evaluate(`q('#manage-models-btn').scrollIntoView({block:'center'})`);
  await click('#manage-models-btn');
  const selector = '[data-manager-filter^="prefix:long-"]';
  await until(`!!q('${selector}')`);
  const pill = await evaluate(`(() => {
    const btn = q('${selector}');
    btn.scrollIntoView({block:'center'});
    return { width:btn.offsetWidth, container:btn.parentElement.clientWidth, clipped:btn.scrollWidth > btn.clientWidth,
      ellipsis:getComputedStyle(btn).textOverflow, titled:btn.title === qa.prefix };
  })()`);
  assert(pill.width <= pill.container && pill.clipped && pill.ellipsis === 'ellipsis' && pill.titled, JSON.stringify(pill));
  await click(selector);
  await until(`q('${selector}').getAttribute('aria-pressed') === 'true' && document.querySelectorAll('.manager-group').length === 1`);
  return { sizes, pill };
}

async function checkModelLimits() {
  await evaluate(`{
    qa.limitTest = true;
    const model = slug => ({slug,display_name:slug,source:'catalog',supported_reasoning_levels:['medium']});
    qa.remoteModels = [model('remote/new')];
    qa.workbench = {
      models: ['fixture/expensive', 'fixture/fast'].map(model),
      providers:[{id:'fixture', base_url:'https://fixture.invalid/v1'}], standard_efforts:['medium'],
      effective_defaults:{model:'fixture/expensive',provider:'fixture'}, max_concurrent_runs:5,
      workbench_config:{defaults:{model:'fixture/expensive',provider:'fixture',config_mode:'isolated'},
        mapping:{max_concurrent_runs:5,catalog_mode:'auto',effort_policy:'clamp_with_warning',context_window_policy:'same_model_only'},
        limits:{model_concurrency_limits:{'retired/model':2}}, presets:{},custom_models:[],excluded_models:[]},
    };
    qa.saves = () => qa.calls.filter(c => c.name === 'save_workbench_config');
    qa.catalogWrites = () => qa.calls.filter(c => c.name === 'apply_catalog_sync');
  }`);
  const first = '[data-model-limit="fixture/expensive"]', second = '[data-model-limit="fixture/fast"]';
  const remote = '[data-model-limit="remote/new"]', orphan = '[data-model-limit="retired/model"]';
  const save = '#manager-save-done-btn', manage = '#manage-models-btn';
  const close = '#close-model-manager-btn', global = '#cfg-map-max-conc';
  const filter = name => `[data-manager-filter="${name}"]`;
  const scroll = selector => evaluate(`q(${JSON.stringify(selector)}).scrollIntoView({block:'center',behavior:'instant'})`);
  const tap = async selector => { await scroll(selector); await click(selector); };
  // 使用原生按键验证 input/change，而不是直接调用控制器。
  const choose = async (selector, key, windowsVirtualKeyCode, expected) => {
    await scroll(selector);
    await evaluate(`{
      const field = q('${selector}');
      field.focus(); qa.trustedChange = false;
      field.addEventListener('change', e => { qa.trustedChange = e.isTrusted; }, {once:true});
    }`);
    for (const type of ['rawKeyDown','keyUp']) {
      await cdp('Input.dispatchKeyEvent', {type, key, code:key, windowsVirtualKeyCode});
    }
    assert.deepEqual(await evaluate(`[qa.trustedChange,q('${selector}').value]`),[true,expected]);
  };
  await click('.narrow-only-nav[data-nav-tab="models"]');
  await until(`!!q('${manage}')`);
  assert.equal(await evaluate(`q('#cfg-model-limits')`),null);
  await tap(manage); await until(`!!q('${remote}')`);
  assert(await evaluate(`q('${first}').checkVisibility() && q('${orphan}').value === '2' &&
    q('${first}').closest('label').scrollWidth <= q('${first}').closest('label').clientWidth &&
    q('.dirty-save-bar').hidden && q('${save}').hidden`));
  await choose(first,'ArrowDown',40,'1');
  assert(await evaluate(`!q('${save}').hidden && !q('.dirty-save-bar').hidden && q('${close}').textContent === '仅收起'`));
  const dirtyBarHit = await evaluate(`(() => {
    qa.toast('这是一条非常长的配置提示'.repeat(40));
    const button = q('#save-workbench-btn-sticky').getBoundingClientRect();
    const toast = q('#toast-bar');
    return { pointer:getComputedStyle(toast).pointerEvents, width:toast.getBoundingClientRect().width,
      above:toast.getBoundingClientRect().bottom <= q('.dirty-save-bar').getBoundingClientRect().top,
      hit:document.elementFromPoint(button.x+button.width/2,button.y+button.height/2)?.closest('button')?.id };
  })()`);
  assert.equal(dirtyBarHit.pointer,'none');
  assert(dirtyBarHit.width <= 332 && dirtyBarHit.above);
  assert.equal(dirtyBarHit.hit,'save-workbench-btn-sticky');
  await tap('#discard-workbench-btn');
  await until(`q('.dirty-save-bar').hidden && q('${first}').value === ''`);
  await choose(first,'ArrowDown',40,'1');
  await tap(filter('limited'));
  assert(await evaluate(`q('${filter('limited')}').textContent.includes('已设限') && q('${first}') && !q('${second}') && q('${orphan}')`));
  await tap(filter('all'));
  await choose(second,'End',35,'5');
  await choose(remote,'ArrowDown',40,'1');
  assert.deepEqual(await evaluate('qa.catalogWrites()'),[]);
  await tap(close);
  assert(await evaluate(`!q('#model-manager-panel') && !q('.dirty-save-bar').hidden && qa.saves().length === 0`));
  await tap(global);
  await evaluate(`q('${global}').select()`);
  await cdp('Input.insertText',{text:'3'});
  await tap(manage); await until(`!!q('${second}')`);
  assert(await evaluate(`q('${global}').value === '3' && q('${second}').value === '5' &&
    q('${second}').getAttribute('aria-invalid') === 'true' && !q('${second} option[value="4"]')`));
  await tap(filter('prefix:remote'));
  assert.equal(await evaluate(`q('${second}')`),null);
  await tap(save);
  await until(`q('#toast-msg').textContent.includes('全局上限 3') && qa.saves().length === 0 &&
    document.activeElement === q('${second}') && q('${filter('limited')}').getAttribute('aria-pressed') === 'true'`);
  // 降到有效限额后隐藏模型，仅启用筛选不显示它，但保存不得丢限额。
  await choose(second,'Home',36,'');
  await choose(second,'ArrowDown',40,'1');
  await choose(second,'ArrowDown',40,'2');
  const hide = '[data-manager-switch="fixture/fast"]';
  await tap(hide);
  await until(`!!qa.finishCatalog && q('${save}').disabled && q('#save-workbench-btn-sticky').disabled`);
  await tap(save);
  assert.equal(await evaluate('qa.saves().length'),0);
  await evaluate('qa.finishCatalog()');
  await until(`!q('${save}').disabled && !q('${hide}').checked && q('${second}').value === '2'`);
  await tap(filter('on'));
  assert.equal(await evaluate(`q('${second}')`),null);
  await tap(save);
  await until(`!q('#model-manager-panel') && q('.dirty-save-bar').hidden && qa.saves().length === 1`);
  const saved = await evaluate('qa.saves()[0]');
  assert.equal(saved.mapping.max_concurrent_runs,3);
  assert.deepEqual(saved.limits,{model_concurrency_limits:{'fixture/expensive':1,'fixture/fast':2,'remote/new':1,'retired/model':2}});
  assert.deepEqual(saved.excluded_models,['fixture/fast']);
  await tap(manage); await tap(filter('limited'));
  assert(await evaluate(`q('${orphan}').closest('.manager-orphan-group').textContent.includes('仅保留限额记录')`));
  await choose(orphan,'Home',36,'');
  await tap(save);
  await until(`!q('#model-manager-panel') && q('.dirty-save-bar').hidden && qa.saves().length === 2`);
  assert.deepEqual(await evaluate('qa.saves()[1].limits'),{model_concurrency_limits:{'fixture/expensive':1,'fixture/fast':2,'remote/new':1}});
  assert.equal(await evaluate('qa.catalogWrites().length'),1);
  return { global:3, savedHidden:2, remote:1, blockedOverflow:true, clearedOrphan:true };
}

async function checkModelCapacity() {
  await evaluate(`qa.capacity = {ok:false,reason_code:'model_capacity_exhausted',model:'fixture/expensive',
    active_for_model:1,model_limit:1,active_run_ids:['holder-1'],error:'capacity exceeded'}`);
  await refresh({ status:'done', can_resume_next_turn:true, model:'fixture/expensive', health:'healthy' });
  await until(`!!q('#followup-prompt')`);
  await click('#followup-prompt');
  await cdp('Input.insertText',{text:'保留这段草稿'});
  const check = async label => {
    await until(`q('[data-control-feedback]')?.textContent.includes('${label}')`);
    assert.match(await evaluate(`q('[data-control-feedback]').innerText`), /fixture\/expensive.*已达并发上限.*1\/1.*holder-1/);
    assert.deepEqual(await evaluate(`[qa.state().current,qa.state().draft,q('#followup-prompt').value,q('#followup-submit-btn').disabled]`),
      ['A','保留这段草稿','保留这段草稿',false]);
  };
  await click('#followup-submit-btn'); await check('同线程继续失败');
  await click('[popovertarget="trace-more-pop-A"]');
  await until(`q('#trace-more-pop-A')?.matches(':popover-open')`);
  await click('[data-retry-run="A"]'); await check('新任务重试失败');
  const attempts = await evaluate(`qa.calls.filter(c=>['send_followup','retry_run'].includes(c.name)).map(c=>[c.name,c.run_id,c.prompt ?? ''])`);
  assert.deepEqual(attempts,[['send_followup','A','保留这段草稿'],['retry_run','A','']]);
  return { followup:1, retry:1, draftPreserved:true };
}

async function checkTab() {
  await click("#steer-prompt");
  assert(await evaluate(`document.activeElement === q('#steer-prompt')`));
  await pressTab();
  const target = await evaluate(`document.activeElement.id`);
  assert.equal(target, "steer-submit-btn");
  assert(await evaluate(`document.activeElement.matches('[data-steer-form] [type=submit]') &&
    document.activeElement.textContent.includes('盘中插话')`));
  return target;
}
const cancellations = () => evaluate(`qa.calls.filter(c => c.name === 'cancel_run').map(c => c.run_id)`);
async function checkStop() {
  await evaluate("qa.blockCancel = true");
  await click("#stop-run-btn");
  assert.deepEqual(await cancellations(), []);
  await until(`q('#stop-run-btn').textContent.includes('确认停止')`);
  await click("#stop-run-btn");
  await until(`!!qa.acceptCancel && q('#stop-run-btn').disabled`);
  await click("#stop-run-btn");
  assert.deepEqual(await cancellations(), ["A"]);
  await evaluate("qa.acceptCancel()");
  await until(`!q('#stop-run-btn').disabled && !qa.state().pending`);
  return { firstClickCalls: 0, total: await cancellations() };
}

// 用浏览器把实际 computed color (含 color-mix 和透明度) 合成到 sRGB 再求对比度。
function readContrast(selector) {
  const el = q(selector);
  const ctx = document.createElement("canvas").getContext("2d");
  const paint = color => { ctx.fillStyle = color; ctx.fillRect(0, 0, 1, 1); };
  function luminance() {
    const rgb = Array.from(ctx.getImageData(0, 0, 1, 1).data).slice(0, 3).map(n => {
      const c = n / 255;
      return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
  }
  const backgrounds = [];
  for (let node = el; node; node = node.parentElement) backgrounds.push(getComputedStyle(node).backgroundColor);
  paint("white");
  backgrounds.reverse().forEach(paint);
  const bg = luminance();
  paint(getComputedStyle(el).color);
  const fg = luminance();
  return { selector, bg, ratio: (bg + 0.05) / (fg + 0.05) };
}
async function checkLight() {
  const root = await evaluate(`({ theme: document.documentElement.dataset.theme,
    host: getComputedStyle(document.documentElement).getPropertyValue('--color-background-primary') })`);
  assert.deepEqual(root, { theme: "light", host: "" });
  const samples = [];
  const sample = async selector => samples.push(await evaluate(`(${readContrast})('${selector}')`));
  await sample("#steer-prompt");
  await openRail();
  await sample(".prompt-rail-popover-head");
  for (const kind of ["info", "more"]) {
    const trigger = `[popovertarget^="trace-${kind}-pop-"]`;
    await click(trigger);
    await until(`!!q('.trace-${kind}-popover:popover-open')`);
    await sample(`.trace-${kind}-popover`);
    await click(trigger);
  }
  assert(samples.every(({ bg, ratio }) => bg > 0.5 && ratio >= 4.5), JSON.stringify(samples));
  return samples.map(({ selector, ratio }) => [selector, +ratio.toFixed(2)]);
}
async function measureBadge() {
  const selector = '.overview-card-meta .badge-warn';
  const rect = ({ left, top, right, bottom }) => ({ left, top, right, bottom });
  const name = el => el ? `${el.tagName}#${el.id}.${Array.from(el.classList).join('.')}` : null;
  const visibility = { contentVisibilityAuto: true, opacityProperty: true, visibilityProperty: true };
  // 总览卡使用 content-visibility:auto。先等字体、有限过渡和连续三帧稳定的布局；
  // 不用命中或裁切断言作为等待条件，以免把真实遮挡重试成通过。
  await document.fonts.ready;
  const start = performance.now();
  let badge, previous, stable = 0, frames = 0, animations, geometry;
  do {
    await new Promise(resolve => requestAnimationFrame(resolve));
    frames++;
    const next = q(selector);
    if (!next) throw new Error('Badge disappeared before layout settled');
    geometry = {
      badge: rect(next.getBoundingClientRect()), meta: rect(next.closest('.overview-card-meta').getBoundingClientRect()),
      card: rect(next.closest('.overview-card').getBoundingClientRect()),
    };
    // 排除运行指示灯的无限动画及滚动驱动动画。
    animations = document.getAnimations().filter(a => a.timeline === document.timeline &&
      (a.pending || a.playState === 'running') && Number.isFinite(a.effect?.getComputedTiming().endTime))
      .map(a => a.transitionProperty ?? a.animationName ?? 'animation');
    const key = JSON.stringify(geometry);
    if (document.fonts.status !== 'loaded' || animations.length || !next.checkVisibility({ contentVisibilityAuto: true })) {
      stable = 0;
    } else {
      stable = next === badge && previous === key ? stable + 1 : 1;
    }
    previous = key;
    badge = next;
  } while (stable < 3 && performance.now() - start < 1800);

  // 浏览器计算祖先溢出和视口裁切；另在左右边缘与中心做命中测试，排除实际遮挡。
  const entry = await new Promise(resolve => {
    const observer = new IntersectionObserver(([sample]) => { observer.disconnect(); resolve(sample); });
    observer.observe(badge);
  });
  const { badge: box, meta } = geometry;
  const inside = bounds => box.left >= bounds.left - 0.5 && box.right <= bounds.right + 0.5 &&
    box.top >= bounds.top - 0.5 && box.bottom <= bounds.bottom + 0.5;
  const y = (box.top + box.bottom) / 2;
  const hits = [box.left + 1, (box.left + box.right) / 2, box.right - 1].map(x => {
    const target = document.elementFromPoint(x, y);
    return { x, y, target: name(target), hit: badge.contains(target) };
  });
  const checks = {
    settled: stable >= 3 && badge === q(selector) && JSON.stringify(rect(badge.getBoundingClientRect())) === JSON.stringify(box),
    visible: badge.checkVisibility(visibility) && box.right > box.left && box.bottom > box.top,
    withinMeta: inside(meta), unclipped: entry.isIntersecting && inside(entry.intersectionRect),
    textFits: badge.scrollWidth <= badge.clientWidth + 1 && badge.scrollHeight <= badge.clientHeight + 1,
    unobstructed: hits.every(sample => sample.hit),
  };
  return {
    width: innerWidth, text: badge.textContent, checks, geometry, frames, stable, animations,
    elapsedMs: Math.round(performance.now() - start), intersection: rect(entry.intersectionRect), ratio: entry.intersectionRatio,
    scroll: [badge.scrollWidth, badge.scrollHeight], client: [badge.clientWidth, badge.clientHeight], hits,
  };
}
async function checkBadge() {
  await refresh({ model: "long-model-name-".repeat(6) });
  await click("#detail-back-overview-btn");
  await until(`!!q('.overview-card-meta .badge-warn')`);
  const result = await evaluate(`(${measureBadge})()`);
  assert.equal(result.width, 360);
  assert.equal(result.text, "输出停滞");
  const failed = Object.keys(result.checks).filter(key => !result.checks[key]);
  assert(!failed.length, `Badge failed (${failed.join(', ')}): ${JSON.stringify(result)}`);
  return { width: result.width, ...result.geometry.badge, frames: result.frames, ratio: result.ratio };
}

async function checkSequence() {
  const result = await evaluate(`(async () => {
    const series = [qa.state().seq];
    const start = qa.calls.length;
    for (let i = 0; i < 3; i++) {
      await qa.list(); series.push(qa.state().seq);
      if (i === 1) qa.events.push({ seq: 2, kind: 'log', text: '新事件' });
      await qa.poll(); series.push(qa.state().seq);
    }
    const requests = qa.calls.slice(start);
    return { series, lists: requests.filter(c => c.name === 'list_runs').length,
      cursors: requests.filter(c => c.name === 'get_run_events').map(c => c.since_seq) };
  })()`);
  assert.deepEqual(result, { series: [1, 1, 1, 1, 2, 2, 2], lists: 3, cursors: [1, 1, 2] });
  return result;
}

async function changeScope(id) {
  await evaluate(`{
    const select = Array.from(document.querySelectorAll('[data-scope-select]')).find(s => s.checkVisibility());
    select.value = '${id}';
    if (select.value !== '${id}') throw new Error('Missing session option');
    select.dispatchEvent(new Event('change', { bubbles: true }));
  }`);
}
async function openDetail(id) {
  await until(`qa.state().runs.join() === '${id}' && !qa.state().switching && !qa.state().pending`);
  if (await evaluate(`!!q('[data-open-detail-run="${id}"]')`)) await click(`[data-open-detail-run="${id}"]`);
  await until(`qa.state().current === '${id}' && !qa.state().pending && q('#stop-run-btn')?.dataset.stopRun === '${id}'`);
}
async function checkCachedSwitch() {
  // 先在真实选择器中预热 B、回到 A。再次切 B 时保持 B 的 list_runs 未决，
  // 并在这个窗口释放旧 A 详情请求，防止只验证网络刷新后的正常状态。
  await changeScope("B");
  await openDetail("B");
  await changeScope("A");
  await openDetail("A");
  await evaluate(`{
    qa.oldButton = q('#stop-run-btn');
    qa.holdDetail = 'A'; qa.blockScope = 'B';
    // 返回 void，避免 Runtime.evaluate 的 awaitPromise 卡在刻意挂起的请求上。
    void (qa.oldSelection = qa.select('A', true));
  }`);
  await until(`!!qa.finishOld`);
  await changeScope("B");
  await until(`!!qa.release`);
  const safeWindow = async () => {
    const state = await evaluate(`qa.state()`);
    assert.deepEqual(state.runs, ["B"], "Expected cached B before its list request resolves");
    assert.notEqual(state.active, "A");
    assert.notEqual(state.current, "A");
    assert(await evaluate(`!q('[data-stop-run="A"], [data-steer-input="A"], [data-trace-run="A"], #prompt-anchor-A')`));
  };
  await safeWindow();
  await evaluate(`(async () => {
    qa.holdDetail = null;
    qa.finishOld(); await qa.oldSelection;
    qa.oldButton.click(); qa.oldButton.click();
  })()`);
  await safeWindow();
  assert.deepEqual(await cancellations(), []);
  await evaluate(`{ qa.blockScope = null; qa.release(); }`);
  await openDetail("B");
  await click("#stop-run-btn");
  assert.deepEqual(await cancellations(), []);
  await click("#stop-run-btn");
  assert.deepEqual(await cancellations(), ["B"]);
  return { cached: "B", lateSelection: "A", cancellations: ["B"] };
}

async function checkFocusedScopeSwitch() {
  // B 的旧缓存另有结束卡片，放行后的新列表才只有一个运行组。
  await evaluate(`qa.scopeRuns = {
    A:[{...qa.runs.A,status:'done'}, {...qa.runs.A,run_id:'A2',thread_group_id:'thread-A2',status:'done'}],
    B:[qa.runs.B, {...qa.runs.B,run_id:'B2',thread_group_id:'thread-B2',status:'done'}],
  }`);
  await changeScope('B');
  await until(`!qa.state().switching && !!q('[data-open-detail-run="B2"]:enabled')`);
  const startChange = async id => evaluate(`{
    const select = qa.focusedScope = q('#overview-scope-select');
    select.focus();
    if (document.activeElement !== select) throw new Error('Overview scope select did not receive focus');
    // 无 pointerup：旧的 1500ms 按压锁会挡住这次响应的提交。
    select.dispatchEvent(new PointerEvent('pointerdown', {bubbles:true}));
    select.value = '${id}';
    if (select.value !== '${id}') throw new Error('Missing target scope');
    select.dispatchEvent(new Event('change', {bubbles:true}));
  }`);
  const noToast = `q('#toast-bar').classList.contains('is-hidden')`;
  await startChange('A');
  assert(await evaluate(`(async () => {
    const end = performance.now()+600;
    while (performance.now()<end) {
      if (document.activeElement !== qa.focusedScope) return false;
      if (q('[data-slot="body"] [data-open-detail-run="A2"]:enabled')) {
        return qa.state().view === 'overview' && !q('[data-slot="body"] [data-scope-select]') &&
          !q('.overview-session-bar.is-switching, .overview-sync-pill') && ${noToast};
      }
      await new Promise(resolve=>setTimeout(resolve,16));
    }
    return false;
  })()`), 'Focused overview did not commit the new scope within 600ms');
  await evaluate(`qa.scopeRuns.B = [qa.runs.B]; qa.blockScope = 'B'; qa.release = null;`);
  await startChange('B');
  await until(`!!qa.release`);
  assert(await evaluate(`document.activeElement === qa.focusedScope && qa.state().switching &&
    q('[data-slot="scope"] .overview-session-bar.is-switching .overview-sync-pill') &&
    q('[data-slot="body"] [data-open-detail-run="B"]:disabled') &&
    q('[data-slot="body"] .overview-card-close[data-close-run="B2"]:disabled') && q('#btn-archive-all:disabled') &&
    q('#btn-archive-all').getAttribute('aria-disabled') === 'true' && !q('[data-open-detail-run="A2"]')`));
  await evaluate(`{qa.blockScope = null; qa.release();}`);
  await until(`qa.state().current === 'B' && !qa.state().switching && !qa.state().pending && !!q('#stop-run-btn')`);
  assert(await evaluate(`!q('#btn-archive-all').disabled && ${noToast}`));
  return { focusedOverview:true, cachedDisabled:true, autoEntered:'B' };
}

async function checkFollowupImageToggle() {
  await click('#steer-prompt');
  await cdp('Input.insertText',{text:'保留这段草稿'});
  await refresh({status:'done',can_resume_next_turn:true,health:'healthy'});
  assert(await evaluate(`document.activeElement === q('#followup-prompt') &&
    q('#followup-prompt').value === '保留这段草稿' && q('#followup-prompt').selectionStart === q('#followup-prompt').value.length`));
  await click('#followup-toggle-images');
  assert(await evaluate(`q('#followup-image-input') && document.activeElement === q('#followup-image-input')`));
  await cdp('Input.insertText',{text:'C:/fixtures/photo.png'});
  await click('#followup-add-image');
  assert(await evaluate(`q('.image-path-chips li').textContent.includes('photo.png') &&
    document.activeElement === q('#followup-image-input') && q('#followup-image-input').value === ''`));
  await click('[data-followup-del-image="0"]');
  assert(await evaluate(`!q('.image-path-chips li') && document.activeElement === q('#followup-image-input')`));
  await click('#followup-toggle-images');
  assert(await evaluate(`!q('#followup-image-input') && document.activeElement === q('#followup-toggle-images') &&
    q('#followup-prompt').value === '保留这段草稿'`));
  return { expanded:true, added:true, removed:true, draftPreserved:true };
}

async function checkTraceBadgesAndNonStickyAlerts() {
  await evaluate(`{
    qa.events.push(...[0,1].map((code,i)=>({seq:2+i,kind:'command',item_id:'result-'+code,
      command:'run '.repeat(180),display_command:'run '.repeat(180),status:'completed',exit_code:code,output:'synthetic'})));
    qa.events.push({seq:4,kind:'file_change',item_id:'file',status:'completed',
      changes:[{kind:'update',path:qa.runs.A.cwd+'/'+ 'long-directory/'.repeat(20)+'name.txt'}]});
  }`);
  await refresh({ control_seq:2, control_events:[
    {seq:1,kind:'steer',actor:'user',disposition:'accepted',prompt_preview:'一段很长的控制记录'.repeat(45)},
    {seq:2,kind:'steer',actor:'user',disposition:'accepted',prompt_preview:'第一行\\n第二行'},
  ] });
  const result = await evaluate(`(() => {
    const pass = q('[data-toggle-cmd$="result-0"]'), fail = q('[data-toggle-cmd$="result-1"]');
    const badge = fail?.querySelector('.exit-badge');
    const file = q('.file-link-name');
    const stop = q('#stop-run-btn');
    qa.toast('这是一条长提示'.repeat(100), '去历史对话', () => {});
    const buttonRect = stop.getBoundingClientRect(), toast = q('#toast-bar');
    const hit = document.elementFromPoint(buttonRect.x+buttonRect.width/2,buttonRect.y+buttonRect.height/2);
    return { passNoBadge:!!pass && !pass.querySelector('.exit-badge'),
      failText:badge?.textContent, badgeHeight:badge?.getBoundingClientRect().height, whiteSpace:getComputedStyle(badge).whiteSpace,
      alertPosition:getComputedStyle(q('.trace-alerts')).position,
      fileClipped: file.scrollWidth > file.clientWidth && getComputedStyle(file).textOverflow === 'ellipsis',
      aboveFooter:toast.getBoundingClientRect().bottom <= q('.trace-footer').getBoundingClientRect().top,
      hit:hit?.closest('button')?.id, actionPointer:getComputedStyle(q('#toast-action')).pointerEvents };
  })()`);
  assert(result.passNoBadge && result.badgeHeight > 0 && result.badgeHeight < 28);
  assert.match(result.failText,/实测退出码 1/);
  assert.equal(result.whiteSpace,'nowrap');
  assert.notEqual(result.alertPosition,'sticky');
  assert(result.fileClipped && result.aboveFooter);
  assert.equal(result.hit,'stop-run-btn');
  assert.equal(result.actionPointer,'auto');
  await click('[data-detail-tab="control"]');
  const toggles = await evaluate(`Array.from(document.querySelectorAll('[data-control-overflow-toggle]'), button => button.hidden)`);
  assert.deepEqual(toggles,[false,true]);
  await click('[data-control-overflow-toggle]:not([hidden])');
  assert(await evaluate(`q('[data-control-overflow-toggle][aria-expanded="true"]')?.checkVisibility()`));
  return result;
}

try {
  await cdp("Page.enable");
  await cdp("Runtime.enable");
  await cdp("Page.bringToFront");
  await cdp("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-motion", value: "reduce" }] });
  console.log((await cdp("Browser.getVersion")).product);
  await test("IME", checkIme, 420, nativeIme);
  await test("pointer", checkPointer);
  await test("info popover", () => checkPopover("info"));
  await test("more popover", () => checkPopover("more"));
  await test("rail refresh", checkRailUpdate);
  await test("latest_seq", checkSequence);
  await test("Tab", checkTab);
  await test("stop", checkStop);
  await test("light contrast", checkLight, 360);
  await test("badge", checkBadge, 360);
  await test("tick hit", checkTick, 360);
  await test("rail keyboard", checkRailKeyboard, 360);
  await test("narrow styling and prefix filter", checkNarrowStyles, 360);
  await test("cached scope switch", checkCachedSwitch);
  await test("focused scope switch", checkFocusedScopeSwitch);
  await test("followup image toggle", checkFollowupImageToggle);
  await test("trace badges, alerts and toast", checkTraceBadgesAndNonStickyAlerts, 360);
  await test("model limits edit, discard, lock and clear", checkModelLimits, 360);
  await test("model capacity followup and retry", checkModelCapacity);
} finally {
  await cdp("Browser.close");
  ws.close();
}
