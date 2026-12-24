"""Exercise the UI bundle in memory with a deterministic clock and a local fake host."""

from pathlib import Path
import shutil
import subprocess
import unittest


UI = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "ui-src"
NODE = shutil.which("node")
HARNESS = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import {build} from 'esbuild';

// 只在内存中的入口导出观察点，不替换被测控制器、计时逻辑或网络传输。
const built = await build({
  stdin: {contents: readFileSync('main.ts', 'utf8') + `
    export { app, controllerContext as ctx, reloadSidecar, readHostStatus, checkVersionMismatch,
      pollCliInstall, refreshUpdateStatus, scheduleCliInstallPolling, scheduleUpdatePolling,
      selectRun, syncPollingTimers, cleanupUiResources, callTool, renderTraceSlots,
      getMonitorTraceViewState, bindInteractions, UI_VERSION };
    export function timers() { return [pollTimer, tickTimer, panelRefreshTimer, updatePollTimer, cliInstallPollTimer]; }
    export function overview() { monitorView = 'overview'; syncPollingTimers(); }
  `, resolveDir: process.cwd(), loader:'ts'},
  bundle: true, write: false, format: 'iife', globalName:'UI',
  plugins: [{name:'host', setup(builder) {
    builder.onResolve({filter:/^@modelcontextprotocol\/ext-apps$/}, () => ({path:'app',namespace:'fake'}));
    builder.onLoad({filter:/.*/, namespace:'fake'}, () => ({contents:`
      export function applyDocumentTheme() {}
      export function applyHostStyleVariables() {}
      export class App {
        connect() { globalThis.connections++; }
        getHostContext() {}
        getHostCapabilities() {}
        setupSizeChangedNotifications() { return () => {}; }
        callServerTool(request) { return globalThis.host(request.name, request.arguments); }
      }
    `}));
  }}],
});
const flush = () => new Promise(resolve => setImmediate(resolve));
const run = {run_id:'r', status:'running', latest_seq:1, events:[], mode:'read-only', cwd:'.', prompt:'inspect'};
const ok = data => ({structuredContent:data});
async function boot(sidecar = true, initial = {}) {
  const nodes = new Map(), timers = new Map(), calls = [];
  let now = 1800000000000, serial = 0;
  class Element extends EventTarget {
    dataset = {}; classList = {add(){}, remove(){}, toggle(){}, contains(){return false;}};
    html = ''; children = new Map();
    get innerHTML() {return this.html;}
    set innerHTML(value) {this.html = value; this.children.clear();}
    setAttribute() {}
    closest() { return null; }
    querySelectorAll() { return []; }
    querySelector(selector) {
      if (!selector.startsWith('#') || !this.innerHTML.includes(`id="${selector.slice(1)}"`)) return null;
      if (!this.children.has(selector)) this.children.set(selector, new Element());
      return this.children.get(selector);
    }
    prepend(node) { nodes.set(node.id, node); }
    remove() { nodes.delete(this.id); }
    click() { this.dispatchEvent(new Event('click')); }
  }
  const root = new Element(), banner = new Element();
  nodes.set('root', root); nodes.set('version-mismatch-banner', banner);
  const document = Object.assign(new EventTarget(), {
    documentElement:new Element(), hidden:false, activeElement:null,
    getElementById: id => nodes.get(id) ?? null, querySelectorAll: () => [], createElement: () => new Element(),
    querySelector: selector => sidecar && selector.startsWith('meta[') ? {getAttribute: () => 'sidecar'} : null,
  });
  const later = (fn,ms,repeat=false) => {
    timers.set(++serial, {fn, at:now+ms, repeat:repeat?ms:0}); return serial;
  };
  const clock = {
    now: () => now, delay: id => timers.get(id)?.at - now,
    async advance(ms) {
      const end = now + ms;
      await flush();
      for (;;) {
        const next = [...timers.entries()].filter(([,t]) => t.at <= end).sort((a,b) => a[1].at-b[1].at)[0];
        if (!next) break;
        const [id,timer] = next;
        now = timer.at;
        if (timer.repeat) timer.at += timer.repeat; else timers.delete(id);
        timer.fn(); await flush();
      }
      now = end;
    },
  };
  const panel = {view:'panel', tab:'subagents', runs:[], ...initial};
  const env = {
    reply: name => name === 'open_codex_panel' || name === 'list_runs' ? ok(panel)
      : name === 'get_update_status' ? ok({status:'idle'}) : name === 'get_run_events' ? ok(run) : {},
    health: () => ({status:200, ok:true}), reloads:0,
  };
  const host = async (name, args) => { calls.push(name); return env.reply(name, args); };
  const window = Object.assign(new EventTarget(), {
    document, Element, HTMLElement:Element, HTMLInputElement:Element, Event, AbortController,
    CSS:{supports: () => false, escape:v => v}, console, navigator:{onLine:true}, connections:0,
    location:{hash:'',reload(){env.reloads++;}}, sessionStorage:{getItem:()=>null,removeItem(){}},
    Date:class extends Date { static now(){return now;} },
    requestAnimationFrame:fn => later(fn,16), cancelAnimationFrame:id => timers.delete(id),
    setTimeout:later, clearTimeout:id => timers.delete(id),
    setInterval:(fn,ms) => later(fn,ms,true), clearInterval:id => timers.delete(id),
    host, fetch:async (url, options) => {
      if (url === '/healthz') { calls.push(url); return env.health(options.signal); }
      assert.equal(url, '/api/tool');
      const request = JSON.parse(options.body);
      const data = await host(request.name, request.arguments);
      const status = data.http ?? 200;
      return {status, ok:status === 200, json:async () => data};
    },
  });
  window.window = window;
  vm.runInNewContext(built.outputFiles[0].text, window);
  await flush();
  const ui = window.UI;
  if (sidecar) assert.equal(ui.ctx.resourcesActive,true,root.innerHTML);
  calls.length = 0;
  return {ui, env, root, calls, banner, clock, document, window, Element,
          notice:() => nodes.get('connection-banner'), fire:name => window.dispatchEvent(new Event(name))};
}
"""


@unittest.skipUnless(NODE and (UI / "node_modules" / "esbuild").exists(), "node/esbuild unavailable")
class TestUiReconnect(unittest.TestCase):
    def run_js(self, script: str) -> None:
        result = subprocess.run(
            [NODE, "--input-type=module"], input=HARNESS + script, cwd=UI,
            encoding="utf-8", errors="replace", capture_output=True, timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_list_backoff_manual_retry_and_wakeup(self) -> None:
        self.run_js(r"""
const {ui,env,clock,calls,fire,notice,document} = await boot();
assert.equal(clock.delay(ui.timers()[2]),12000);
env.reply = () => ({http:503});
await clock.advance(12000);
assert.equal(notice(), undefined);
for (const delay of [2000,4000,8000,15000,30000,30000]) {
  assert.equal(clock.delay(ui.timers()[2]),delay);
  fire('focus'); await flush();
  assert.equal(clock.delay(ui.timers()[2]),delay);
  await clock.advance(delay);
  assert.match(notice().innerHTML,/与工作台失联.*立即重试/);
}
assert.equal(calls.length,7);
env.reply = () => ok({runs:[run],active_runs:1});
notice().querySelector('#retry-poll-btn').click(); await flush();
assert.equal(notice(),undefined);
assert.equal(clock.delay(ui.timers()[2]),4500);
await clock.advance(4500);
assert.equal(calls.length,9);
assert.ok(calls.every(name => name === 'list_runs'));
fire('focus'); fire('online'); fire('focus'); await flush();
assert.equal(calls.length,10);
document.hidden = true; document.dispatchEvent(new Event('visibilitychange'));
assert.ok(ui.timers().every(t => t == null));
document.hidden = false; document.dispatchEvent(new Event('visibilitychange'));
assert.equal(clock.delay(ui.timers()[2]),4500);
""")

    def test_event_poll_is_independent_and_offline_stops_all_channels(self) -> None:
        self.run_js(r"""
const {ui,clock,calls,env,notice,fire} = await boot(true,{runs:[run],active_runs:1});
await ui.selectRun('r');
assert.equal(clock.delay(ui.timers()[0]),1750);
calls.length = 0;
env.reply = name => name === 'list_runs' ? ok({runs:[run], active_runs:1}) : {isError:true};
await clock.advance(4500);
assert.deepEqual(calls,['get_run_events','get_run_events','list_runs']);
assert.match(notice().innerHTML,/第 2 次/);
assert.equal(clock.delay(ui.timers()[0]),3250);
env.reply = () => ok(run);
notice().querySelector('#retry-poll-btn').click(); await flush();
assert.equal(notice(),undefined);
assert.equal(clock.delay(ui.timers()[0]),1750);
ui.overview();
assert.equal(ui.timers()[0],null);
assert.equal(ui.timers()[2] !== null,true);
await ui.selectRun('r');
ui.ctx.updateStatus = {status:'installing'}; ui.scheduleUpdatePolling();
assert.ok(ui.timers().slice(0,4).every(t => t !== null));
ui.ctx.activeTab = 'models'; ui.ctx.cliInstall = {status:'running'}; ui.scheduleCliInstallPolling();
assert.equal(clock.delay(ui.timers()[4]),1100);
fire('offline');
assert.match(notice().innerHTML,/网络已离线/);
assert.ok(ui.timers().every(t => t === null));
ui.scheduleUpdatePolling(); ui.syncPollingTimers(); ui.scheduleCliInstallPolling();
calls.length = 0; fire('focus'); await clock.advance(35000);
assert.deepEqual(calls,[]);
ui.ctx.activeTab = 'subagents';
env.reply = name => name === 'list_runs' ? ok({runs:[run],active_runs:1}) : ok(run);
fire('online'); await flush();
assert.equal(notice(),undefined);
assert.deepEqual(calls.sort(),['get_run_events','list_runs']);
assert.equal(clock.delay(ui.timers()[0]),1750);
assert.equal(clock.delay(ui.timers()[2]),4500);
assert.equal(clock.delay(ui.timers()[3]),1500);
""")

    def test_reload_auth_deadline_and_late_response(self) -> None:
        self.run_js(r"""
const {ui,env,clock,calls,root,banner} = await boot();
const identity = ok({status:'idle',instance_id:'before'});
env.reply = name => name === 'get_update_status' ? identity : {isError:true};
await ui.reloadSidecar();
assert.match(banner.innerHTML,/未接受重启请求/);
assert.deepEqual(calls,['get_update_status','restart_sidecar']);
env.reply = name => name === 'get_update_status' ? identity : ok({ok:true,restarting:true});
let timedOut = false;
env.health = signal => new Promise((_,reject) => {
  signal.addEventListener('abort',() => {timedOut = true;reject(new Error());});
});
const pending = ui.reloadSidecar();
await clock.advance(3199); assert.equal(timedOut,false);
await clock.advance(1); assert.equal(timedOut,true);
env.health = () => ({ok:false,status:401});
await clock.advance(350); await pending;
assert.equal(ui.ctx.resourcesActive,false);
assert.match(root.innerHTML,/认证已失效/);
await clock.advance(20000);
assert.equal(calls.filter(n => n === '/healthz').length,2);
assert.equal(env.reloads,0);
assert.ok(ui.timers().every(t => t == null));
const other = await boot();
other.env.reply = env.reply;
let resolve;
other.env.health = () => new Promise(r => {resolve=r;});
const attempt = other.ui.reloadSidecar();
await other.clock.advance(1200);
other.ui.cleanupUiResources();
resolve({status:200,ok:true}); await attempt;
assert.equal(other.env.reloads,0);
""")

    def test_reload_requires_new_instance_and_keeps_retry(self) -> None:
        self.run_js(r"""
const {ui,env,clock,calls,banner} = await boot();
ui.checkVersionMismatch({server_version:'old',disk_version:ui.UI_VERSION});
let identity = {instance_id:'old',status:'idle'};
env.reply = name => name === 'get_update_status' ? ok(identity) : ok({ok:true,restarting:true});
const first = ui.reloadSidecar();
await clock.advance(10000); await first;
assert.equal(env.reloads,0); // 旧进程一直返回 200，不能被当作新实例。
assert.ok(banner.querySelector('#reload-sidecar-btn'));
const retry = ui.reloadSidecar();
await clock.advance(1200);
assert.equal(env.reloads,0);
identity = {status:'idle'};
await clock.advance(350); assert.equal(env.reloads,0);
identity = {status:'idle',instance_id:'new',server_version:'old',disk_version:ui.UI_VERSION};
await clock.advance(350); assert.equal(env.reloads,0);
identity.server_version = ui.UI_VERSION;
await clock.advance(350); await retry;
assert.equal(env.reloads,1);
assert.equal(calls.filter(n => n === 'restart_sidecar').length,2);
""")

    def test_host_status_whitelist_expiry_and_safe_output(self) -> None:
        self.run_js(r"""
const {ui,clock,banner} = await boot();
const sample = {server_name:'agy-codex_codex', checked_at:clock.now()/1000,ready:false,
                status:'MCP_SERVER_STATUS_DISABLED_BY_ADMIN', error:'private-marker'};
const show = status => ui.checkVersionMismatch({server_version:ui.UI_VERSION,host_mcp_status:status});
for (const patch of [{server_name:'wrong'}, {checked_at:sample.checked_at-31}, {checked_at:sample.checked_at+10},
                    {checked_at:'0'}, {checked_at:NaN}, {status:null},{ready:null},{status:'MCP_SERVER_STATUS_RUNNING'},
                    {status:'MCP_SERVER_STATUS_ERROR\nprivate-marker'},{status:'MCP_SERVER_STATUS_UNKNOWN'}]) {
  show({...sample,...patch}); assert.equal(banner.hidden,true,JSON.stringify(patch));
}
assert.deepEqual(Object.keys(ui.readHostStatus(sample)).sort(),['checked_at','ready','server_name','status']);
show(null);
for (const code of ['DISABLED_BY_ADMIN','DISABLED','ERROR','FAILED','BLOCKED','DISCONNECTED','NOT_REGISTERED']) {
  const status = `MCP_SERVER_STATUS_${code}`;
  show({...sample,checked_at:sample.checked_at-29,status});
  const expected = code === 'DISABLED_BY_ADMIN'
    ? `agy-codex MCP 未成功拉起或当前已被禁用（${status}），自动派发暂不可用。若未主动禁用该 MCP，请重启 Antigravity 重新加载；当前仍可在工作台查看历史与直连对话。`
    : `agy-codex MCP 当前未连接（${status}），自动派发暂不可用；请刷新 MCP 或重启 Antigravity，当前仍可在工作台查看历史与直连对话。`;
  assert.equal(banner.hidden,false);
  assert.equal(banner.innerHTML,`<span class="version-mismatch-copy">${expected}</span>`);
  assert.doesNotMatch(banner.innerHTML,/private-marker/);
}
await clock.advance(1001);
assert.equal(banner.hidden,true);
""")

    def test_install_retry_limit_and_update_backoff(self) -> None:
        self.run_js(r"""
const {ui,env,clock,calls,notice} = await boot();
ui.ctx.activeTab = 'models'; ui.syncPollingTimers();
ui.ctx.cliInstall = {status:'running'};
env.reply = () => ({http:503});
await ui.pollCliInstall();
for (const ms of [2000,4000,8000,15000,30000]) {
  assert.equal(clock.delay(ui.timers()[4]),ms);
  await clock.advance(ms);
}
assert.equal(calls.length,6);
assert.equal(ui.timers()[4],null);
env.reply = () => ({http:400});
await ui.pollCliInstall();
assert.equal(ui.timers()[4],null);
ui.ctx.updateStatus = {status:'installing'};
env.reply = () => { throw new Error('network'); };
await assert.rejects(ui.refreshUpdateStatus());
for (const ms of [2000,4000,8000,15000,30000,30000]) {
  assert.equal(clock.delay(ui.timers()[3]),ms);
  await clock.advance(ms);
}
env.reply = () => ok({status:'installing'});
notice().querySelector('#retry-poll-btn').click(); await flush();
assert.equal(clock.delay(ui.timers()[3]),1500);
assert.equal(notice(),undefined);
""")

    def test_cancelled_iframe_reconnects_without_replaying_original_input(self) -> None:
        self.run_js(r"""
const {ui,root,window,calls,clock,fire} = await boot(false);
ui.app.ontoolresult(ok(run));
ui.app.ontoolcancelled();
assert.match(root.innerHTML,/重新连接/);
assert.equal(ui.ctx.resourcesActive,false);
await clock.advance(5000); assert.equal(calls.length,0);
fire('offline'); fire('online');
root.querySelector('#reconnect-app-btn').click(); await flush();
assert.equal(ui.ctx.resourcesActive,true);
assert.deepEqual(calls,['get_run_events']);
assert.equal(window.connections,1);
assert.equal(clock.delay(ui.timers()[0]),1750);
ui.app.ontoolcancelled();
root.querySelector('#reconnect-app-btn').click();
ui.app.onteardown(); await flush();
assert.equal(ui.ctx.resourcesActive,false);
assert.ok(ui.timers().every(t => t == null));
""")

    def test_broker_offline_cta_only_focuses_the_saved_thread(self) -> None:
        self.run_js(r"""
const {ui,Element,document,calls} = await boot();
const lost = {...run,status:'error',reason_code:'broker_offline',can_resume_next_turn:true,session_id:'saved'};
const footer = patch => ui.renderTraceSlots({...lost,...patch},ui.getMonitorTraceViewState(),{compact:true}).footer;
assert.match(footer({}),/不会自动续跑.*继续上次对话/);
for (const change of [{status:'running'}, {reason_code:'cancelled'}, {session_id:null}, {can_resume_next_turn:false}, {closed:true}]) {
  assert.doesNotMatch(footer(change),/继续上次对话/);
}
const scope = new Element(), cta = new Element();
cta.dataset.resumeConversation = 'r';
scope.querySelectorAll = sel => sel === '[data-resume-conversation]' ? [cta] : [];
let focused = 0;
const input = {dataset:{followupInput:'other'},focus(){focused++;}};
document.querySelector = sel => sel === '#followup-prompt' ? input : null;
ui.bindInteractions(scope);
cta.click(); assert.equal(focused,0);
input.dataset.followupInput = 'r'; cta.click(); assert.equal(focused,1);
assert.equal(calls.length,0);
""")

    def test_long_write_timeouts_are_not_replayed(self) -> None:
        self.run_js(r"""
const {ui,window,calls} = await boot();
const timers = [], later = window.setTimeout;
window.setTimeout = (fn, ms) => {timers.push(ms); return later(fn,ms);};
for (const name of ['steer_run','cancel_run','send_followup','retry_run','list_runs']) await ui.callTool(name,{});
assert.deepEqual(timers,[120000,120000,120000,120000,20000]);
assert.equal(calls.length,5);
""")
