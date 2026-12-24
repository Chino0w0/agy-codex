"""Monitor scope, event cursors and out-of-order UI replies with the in-memory host."""

import subprocess
import unittest

from tests.test_ui_reconnect import HARNESS, NODE, UI


# 复用真实入口和虚拟时钟，只在内存中导出观察点与模拟用户操作。
SCOPE_HOST = HARNESS.replace("export { app,", """
    export { refreshMonitorRuns, loadHistory, loadHistoryRunDetail, fetchHistoryLiveMetrics,
      fetchIncrementalEvents, canPollHistoryRun, ensureTurnEventsLoaded, ensureGroupOlderTurnsLoaded,
      revealMonitorRunScope, flushDeferredAutoFollow, computeMonitorSnapshotSig, turnEventsCache,
      runsCacheByScope, diffPreviewByRunId, followupDrafts, composingInputs };
    export function switchScope(sid) {
      scopeMode = 'session'; scopeSessionId = sid; manualScopeOverride = true;
      clearMonitorForScopeSwitch(); syncPollingTimers();
    }
    export function setQuery(query) { historyQuery = query; }
    export function observeRender() { pointerPressed = true; deferredRender = false; }
    export function markHistory() {
      historySavedScrollTop = 125; historyGroupOpenOverrides.set('grp',false); historyExpandedCmdIds.add('cmd');
    }
    export function state() { return { activeRunId, currentRun, monitorView, monitorTimeline, monitorGroupOpenOverrides,
      monitorExpandedCmdIds, latestSeq, panelRuns, scopeSessionId, manualScopeOverride, scopeMode, activeTab,
      historySelectedRunDetail, historyTimeline, historySavedScrollTop, historyGroupOpenOverrides, historyExpandedCmdIds,
      historyLoadError, deferredRender, deferredAutoFollowSessionId, monitorSelectionPending, historyPayload }; }
    export { app,""") + r"""
const a = {...run, run_id:'a', parent_session_id:'A', thread_group_id:'g'};
const b = {...run, run_id:'b', parent_session_id:'B', thread_group_id:'h'};
const panelA = {view:'panel', scope_session_id:'A', latest_session_id:'A', runs:[a]};
const panelB = {view:'panel', scope_session_id:'B', latest_session_id:'B', runs:[b]};
const waitForReply = () => {
  let resolve, reject;
  const promise = new Promise((yes,no) => {resolve=yes; reject=no;});
  return {promise,resolve,reject};
};
"""


@unittest.skipUnless(NODE and (UI / "node_modules" / "esbuild").exists(), "node/esbuild unavailable")
class TestUiScope(unittest.TestCase):
    def run_js(self, script: str) -> None:
        result = subprocess.run(
            [NODE, "--input-type=module"], input=SCOPE_HOST + script, cwd=UI,
            encoding="utf-8", errors="replace", capture_output=True, timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_scope_switch_invalidates_selection_and_rejects_foreign_panel(self) -> None:
        self.run_js(r"""
const {ui, env, calls} = await boot(true, panelA);
const pending = waitForReply();
env.reply = () => pending.promise;
const stale = ui.selectRun('a');
assert.equal(ui.state().monitorSelectionPending,true);
ui.runsCacheByScope.set('B',{runs:[b]});
ui.switchScope('B');
assert.equal(ui.state().panelRuns[0].run_id,'b');
assert.equal(ui.state().activeRunId,null);
assert.equal(ui.state().currentRun,null);
assert.equal(ui.state().monitorSelectionPending,false);
assert.equal(ui.state().monitorView,'overview');
pending.resolve(ok(a)); await stale;
await ui.selectRun('a');
assert.equal(ui.state().currentRun,null);
assert.equal(calls.length,1);
env.reply = () => ok(b); await ui.selectRun('b');
ui.ctx.activeTab = 'history';
const list = waitForReply();
let sid;
env.reply = (name,args) => {sid=args.parent_session_id;return list.promise;};
ui.app.ontoolresult(ok({...panelA, selected_run_id:'a', tab:'models'}));
await flush();
assert.equal(sid,'B');
assert.equal(ui.state().activeTab,'history');
assert.equal(ui.state().activeRunId,'b');
assert.equal(ui.state().currentRun.run_id,'b');
assert.equal(ui.state().monitorView,'detail');
assert.equal(ui.state().panelRuns[0].run_id,'b');
ui.switchScope('C'); list.resolve(ok(panelB)); await flush();
assert.equal(ui.state().panelRuns.length,0);
assert.equal(ui.state().currentRun,null);
ui.revealMonitorRunScope(a);
assert.equal(ui.state().scopeMode,'all');
assert.equal(ui.state().manualScopeOverride,true);
assert.equal(ui.state().deferredAutoFollowSessionId,null);
""")

    def test_composing_and_image_drafts_hold_auto_follow(self) -> None:
        self.run_js(r"""
const {ui,env} = await boot(true,panelA);
env.reply = () => ok(a); await ui.selectRun('a');
ui.followupDrafts.set('g',{prompt:'',images:[],imageInput:'C:/photo.png'});
env.reply = name => name === 'list_runs' ? ok({...panelA, latest_session_id:'B'}) : ok(a);
ui.app.ontoolresult(ok({...panelB, selected_run_id:'b'})); await flush();
assert.equal(ui.state().deferredAutoFollowSessionId,'B');
ui.flushDeferredAutoFollow();
assert.equal(ui.state().activeRunId,'a');
ui.followupDrafts.clear(); ui.composingInputs.add({matches:()=>true});
ui.flushDeferredAutoFollow();
assert.equal(ui.state().scopeSessionId,'A');
ui.composingInputs.clear(); env.reply = () => ok(panelB);
ui.flushDeferredAutoFollow(); await flush();
assert.equal(ui.state().scopeSessionId,'B');
assert.equal(ui.state().currentRun,null);
assert.equal(ui.state().panelRuns[0].run_id,'b');
""")

    def test_delayed_running_list_cannot_undo_terminal_event_and_refresh_is_queued(self) -> None:
        self.run_js(r"""
const {ui,env} = await boot(true,panelA);
const active = {...a, latest_seq:9, control_seq:5, health:'stalled', health_reason:'idle 2s'};
env.reply = () => ok(active); await ui.selectRun('a');
const {latest_seq,events,...summary} = active;
const old = ui.computeMonitorSnapshotSig();
env.reply = () => ok({...panelA,runs:[{...summary,health_reason:'idle 3s'}]});
await ui.refreshMonitorRuns();
assert.equal(ui.state().panelRuns[0].latest_seq,9);
assert.equal(ui.computeMonitorSnapshotSig(),old);
const delayed = waitForReply(), queued = waitForReply();
let lists = 0;
const done = {...active,status:'done',control_seq:3,latest_seq:10,events:[{seq:10,kind:'log',message:'end'}]};
env.reply = name => name === 'list_runs' ? (++lists === 1 ? delayed.promise : queued.promise) : ok(done);
const request = ui.refreshMonitorRuns(); await flush();
await ui.fetchIncrementalEvents();
assert.equal(ui.state().currentRun.status,'done');
assert.equal(ui.state().currentRun.control_seq,5);
delayed.resolve(ok({...panelA,runs:[summary]})); await request; await flush();
assert.equal(lists,2);
assert.equal(ui.state().currentRun.status,'done');
assert.equal(ui.state().panelRuns[0].status,'done');
assert.equal(ui.state().panelRuns[0].latest_seq,10);
assert.ok(!('events' in ui.state().panelRuns[0]));
queued.resolve(ok({...panelA,runs:[done]})); await flush();
assert.equal(ui.state().monitorTimeline.length,1);
""")

    def test_mcp_start_capacity_rejection_replaces_pending_without_polling(self) -> None:
        self.run_js(r"""
const {ui,root,clock,calls} = await boot(false);
const start = () => ui.app.ontoolinput({arguments:{prompt:'启动测试',model:'a/x'}});
start(); assert.equal(ui.state().currentRun.run_id,'pending');
ui.app.ontoolresult(ok({ok:false,reason_code:'model_capacity_exhausted',model:'a/<unsafe>',
  active_for_model:1,model_limit:1,active_run_ids:['holder-1'],error:'rejected'}));
assert.equal(ui.state().currentRun,null); assert.equal(ui.state().activeRunId,null);
assert.match(root.innerHTML,/role="alert".*a\/&lt;unsafe&gt;.*已达并发上限.*1\/1.*holder-1/);
assert.doesNotMatch(root.innerHTML,/<unsafe>|等待 Codex Worker 启动|stop-run-btn/);
await clock.advance(15000); assert.deepEqual(calls,[]);
start(); assert.doesNotMatch(root.innerHTML,/已达并发上限/);
ui.app.ontoolresult(ok(a)); assert.equal(ui.state().activeRunId,'a');
ui.app.ontoolresult(ok({ok:false,reason_code:'model_capacity_exhausted',run_id:'stale',model:'a/x',active_for_model:1,model_limit:1}));
assert.equal(ui.state().activeRunId,'a');
""")

    def test_mcp_replay_preserves_cursors_and_expansion(self) -> None:
        self.run_js(r"""
const {ui,env} = await boot(false);
const log = {seq:3,kind:'log',message:'hello'};
const command = {seq:4,kind:'command',item_id:'x',command:'cmd',status:'in_progress',output:'',exit_code:null};
const initial = {...run,latest_seq:undefined,control_seq:7,control_events:[{seq:7}],events:[log,command]};
ui.app.ontoolresult(ok(initial));
const first = ui.state();
assert.equal(first.latestSeq,4);
first.monitorGroupOpenOverrides.set('grp',false); first.monitorExpandedCmdIds.add('x');
ui.observeRender(); ui.app.ontoolresult(ok(initial));
assert.equal(ui.state().deferredRender,false);
const completed = {...command,seq:6,status:'completed',exit_code:0,output:'ok'};
ui.app.ontoolresult(ok({...initial,control_seq:1,control_events:[],events:[log,completed]}));
ui.app.ontoolresult(ok(initial));
const next = ui.state();
assert.equal(next.latestSeq,6);
assert.equal(next.currentRun.control_seq,7);
assert.equal(next.currentRun.control_events[0].seq,7);
assert.equal(next.monitorTimeline,first.monitorTimeline);
assert.equal(next.monitorTimeline.length,2);
assert.equal(next.monitorTimeline[1].output,'ok');
assert.equal(next.monitorGroupOpenOverrides.get('grp'),false);
assert.ok(next.monitorExpandedCmdIds.has('x'));
ui.app.ontoolresult(ok({...run,run_id:'other',latest_seq:undefined,events:[{kind:'log',text:'x'}]}));
assert.equal(ui.state().monitorTimeline.length,0);
let since;
env.reply = (name,args) => {since=args.since_seq; return ok({...run,run_id:'other',events:[log]});};
await ui.fetchIncrementalEvents();
assert.equal(since,0);
assert.equal(ui.state().monitorTimeline.length,1);
""")

    def test_older_turn_concurrency_retries_and_bounded_caches(self) -> None:
        self.run_js(r"""
const turns = Array.from({length:6},(_,i)=>({...a,status:'done',turn_index:i+1,run_id:'old'+i}));
const {ui,env} = await boot(true,{...panelA,runs:turns});
const pending = [];
let count = 0, peak = 0;
env.reply = (name,args) => {
  peak = Math.max(peak,++count);
  return new Promise(resolve => pending.push(() => {
    count--;resolve(ok({...a,run_id:args.run_id,status:'done',events:[{kind:'log',seq:1}]}));
  }));
};
ui.ensureGroupOlderTurnsLoaded({runs:turns},null);
assert.equal(pending.length,2);
while (pending.length) {pending.shift()();await flush();}
assert.equal(peak,2);
assert.equal(ui.turnEventsCache.size,turns.length);
assert.ok(ui.state().panelRuns.every(r=>!('events' in r)));
for (const reply of [{isError:true},ok(b)]) {
  env.reply = () => reply; await ui.ensureTurnEventsLoaded('a');
  assert.equal(ui.turnEventsCache.has('a'),false);
}
const late = waitForReply(); env.reply = () => late.promise;
const request = ui.ensureTurnEventsLoaded('a'); ui.switchScope('B'); late.resolve(ok({...a,status:'done'})); await request;
assert.equal(ui.turnEventsCache.has('a'),false);
env.reply = () => ok({...a,status:'done'}); await ui.ensureTurnEventsLoaded('a');
assert.equal(ui.turnEventsCache.has('a'),true);
for(const map of [ui.diffPreviewByRunId,ui.runsCacheByScope]) {
  for(let i=0;i<100;i++) map.set('key'+i,{});
  assert.ok(map.size<100 && map.has('key99') && !map.has('key0'));
}
""")

    def test_history_refresh_preserves_view_and_live_metrics_are_monotonic(self) -> None:
        self.run_js(r"""
const {ui,env,document} = await boot();
ui.ctx.activeTab = 'history';
const payload = {sessions:[{session_id:'A',title:'A',runs:[a]}]};
const cmd = {kind:'command',seq:3,item_id:'x',command:'pwd',display_command:'pwd',status:'in_progress',exit_code:null};
const detail = {...a, latest_seq:5, events:[cmd], control_seq:4, control_events:[{seq:4,actor:'user',kind:'steer'}]};
env.reply = name => name === 'get_history' ? ok(payload) : ok(detail);
await ui.loadHistory('a');
ui.markHistory(); await ui.loadHistory();
const state = ui.state();
assert.equal(state.historySavedScrollTop,125);
assert.equal(state.historyGroupOpenOverrides.get('grp'),false);
assert.ok(state.historyExpandedCmdIds.has('cmd'));
assert.equal(state.historyTimeline.length,1);
for(const reply of [{isError:true},ok(b),new Error('temporary')]) {
  env.reply = () => {if(reply instanceof Error) throw reply; return reply;};
  await ui.loadHistoryRunDetail('a');
  assert.equal(ui.state().historyTimeline.length,1);
  assert.equal(ui.state().historySavedScrollTop,125);
}
ui.ctx.historyInspecting = false;
assert.equal(ui.canPollHistoryRun(),false);
document.querySelector = selector => selector === '.history-detail-col' ? {getClientRects:()=>[{}]} : null;
assert.equal(ui.canPollHistoryRun(),true);
ui.observeRender();
let since;
env.reply = (name,args) => {since=args.since_seq;return ok({...a,latest_seq:3,control_seq:2,events:[]});};
await ui.fetchHistoryLiveMetrics();
assert.equal(since,5);
assert.equal(ui.state().historySelectedRunDetail.latest_seq,5);
assert.equal(ui.state().historySelectedRunDetail.control_seq,4);
assert.equal(ui.state().historySelectedRunDetail.control_events[0].seq,4);
assert.equal(ui.state().deferredRender,false);
env.reply = () => ok({...a,latest_seq:6,events:[{...cmd,seq:6,exit_code:0,status:'completed'}]});
await ui.fetchHistoryLiveMetrics();
assert.equal(ui.state().historyTimeline.length,1);
assert.equal(ui.state().historyTimeline[0].status,'completed');
assert.equal(ui.state().historySelectedRunDetail.latest_seq,6);
assert.equal(ui.state().deferredRender,true);
""")

    def test_history_discards_stale_search_success_and_errors(self) -> None:
        self.run_js(r"""
const {ui,env} = await boot();
ui.ctx.activeTab = 'history';
for (const change of [() => ui.setQuery('new'), () => {ui.ctx.historyFilter = 'pinned';},
                       () => {ui.ctx.historyMutationSeq++;}, () => ui.cleanupUiResources()]) {
  const request = waitForReply();
  env.reply = () => request.promise;
  const work = ui.loadHistory();
  change();
  if (ui.ctx.historyFilter === 'all') request.resolve(ok({sessions:[]}));
  else request.reject(new Error('outdated'));
  await work;
  assert.equal(ui.state().historyLoadError,null);
  assert.equal(ui.state().historyPayload,null);
}
""")

    def test_new_head_waits_for_composer(self) -> None:
        self.run_js(r"""
for (const fromPanel of [true,false]) {
const {ui,env} = await boot(true,panelA);
env.reply = () => ok(a); await ui.selectRun('a');
const next = {...a,run_id:'new',turn_index:2};
const done = {...a,status:'done',turn_index:1};
ui.composingInputs.add({matches:()=>true});
env.reply = (name,args) => name === 'list_runs' ? ok({...panelA,runs:[next,done]}) : ok(args.run_id === 'new' ? next : done);
if (fromPanel) {
  ui.app.ontoolresult(ok({...panelA,runs:[next,done],selected_run_id:'new'})); await flush();
} else await ui.refreshMonitorRuns();
assert.equal(ui.state().activeRunId,'a');
ui.composingInputs.clear(); ui.flushDeferredAutoFollow(); await flush();
assert.equal(ui.state().activeRunId,'new');
assert.equal(ui.state().currentRun.run_id,'new');
}
""")

    def test_all_sessions_rejects_conflicting_detail_owner(self) -> None:
        self.run_js(r"""
const {ui,env} = await boot(true,{runs:[a,b]});
env.reply = () => ok(a); await ui.selectRun('a');
for (const conflicting of [{thread_group_id:'h'}, {parent_session_id:'B'}]) {
  env.reply = () => ok({...a,...conflicting,latest_seq:10,events:[{seq:10,kind:'log',message:'wrong'}]});
  await ui.fetchIncrementalEvents();
  await ui.selectRun('a');
  assert.equal(ui.state().currentRun.parent_session_id,'A');
  assert.equal(ui.state().currentRun.thread_group_id,'g');
  assert.equal(ui.state().monitorTimeline.length,0);
}
""")
