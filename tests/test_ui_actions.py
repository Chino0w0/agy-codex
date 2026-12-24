"""Run the real action controller against in-memory host, input and timer fakes."""

from pathlib import Path
import shutil
import subprocess
import unittest


UI = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "ui-src"
NODE = shutil.which("node")
HARNESS = r"""
import assert from 'node:assert/strict';
import { build } from 'esbuild';

// 仅打包真实控制器和分组逻辑。所有 RPC 都由内存替身响应，不连接任何服务。
const bundle = await build({
  stdin: { contents: `export { createRunActionsController } from './controllers/run_actions';
                     export { buildThreadGroups } from './utils';`, resolveDir: process.cwd() },
  write: false, bundle: true, format: 'iife', globalName: 'Actions', charset: 'utf8',
});
const load = new Function('document', 'Date', 'setTimeout', 'clearTimeout',
  bundle.outputFiles[0].text + '\nreturn Actions;');
const ok = structuredContent => ({structuredContent});
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
};
const run = (id, patch = {}) => ({run_id:id, thread_group_id:`thread-${id}`, parent_session_id:`parent-${id}`,
  status:'running', backend:'broker', mode:'read-only', turn_index:1, control_seq:2,
  active_turn_id:`turn-${id}`, can_steer_live:true, ...patch});
const done = (id, patch = {}) => run(id, {status:'done', can_resume_next_turn:true, ...patch});
const draft = (text = '继续') => ({prompt:text, images:[]});
const unconfirmed = id => ok({ok:false, run_id:id, status:'running', cancel_unconfirmed:true,
  reason_code:'delivery_unknown', can_force_stop_broker:true});
const preview = epoch => ok({ok:false, reason_code:'confirmation_required', expected_owner_epoch:epoch});
function boot(first = run('a')) {
  let now = 120000, counter = 0;
  const timers = new Map(), calls = [], toasts = [], views = [], composing = new Set();
  const clock = {
    advance(ms, fire = true) {
      now += ms;
      if (fire) for (const [id, t] of timers) if (t.until <= now) { timers.delete(id); t.fn(); }
    }, timers,
  };
  const doc = {activeElement:null, fields:[], querySelectorAll(){ return this.fields; }};
  const {createRunActionsController, buildThreadGroups} = load(doc, {now:() => now},
    (fn, ms) => { timers.set(++counter, {fn,until:now + ms}); return counter; }, id => timers.delete(id));
  const ctx = {
    resourcesActive:true, isSidecarSurface:true, viewMode:'panel', activeTab:'subagents',
    monitorServerGroups:[], monitorRunMutationSeq:0, historyFilter:'all',
    followupDrafts:new Map(), pendingSteerRequestIds:new Map(), pendingFollowupRequestIds:new Map(),
    pendingRetryRequestIds:new Map(), steerSending:new Set(), followupSending:new Set(), retrySending:new Set(),
    isComposingInput:field => composing.has(field), activeScopeParentSessionId:() => ctx.scope,
    getMonitorGroups:() => buildThreadGroups(ctx.panelRuns, ctx.monitorServerGroups),
    findActionRun:id => ctx.activeTab === 'history' ? ctx.historySelectedRunDetail :
      ctx.currentRun?.run_id === id ? ctx.currentRun : ctx.panelRuns.find(r => r.run_id === id),
    switchTab(tab) { views.push(['tab',tab]); ctx.activeTab = tab; },
    showToast(text) { toasts.push(text); }, render() { views.push(['render']); },
    errorText:err => err.message, extractToolErrorMessage:(res, message) => res?.structuredContent?.error ?? message,
    async callTool(name, args) { calls.push([name,args]); return ctx.reply(name,args); },
    reply:() => { throw Error('unexpected RPC'); },
    clearTurnEndedNotice() {}, flushDeferredAutoFollow() { views.push(['flush']); },
    async selectRun(id) { views.push(['select',id]); ctx.activeRunId = id; },
    focusTransitionRun(r) { views.push(['focus', r.run_id]); activate(r); },
    async refreshMonitorRuns(force) { views.push(['refresh',force]); },
    revealMonitorRunScope() {}, syncPollingTimers() {}, applyArchiveResult:() => true,
  };
  function activate(r) {
    ctx.scope = r.parent_session_id; ctx.panelRuns = [{...r}]; ctx.currentRun = r; ctx.activeRunId = r.run_id;
  }
  activate(first);
  const actions = createRunActionsController(ctx);
  async function stop(id = 'a') { await actions.handleStopRun(id); await actions.handleStopRun(id); }
  return {ctx, actions, activate, calls, toasts, views, clock, stop, doc, composing};
}
"""


@unittest.skipUnless(NODE and (UI / "node_modules" / "esbuild").exists(), "node/esbuild unavailable")
class TestUiActions(unittest.TestCase):
    def run_js(self, script: str) -> None:
        result = subprocess.run(
            [NODE, "--input-type=module"], input=HARNESS + script, cwd=UI,
            encoding="utf-8", errors="replace", capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_stop_confirmation_timeout_per_run_and_disposition(self) -> None:
        self.run_js(r"""
const {actions:a, ctx, clock, activate, calls, toasts, stop} = boot();
await a.handleStopRun('a');
assert.equal(a.getStopState('a').stopConfirm,true);
clock.advance(4000);
assert.equal(a.getStopState('a').stopConfirm,false);
await a.handleStopRun('a'); a.cancelStopConfirmation();
assert.equal(clock.timers.size,0);
await a.handleStopRun('a'); clock.advance(4001,false); await a.handleStopRun('a');
assert.equal(calls.length,0); // 即使后台计时器延迟，也不能消费过期确认。
const wait = deferred();
ctx.reply = (_,args) => args.run_id === 'a' ? wait.promise : ok({run_id:'b',status:'cancelled',ok:false});
const first = a.handleStopRun('a');
assert.equal(a.getStopState('a').stopPending,true);
await stop('a');
activate(run('b'));
await a.handleStopRun('a'); await stop('b');
assert.deepEqual(calls,[['cancel_run',{run_id:'a'}],['cancel_run',{run_id:'b'}]]);
assert.match(toasts.at(-1),/已取消/);
wait.resolve(unconfirmed('a')); await first;
assert.equal(a.getStopState('a').stopPending,false);
assert.equal(a.getStopState('b').stopUnconfirmed,false);
assert.match(toasts.at(-1),/已取消/);
activate(run('a'));
for (const [reply, text] of [
  [ok({run_id:'a',status:'interrupting'}),/已受理/],
  [ok({run_id:'a',status:'running'}),/已受理/],
  [ok({run_id:'a',status:'error',ok:false}),/已经结束/],
  [ok({run_id:'a',status:'interrupting',reason_code:'timeout',cancel_actor:'user'}),/停止未确认/],
  [unconfirmed('b'),/停止未确认/], [{isError:true},/停止未确认/], [{},/停止未确认/],
]) {
  ctx.reply = () => reply; await stop();
  assert.match(toasts.at(-1),text); assert.equal(a.getStopState('a').canForceStop,false);
}
ctx.reply = () => { throw Error('timeout'); }; await stop();
assert.equal(a.getStopState('a').stopUnconfirmed,true);
assert.equal(a.getStopState('a').canForceStop,false);
""")

    def test_broker_preview_scope_epoch_expiry_and_one_shot_confirmation(self) -> None:
        self.run_js(r"""
const {actions:a, ctx, calls, clock, stop, toasts} = boot();
const force = () => a.handleForceStopBroker('a');
ctx.reply = () => unconfirmed('a');
await force(); assert.equal(calls.length,0);
await stop();
assert.equal(a.getStopState('a').canForceStop,true);
ctx.isSidecarSurface = false; await force(); assert.equal(calls.length,1);
ctx.isSidecarSurface = true;
for (const epoch of [null, '7', -1, 0, 0.5, 2**56]) {
  ctx.reply = () => preview(epoch); await force();
  assert.equal(a.getStopState('a').forceStopConfirm,false);
}
const pending = deferred(); ctx.reply = () => pending.promise;
const preparing = force(); await force(); a.cancelStopConfirmation();
pending.resolve(preview(7)); await preparing;
assert.equal(a.getStopState('a').forceStopConfirm,false);
ctx.reply = () => preview(9); await force();
assert.match(toasts.at(-1),/其他运行任务/);
assert.equal(a.getStopState('a').forceStopConfirm,true);
clock.advance(60000,false); await force();
assert.ok(calls.slice(1).every(([name,args]) => name === 'force_stop_broker' && Object.keys(args).length === 0));
clock.advance(60000); assert.equal(a.getStopState('a').forceStopConfirm,false);
ctx.reply = () => preview(17); await force();
const wait = deferred(); ctx.reply = () => wait.promise;
const stopping = force(); await force();
assert.equal(a.getStopState('a').forceStopConfirm,false);
assert.equal(calls.filter(([,args]) => args.confirm).length,1);
assert.deepEqual(calls.at(-1),['force_stop_broker',{confirm:true,expected_owner_epoch:17}]);
wait.resolve(ok({ok:false,reason_code:'broker_confirmation_stale',message:'已失效'})); await stopping;
assert.equal(toasts.at(-1),'已失效');
ctx.reply = () => preview(18); await force();
assert.deepEqual(calls.at(-1),['force_stop_broker',{}]);
ctx.reply = () => ok({ok:true,broker_stopped:true,reason_code:'broker_stopped'}); await force();
assert.deepEqual(calls.at(-1),['force_stop_broker',{confirm:true,expected_owner_epoch:18}]);
assert.match(toasts.at(-1),/未确认子进程/);
assert.equal(a.getStopState('a').canForceStop,false);
assert.equal(clock.timers.size,0);
""")

    def test_target_membership_and_sidecar_only_writes(self) -> None:
        self.run_js(r"""
const {actions:a, ctx, calls, stop, activate} = boot();
const r = ctx.currentRun;
for (const invalid of [
  () => { ctx.scope = 'parent-b'; }, () => { ctx.activeRunId = 'b'; },
  () => { ctx.panelRuns = [run('b')]; }, () => { ctx.panelRuns[0].thread_group_id = 'other'; },
  () => { ctx.panelRuns[0].parent_session_id = 'parent-b'; },
  () => { ctx.panelRuns[0].status = 'done'; },
  () => { ctx.panelRuns.push(run('next',{thread_group_id:r.thread_group_id,turn_index:2})); },
]) {
  activate(r); invalid(); await stop(); await a.submitSteer(r,draft());
  assert.equal(a.getStopState('a').stopConfirm,false);
}
activate(r); ctx.isSidecarSurface = false; await a.submitSteer(r,draft());
assert.equal(calls.length,0);
assert.match(a.getTransitionFeedback('a').error,/Sidecar/);
ctx.isSidecarSurface = true;
ctx.reply = () => ({isError:true,structuredContent:{reason_code:'sidecar_required'}});
await a.submitSteer(r,draft());
assert.equal(ctx.transitionFeedback.disposition,'rejected');
assert.match(ctx.transitionFeedback.error,/Sidecar/);
assert.equal(ctx.pendingSteerRequestIds.size,0);
""")

    def test_late_conflict_never_rewinds_controls_or_other_sessions_receipt(self) -> None:
        self.run_js(r"""
const {actions:a, ctx, calls, activate} = boot();
const wait = deferred();
ctx.reply = () => wait.promise;
const first = a.submitSteer(ctx.currentRun,draft());
await a.submitSteer(ctx.currentRun,draft('other'));
assert.deepEqual([...ctx.steerSending],['a']);
ctx.currentRun = {...ctx.currentRun,control_seq:10,control_events:[{seq:10}]};
ctx.panelRuns[0] = {...ctx.panelRuns[0],control_seq:9,control_events:[{seq:9}]};
wait.resolve(ok({disposition:'rejected',reason_code:'control_conflict',control_seq:8,control_events:[{seq:8}]}));
await first;
assert.equal(calls.length,1);
assert.deepEqual(ctx.currentRun.control_events,[{seq:10}]);
assert.deepEqual(ctx.panelRuns[0].control_events,[{seq:9}]);
for (const seq of [undefined, NaN, 10, 11]) {
  ctx.reply = () => ok({disposition:'rejected',reason_code:'control_conflict',control_seq:seq,control_events:seq===10 ? [] : [{seq}]});
  await a.submitSteer(ctx.currentRun,draft());
  assert.equal(ctx.currentRun.control_events[0].seq,seq === 11 ? 11 : 10);
}
const slow = deferred(); ctx.reply = () => slow.promise;
const old = a.submitSteer(ctx.currentRun,draft()); activate(run('b'));
ctx.reply = () => { throw Error('simulated timeout'); };
await a.submitSteer(ctx.currentRun,draft());
const original = calls.at(-1)[1];
assert.equal(ctx.steerSending.has('a'),true);
assert.match(ctx.transitionFeedback.error,/simulated timeout/);
slow.resolve(ok({run_id:'a',disposition:'rejected',reason_code:'turn_already_completed'})); await old;
assert.equal(a.getTransitionFeedback('a').reasonCode,'turn_already_completed');
assert.equal(ctx.transitionFeedback.runId,'b');
assert.equal(a.getTransitionFeedback('b').disposition,'unknown');
ctx.currentRun.control_seq = 12;
ctx.reply = (_,args) => ok({run_id:'b',request_id:args.request_id,disposition:'accepted',ok:true,control_seq:13});
await a.submitSteer(ctx.currentRun,draft());
assert.deepEqual(calls.at(-1)[1],original);
assert.equal(ctx.pendingSteerRequestIds.size,0);
assert.equal(ctx.steerSending.size,0);
""")

    def test_late_followup_preserves_images_and_only_follows_same_session(self) -> None:
        self.run_js(r"""
const {ctx,actions:a,views,calls,activate} = boot();
const input = {prompt:'继续', images:['one.png'], imageInput:'two.png', imagesOpen:true};
ctx.followupDrafts.set('thread-a',input);
ctx.reply = () => ok({run_id:'a',disposition:'rejected',reason_code:'turn_already_completed'});
await a.submitSteer(ctx.currentRun,input); await a.submitSteer(ctx.currentRun,input);
assert.equal(calls.length,1);
assert.deepEqual(ctx.followupDrafts.get('thread-a'),input);
const wait = deferred(); ctx.reply = () => wait.promise;
const next = a.submitFollowup(ctx.currentRun,input,true);
assert.equal(calls.at(-1)[0],'send_followup'); assert.equal(calls.at(-1)[1].images,undefined);
ctx.activeTab = 'models';
wait.resolve(ok({ok:true,run_id:'a2',thread_group_id:'thread-a',parent_run_id:'a'})); await next;
assert.deepEqual(ctx.followupDrafts.get('thread-a'),{...input,prompt:''});
assert.equal(ctx.followupSending.size,0);
assert.deepEqual(views.filter(([v]) => v==='tab' || v==='focus'),[['tab','subagents'],['focus','a2']]);
activate(done('b')); const pending = deferred(); ctx.reply = () => pending.promise;
const old = a.submitFollowup(ctx.currentRun,input); activate(run('c'));
pending.resolve(ok({ok:true,run_id:'b2',thread_group_id:'thread-b'})); await old;
assert.equal(ctx.activeRunId,'c');
assert.deepEqual(views.filter(([v]) => v==='focus'),[['focus','a2']]);
""")

    def test_model_capacity_rejection_preserves_draft_and_releases_request(self) -> None:
        self.run_js(r"""
for (const action of ['followup','retry','late']) {
  const {ctx,actions:a,calls,views,doc} = boot(action==='late' ? run('a') : done('a'));
  const input = {prompt:'保留这段文字',images:['one.png'],imageInput:'two.png',imagesOpen:true};
  ctx.followupDrafts.set('thread-a',structuredClone(input));
  const field = {dataset:{followupInput:'a'},value:input.prompt}; doc.fields=[field];
  if (action==='late') {
    ctx.reply = () => ok({run_id:'a',disposition:'rejected',reason_code:'turn_already_completed'});
    await a.submitSteer(ctx.currentRun,input);
  }
  const send = () => action==='retry' ? a.submitRetry('a',false) : a.submitFollowup(ctx.currentRun,input,action==='late');
  const rejected = {ok:false,run_id:'a',reason_code:'model_capacity_exhausted',model:'vendor/expensive',
    active_for_model:2,model_limit:2,active_run_ids:['holder-1','holder-2'],error:'capacity exceeded'};
  ctx.reply = () => ({...ok(rejected),isError:action==='retry'});
  await send();
  const receipt=a.getTransitionFeedback('a');
  assert.match(receipt.error,/vendor\/expensive.*已达并发上限.*2\/2.*等待.*其他模型.*holder-1.*holder-2/);
  if (action==='late') assert.equal(receipt.reasonCode,'turn_already_completed');
  assert.equal(ctx.currentRun.run_id,'a'); assert.equal(ctx.activeRunId,'a');
  assert.deepEqual(ctx.followupDrafts.get('thread-a'),input); assert.equal(field.value,input.prompt);
  assert.equal(ctx.pendingFollowupRequestIds.size+ctx.pendingRetryRequestIds.size,0);
  assert.equal(ctx.followupSending.size+ctx.retrySending.size,0);
  assert.deepEqual(views.filter(([v])=>v==='focus'||v==='refresh'),[]);
  assert.equal(calls.length,action==='late' ? 2 : 1);
  const previous = calls.at(-1)[1].request_id;
  if (action==='followup') assert.deepEqual(calls.at(-1)[1].images,['one.png']);
  ctx.reply = () => ok({ok:true,run_id:'a2',thread_group_id:'thread-a'});
  await send(); assert.notEqual(calls.at(-1)[1].request_id,previous); assert.equal(ctx.activeRunId,'a2');
}
const {ctx,actions:a} = boot(done('a'));
ctx.reply=()=>ok({ok:false,reason_code:'capacity_exhausted',error:'全局槽位已满',active_runs:5,max_concurrent_runs:5});
await a.submitRetry('a',false); assert.match(a.getTransitionFeedback('a').error,/全局槽位已满/);
assert.doesNotMatch(a.getTransitionFeedback('a').error,/模型/);
""")

    def test_retry_and_followup_locks_are_per_run(self) -> None:
        self.run_js(r"""
for (const action of ['retry','followup']) {
  const {ctx,actions:a,calls,activate,views} = boot(done('a'));
  const lock = ctx[`${action}Sending`], slow = deferred(), fast = deferred();
  const send = () => action === 'retry' ? a.submitRetry(ctx.activeRunId,false) : a.submitFollowup(ctx.currentRun,draft());
  ctx.reply = (_,args) => args.run_id === 'a' ? slow.promise : fast.promise;
  const first = send(); await send(); activate(done('b')); const second = send(); await send();
  assert.deepEqual([...lock],['a','b']); assert.equal(calls.length,2);
  slow.resolve(ok({ok:true,run_id:'a2'})); await first;
  assert.deepEqual([...lock],['b']); assert.equal(ctx.activeRunId,'b');
  ctx.activeTab = 'models'; fast.resolve(ok({ok:true,run_id:'b2'})); await second;
  assert.equal(lock.size,0);
  assert.deepEqual(views.filter(([v]) => v==='tab' || v==='focus'),[['tab','subagents'],['focus','b2']]);
}
const {ctx,actions:a,calls,views} = boot();
const record = done('old',{mode:'write'});
ctx.activeTab = 'history'; ctx.historySelectedRunId = 'old'; ctx.historySelectedRunDetail = record;
ctx.historyPayload = {sessions:[{runs:[record]}]};
await a.submitRetry('old',false); assert.equal(calls.length,0);
assert.equal(ctx.pendingWriteRetryRunId,'old');
ctx.reply = () => ok({ok:true,run_id:'new',retry_of_run_id:'old'});
await a.submitRetry('old',true);
assert.equal(calls.length,1); assert.equal(ctx.activeRunId,'new');
assert.deepEqual(views.filter(([v]) => v==='tab'),[['tab','subagents']]);
""")

    def test_cleanup_invalidates_inflight_and_does_not_unlock_reconnected_request(self) -> None:
        self.run_js(r"""
const {ctx,actions:a,views,clock,stop,toasts} = boot();
const slow = deferred(), fresh = deferred();
ctx.reply = () => slow.promise;
const stale = a.submitSteer(ctx.currentRun,draft());
await a.handleStopRun('a');
ctx.resourcesActive = false; a.cleanupRunActions();
assert.equal(clock.timers.size,0); assert.equal(ctx.steerSending.size,0);
ctx.resourcesActive = true; ctx.reply = () => fresh.promise;
const current = a.submitSteer(ctx.currentRun,draft());
const count = views.length;
slow.resolve(ok({ok:true,run_id:'a',disposition:'accepted',control_seq:88})); await stale;
assert.equal(ctx.currentRun.control_seq,2);
assert.equal(ctx.steerSending.has('a'),true);
assert.equal(views.length,count);
assert.equal(ctx.pendingSteerRequestIds.size,1);
fresh.reject(Error('disconnect')); await current;
const pending = deferred(); ctx.reply = () => pending.promise;
await a.handleStopRun('a'); const cancel = a.handleStopRun('a');
a.cleanupRunActions(); pending.resolve(unconfirmed('a')); await cancel;
assert.equal(a.getStopState('a').canForceStop,false); assert.equal(toasts.length,0);
""")

    def test_close_refresh_failure_and_reopen_queued_group_update(self) -> None:
        self.run_js(r"""
for (const all of [false,true]) for (const switched of [false,true]) {
  const {ctx,actions:a,toasts,views} = boot(done('a'));
  ctx.reply = () => { if (switched) ctx.scope = 'other'; return ok({closed_ids:['a']}); };
  ctx.refreshMonitorRuns = async force => { views.push(['refresh',force]); throw Error('offline'); };
  if (all) await a.handleCloseAllFinished(); else await a.handleCloseRun('a');
  assert.equal(toasts.some(text => /刷新失败.*offline/.test(text)),true);
  assert.deepEqual(views.at(-1),['refresh',true]);
}
for (const stale of ['inactive','inline','valid']) {
  const {ctx,actions:a,views} = boot(done('a'));
  ctx.activeTab = 'history'; ctx.monitorServerGroups = [{thread_group_id:'thread-b',closed:true}];
  const pending = deferred(); ctx.reply = () => pending.promise;
  const reopening = a.handleReopenRun('b');
  if (stale === 'inactive') ctx.resourcesActive = false;
  if (stale === 'inline') ctx.viewMode = 'inline';
  pending.resolve(ok(done('b'))); await reopening;
  if (stale !== 'valid') { assert.equal(views.length,0); continue; }
  assert.deepEqual(views,[['tab','subagents'],['select','b'],['refresh',true]]);
  assert.equal(ctx.monitorServerGroups.length,1); assert.equal(ctx.monitorServerGroups[0].head_run_id,'b');
  assert.ok(!ctx.monitorServerGroups[0].closed);
}
""")

    def test_close_actions_ignore_cached_scope_during_switch(self) -> None:
        self.run_js(r"""
const {ctx, actions, calls, views, toasts} = boot(done('a'));
ctx.scopeSwitching = true;
ctx.reply = () => ok({closed_ids:['a']});
await actions.handleCloseRun('a');
await actions.handleCloseAllFinished();
assert.deepEqual(calls,[]);
assert.deepEqual(views,[]);
assert.deepEqual(toasts,[]);
ctx.scopeSwitching = false;
await actions.handleCloseRun('a');
await actions.handleCloseAllFinished();
assert.deepEqual(calls,[['close_run',{run_id:'a',parent_session_id:'parent-a'}],
  ['close_run',{close_all_finished:true,parent_session_id:'parent-a'}]]);
""")

    def test_followup_image_controls_refresh_footer_and_keep_render_fallback(self) -> None:
        self.run_js(r"""
for (const withHook of [true, false]) {
  const {ctx, actions, doc, views, calls} = boot(done('a'));
  const input = Object.assign(new EventTarget(), {value:''});
  const image = Object.assign(new EventTarget(), {value:'', focus() { views.push(['focus']); }});
  const toggle = new EventTarget(), add = new EventTarget();
  const remove = Object.assign(new EventTarget(), {dataset:{followupDelImage:'0'}});
  const fields = {'[data-followup-input]':input, '#followup-image-input':image,
    '#followup-toggle-images':toggle, '#followup-add-image':add};
  const form = Object.assign(new EventTarget(), {dataset:{followupForm:'a'},
    querySelector: selector => fields[selector] ?? null,
    querySelectorAll: selector => selector === '[data-followup-del-image]' ? [remove] : [],
  });
  doc.getElementById = id => id === 'followup-image-input' ? image : null;
  if (withHook) ctx.requestFooterRefresh = selector => views.push(['footer',selector]);
  const getDraft = () => ctx.followupDrafts.get('thread-a');
  const click = button => button.dispatchEvent(new Event('click'));
  actions.bindFollowup({querySelector: () => form});
  click(toggle);
  assert.equal(getDraft().imagesOpen,true);
  image.value = 'E:/first.png'; click(add);
  assert.deepEqual(getDraft().images,['E:/first.png']);
  assert.equal(image.value,'');
  image.value = 'E:/second.png';
  const enter = Object.assign(new Event('keydown',{cancelable:true}),{key:'Enter'});
  image.dispatchEvent(enter);
  assert.equal(enter.defaultPrevented,true);
  assert.deepEqual(getDraft().images,['E:/first.png','E:/second.png']);
  click(remove);
  assert.deepEqual(getDraft().images,['E:/second.png']);
  click(toggle);
  assert.equal(getDraft().imagesOpen,false);
  assert.equal(calls.length,0);
  const expected = Array.from({length:4}, () => withHook ? [['footer','#followup-image-input']] : [['render'],['focus']]).flat();
  expected.push(withHook ? ['footer','#followup-toggle-images'] : ['render']);
  assert.deepEqual(views,expected);
}
""")

    def test_input_mount_ime_and_acknowledgement_respect_unsent_text(self) -> None:
        self.run_js(r"""
for (const kind of ['steer','followup']) {
  const {ctx,actions:a,calls,doc,composing} = boot(kind==='steer' ? run('a') : done('a'));
  const input = Object.assign(new EventTarget(),{dataset:{[`${kind}Input`]:'a'},value:''});
  const image = Object.assign(new EventTarget(),{value:''});
  const form = Object.assign(new EventTarget(),{dataset:{[`${kind}Form`]:'a'},
    querySelector:sel => sel === `[data-${kind}-input]` ? input : sel==='#followup-image-input' ? image : null,
    querySelectorAll:() => [],
  });
  const scope = {querySelector:() => form}; doc.fields = [input];
  const initial = {prompt:'草稿',images:[],imageInput:'图片'};
  ctx.followupDrafts.set('thread-a',initial);
  if (kind === 'steer') a.bindSteer(scope); else a.bindFollowup(scope);
  assert.equal(input.value,'草稿');
  const submit = () => form.dispatchEvent(new Event('submit',{cancelable:true}));
  doc.activeElement = input; input.value = '组字中'; composing.add(input);
  input.dispatchEvent(new Event('input')); submit();
  composing.delete(input);
  input.dispatchEvent(Object.assign(new Event('input'),{isComposing:true}));
  if (kind==='followup') {
    assert.equal(image.value,'图片'); composing.add(image);
    image.value = '路径拼音'; image.dispatchEvent(new Event('input')); submit(); composing.delete(image);
  }
  assert.equal(calls.length,0); assert.deepEqual(ctx.followupDrafts.get('thread-a'),initial);
  const pending = deferred(); ctx.reply = () => pending.promise;
  input.value = '正确文本'; input.dispatchEvent(new Event('input')); submit();
  assert.equal(calls[0][1].prompt,'正确文本'); assert.equal(doc.activeElement,input);
  if (kind === 'steer') {
    pending.resolve(ok({ok:true,disposition:'accepted',run_id:'a',control_seq:3}));
  } else {
    input.value = '未发的下一条'; input.dispatchEvent(new Event('input'));
    pending.resolve(ok({ok:true,run_id:'a2'}));
  }
  await new Promise(resolve => setImmediate(resolve));
  const untouched = kind === 'steer' ? '' : '未发的下一条';
  assert.equal(input.value,untouched); assert.equal(ctx.followupDrafts.get('thread-a').prompt,untouched);
  assert.equal(doc.activeElement,input);
}
""")
