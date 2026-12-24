"""Monitor scope, event cursors and out-of-order UI replies with the in-memory host."""

import subprocess
import unittest

from tests.test_ui_reconnect import HARNESS, NODE, UI


# 复用真实入口和虚拟时钟，只在内存中导出观察点与模拟用户操作。
SCOPE_HOST = HARNESS.replace("export { app,", """
    export { refreshMonitorRuns, loadHistory, loadHistoryRunDetail, fetchHistoryLiveMetrics,
      fetchIncrementalEvents, canPollHistoryRun, ensureTurnEventsLoaded, ensureGroupOlderTurnsLoaded,
      revealMonitorRunScope, flushDeferredAutoFollow, computeMonitorSnapshotSig, turnEventsCache,
      runsCacheByScope, diffPreviewByRunId, followupDrafts, composingInputs, renderBackground,
      refreshStats, changeStatsRange, showToast };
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
      historyLoadError, deferredRender, deferredAutoFollowSessionId, monitorSelectionPending, historyPayload,
      scopeSwitching, scopeLoadError, historyQuery, historyFilter, historyMissingRunId, historyFilterRelaxedNotice,
      historySelectedRunId, statsRange, statsPayload, statsLoadError, statsLoading, statsLoadingRange }; }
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

    def test_explicit_scope_switch_auto_enters_only_single_running_thread(self) -> None:
        self.run_js(r"""
for (const [value, runs, expected] of [
  ['B', [b, {...b, run_id:'b-prev', status:'done', turn_index:0}], 'b'],
  ['B', [b, {...b, run_id:'b-other', thread_group_id:'other'}], null],
  ['B', [{...b, status:'done'}], null],
  ['B', [], null],
  ['__all__', [a], null],
]) {
  const {ui,env,Element} = await boot(true,panelA);
  const controls = new Element(), select = new Element();
  select.value = value;
  controls.querySelectorAll = selector => selector === '[data-scope-select]' ? [select] : [];
  ui.bindInteractions(controls);
  const list = waitForReply();
  const selected = [];
  env.reply = (name,args) => {
    if (name === 'list_runs') {
      assert.equal(args.parent_session_id, value === '__all__' ? undefined : value);
      return list.promise;
    }
    selected.push(args.run_id);
    return ok(runs.find(run => run.run_id === args.run_id));
  };
  select.dispatchEvent(new Event('change'));
  await flush();
  assert.equal(ui.state().scopeSwitching,true);
  assert.equal(ui.state().activeRunId,null);
  assert.deepEqual(selected,[]);
  list.resolve(ok({...panelB, latest_session_id:'A', scope_session_id:value === '__all__' ? null : value, runs}));
  await flush();
  assert.equal(ui.state().scopeSwitching,false);
  assert.equal(ui.state().activeRunId,expected);
  assert.equal(ui.state().monitorView,expected ? 'detail' : 'overview');
  assert.deepEqual(selected,expected ? [expected,'b-prev'] : []);
  if (expected) {
    const back = new Element(), scope = new Element();
    scope.querySelectorAll = selector => selector === '[data-monitor-view=overview]' ? [back] : [];
    ui.bindInteractions(scope);
    back.click(); await ui.refreshMonitorRuns();
    assert.equal(ui.state().monitorView,'overview');
    assert.deepEqual(selected,[expected,'b-prev']);
  }
}
const {ui,env} = await boot(true,panelA);
env.reply = name => { assert.equal(name,'list_runs'); return ok(panelA); };
await ui.refreshMonitorRuns();
assert.equal(ui.state().monitorView,'overview');
assert.equal(ui.state().activeRunId,null);
""")

    def test_other_explicit_scope_controls_share_one_shot_auto_enter(self) -> None:
        self.run_js(r"""
for (const selector of ['[data-resume-auto-follow]', '[data-toggle-scope]']) {
  const {ui,env,Element} = await boot(true,{...panelA,latest_session_id:'B'});
  if (selector === '[data-toggle-scope]') ui.revealMonitorRunScope(b);
  const button = new Element(), controls = new Element();
  controls.querySelectorAll = query => query === selector ? [button] : [];
  ui.bindInteractions(controls);
  env.reply = (name,args) => {
    if (name === 'list_runs') {
      assert.equal(args.parent_session_id,'B');
      return ok(panelB);
    }
    assert.equal(args.run_id,'b'); return ok(b);
  };
  button.click(); await flush();
  assert.equal(ui.state().currentRun?.run_id,'b');
  assert.equal(ui.state().monitorView,'detail');
}
""")

    def test_scope_error_releases_window_and_retry_does_not_replay_auto_enter(self) -> None:
        self.run_js(r"""
const {ui,env,Element} = await boot(true,panelA);
const controls = new Element(), select = new Element(), retry = new Element();
controls.querySelectorAll = selector => selector === '[data-scope-select]' ? [select] :
  selector === '[data-retry-scope], #retry-scope-btn' ? [retry] : [];
ui.bindInteractions(controls);
select.value = 'B';
env.reply = () => ok(panelA);
select.dispatchEvent(new Event('change')); await flush();
assert.equal(ui.state().scopeSwitching,false);
assert.match(ui.state().scopeLoadError,/不匹配/);
const list = waitForReply();
env.reply = name => {assert.equal(name,'list_runs'); return list.promise;};
retry.click(); await flush();
assert.equal(ui.state().scopeSwitching,true);
assert.equal(ui.state().scopeLoadError,null);
list.resolve(ok(panelB)); await flush();
assert.equal(ui.state().scopeSwitching,false);
assert.equal(ui.state().scopeLoadError,null);
assert.equal(ui.state().monitorView,'overview');
assert.equal(ui.state().activeRunId,null);
""")

    def test_stats_discards_old_range_even_after_round_trip_and_keeps_matching_cache(self) -> None:
        self.run_js(r"""
const {ui,env} = await boot(true,panelA);
const stats = (range, marker) => ({range, marker});
env.reply = (name,args) => {assert.equal(name,'get_stats'); return ok(stats(args.range,'cached'));};
await ui.refreshStats();
const stale = waitForReply(), fresh = waitForReply();
const ranges = [];
env.reply = (name,args) => {
  assert.equal(name,'get_stats');
  ranges.push(args.range);
  return ranges.length === 1 ? stale.promise : fresh.promise;
};
const active = ui.refreshStats(); await flush();
ui.changeStatsRange('30d');
assert.equal(ui.state().statsLoadingRange,'30d');
ui.changeStatsRange('7d');
stale.resolve(ok(stats('7d','obsolete'))); await active; await flush();
assert.deepEqual(ranges,['7d','7d']);
assert.equal(ui.state().statsPayload.marker,'cached');
assert.equal(ui.state().statsLoadingRange,'7d');
fresh.resolve(ok(stats('7d','new'))); await flush();
assert.equal(ui.state().statsPayload.marker,'new');
assert.equal(ui.state().statsLoading,false);
assert.equal(ui.state().statsLoadingRange,null);
env.reply = () => {throw new Error('same-range failure');};
await ui.refreshStats();
assert.equal(ui.state().statsPayload.marker,'new');
assert.match(ui.state().statsLoadError,/same-range failure/);
const foreign = waitForReply();
env.reply = () => foreign.promise;
ui.changeStatsRange('30d'); await flush();
assert.equal(ui.state().statsLoadError,null);
foreign.resolve(ok(stats('7d','wrong response range'))); await flush();
assert.equal(ui.state().statsRange,'30d');
assert.equal(ui.state().statsPayload.marker,'new');
assert.match(ui.state().statsLoadError,/周期不匹配/);
""")

    def test_explicit_history_focus_relaxes_server_filter_and_never_opens_unrelated_run(self) -> None:
        self.run_js(r"""
for (const [filter,query,found] of [['pinned','',true],['all','old query',true],['pinned','old query',false],['all','',false]]) {
  const {ui,env} = await boot(true,panelA);
  ui.ctx.activeTab = 'history'; ui.ctx.historyFilter = filter; ui.setQuery(query);
  const requests = [], details = [];
  const history = runs => ({sessions:[{session_id:'A', title:'A', runs}]});
  env.reply = (name,args) => {
    if (name === 'get_history') {
      requests.push(args);
      return ok(history(found && args.filter === 'all' && !args.query ? [a,b] : [a]));
    }
    details.push(args.run_id);
    return ok({...b,events:[]});
  };
  await ui.loadHistory('b');
  const relaxed = filter !== 'all' || query !== '';
  assert.deepEqual(requests, [{query,filter,limit:80}, ...(relaxed ? [{query:'',filter:'all',limit:80}] : [])]);
  assert.equal(Boolean(ui.state().historyFilterRelaxedNotice),relaxed);
  assert.equal(ui.state().historySelectedRunId,found ? 'b' : null);
  assert.equal(ui.state().historyMissingRunId,found ? null : 'b');
  assert.deepEqual(details,found ? ['b'] : []);
  if (!found) {
    await ui.loadHistory();
    assert.equal(ui.state().historySelectedRunDetail,null);
    assert.equal(ui.state().historyTimeline.length,0);
    assert.deepEqual(details,[]);
  }
}
""")

    def test_history_relaxed_requery_discards_results_after_user_changes_filter(self) -> None:
        self.run_js(r"""
const {ui,env} = await boot(true,panelA);
ui.ctx.historyFilter = 'pinned';
const late = waitForReply();
let lists = 0;
env.reply = (name,args) => {
  assert.equal(name,'get_history');
  if (++lists === 1) return ok({sessions:[]});
  assert.equal(args.filter,'all');
  return late.promise;
};
const lookup = ui.loadHistory('b'); await flush();
assert.equal(lists,2);
ui.ctx.historyFilter = 'temporary';
ui.ctx.historyMutationSeq++;
late.resolve(ok({sessions:[{session_id:'B',runs:[b]}]})); await lookup;
assert.equal(ui.state().historyFilter,'temporary');
assert.equal(ui.state().historyPayload,null);
assert.equal(ui.state().historySelectedRunId,null);
assert.equal(ui.state().historyMissingRunId,null);
""")

    def test_detached_composer_does_not_block_render_or_auto_follow(self) -> None:
        self.run_js(r"""
const {ui,env} = await boot(true,panelA);
env.reply = () => ok(a); await ui.selectRun('a');
const input = {isConnected:true, matches:()=>true};
ui.composingInputs.add(input);
env.reply = name => name === 'list_runs' ? ok({...panelA,latest_session_id:'B'}) : ok(a);
ui.app.ontoolresult(ok({...panelB,selected_run_id:'b'})); await flush();
ui.renderBackground();
assert.equal(ui.state().deferredRender,true);
assert.equal(ui.state().deferredAutoFollowSessionId,'B');
input.isConnected = false;
ui.renderBackground();
assert.equal(ui.composingInputs.size,0);
assert.equal(ui.state().deferredRender,false);
ui.composingInputs.add(input);
env.reply = () => ok(panelB);
ui.flushDeferredAutoFollow(); await flush();
assert.equal(ui.state().scopeSessionId,'B');
assert.equal(ui.state().monitorView,'overview');
assert.equal(ui.composingInputs.size,0);
""")

    def test_action_toast_stays_visible_during_focus_or_hover(self) -> None:
        self.run_js(r"""
const {ui,document,clock,Element} = await boot(false);
const bar = new Element(), action = new Element(), msg = new Element();
const original = document.getElementById;
const nodes = new Map([['toast-bar',bar], ['toast-action',action], ['toast-msg',msg]]);
document.getElementById = id => nodes.get(id) ?? original(id);
const hidden = new Set(['is-hidden']);
bar.classList = {add:key=>hidden.add(key),remove:key=>hidden.delete(key),contains:key=>hidden.has(key)};
bar.style = {removeProperty(){}};
let hovered = false;
action.matches = selector => selector === ':hover' && hovered;
ui.showToast('持续显示','去历史对话',()=>{});
document.activeElement = action;
action.onfocus();
await clock.advance(5000);
assert.ok(!hidden.has('is-hidden'));
hovered = true;
document.activeElement = null;
action.onblur();
await clock.advance(5000);
assert.ok(!hidden.has('is-hidden'));
hovered = false;
action.onmouseleave();
await clock.advance(4199); assert.ok(!hidden.has('is-hidden'));
await clock.advance(1); assert.ok(hidden.has('is-hidden'));
""")
