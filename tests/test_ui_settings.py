"""Bundle the settings controllers in memory and drive out-of-order responses offline."""

from pathlib import Path
import shutil
import subprocess
import unittest


UI = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "ui-src"
NODE = shutil.which("node")
HARNESS = r"""
import assert from 'node:assert/strict';
import {build} from 'esbuild';
const built = await build({
  stdin:{resolveDir:process.cwd(), contents:`
    export * from './controllers/settings'; export * from './controllers/updater';
    export * from './views/models'; export * from './transport';`},
  format:'iife', globalName:'api', bundle:true, write:false,
});
const api = Function(built.outputFiles[0].text + ';return api;')();
const nodes = new Map();
globalThis.document = {hidden:false, getElementById:id => nodes.get(id), querySelectorAll:() => []};
globalThis.window = globalThis;
Object.defineProperty(globalThis,'navigator',{value:{onLine:true},configurable:true});
const ok = structuredContent => ({structuredContent});
const flush = () => new Promise(r => setImmediate(r));
const row = (slug, extra = {}) => ({slug, display_name:slug, source:'catalog', supported_reasoning_levels:['medium'],
  probe:{fingerprint:slug,checked_at:10,status:'verified'}, ...extra});
const data = () => ({
  models:[row('a/default'),row('a/x'),row('a/y'),row('a/z'),row('b/x'),row('a/orchestrator')],
  providers:[{id:'A',base_url:'https://a.example'},{id:'B',base_url:'https://b.example'}],
  workbench_config:{defaults:{model:'a/default',provider:'A'},mapping:{},presets:{},custom_models:[],
    disabled_presets:[],excluded_models:['a/y']},
  effective_defaults:{provider:'A'}, standard_efforts:['medium'], enabled:true,
  doctor:{checks:{},ok:false},cli_install:{status:'idle'},private_oauth:{state:'idle'},
});
function setup(sidecar=true) {
  const calls = [], toasts = [];
  const ctx = {isSidecarSurface:sidecar,resourcesActive:true, activeTab:'models',viewMode:'panel',
    configWritePending:false,configMutationSeq:0,configRefresh:api.createRefreshQueue(),
    pollEpoch:0, cliInstallRevision:0,privateOAuthRevision:0,cliInstallPollTimer:null,
    workbenchData:data(), workbenchDraft:data().workbench_config,codexEnabled:true,excludeOrchestratorModels:true,
    slotHtmlCache:new Map(), render(){},checkVersionMismatch(){},showToast:m => toasts.push(m),
    errorText:String,extractToolErrorMessage:api.extractToolErrorMessage,
    callTool:(name,args) => new Promise((resolve,reject) => calls.push({name,args,reply:d => resolve(ok(d)),reject})),
  };
  const ctrl = api.createSettingsController(ctx);
  return {ctx,ctrl,calls,toasts,state:ctrl.getModelManager()};
}
function modelLimitFields(...slugs) {
  const fields = slugs.map(modelLimit => ({
    value:'', dataset:{modelLimit,max:'5'},
    getAttribute(key) {return this[key];}, setAttribute(key,value) {this[key] = value;},
  }));
  document.querySelectorAll = selector => selector==='[data-model-limit]' ? fields : [];
  return fields;
}
"""


@unittest.skipUnless(NODE and (UI / "node_modules" / "esbuild").exists(), "node/esbuild unavailable")
class TestUiSettings(unittest.TestCase):
    def run_js(self, script: str) -> None:
        result = subprocess.run(
            [NODE, "--input-type=module"], input=HARNESS + script, cwd=UI,
            encoding="utf-8", errors="replace", capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_model_limit_controls_and_case_insensitive_draft(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,calls,state} = setup();
const baseline = ctx.workbenchData.workbench_config;
baseline.mapping.max_concurrent_runs = 5;
ctx.workbenchDraft = ctrl.cloneConfig(baseline);
let [x,z] = modelLimitFields('a/x','a/z');
ctrl.syncDraftFromDom();
assert.equal(ctrl.isWorkbenchDirty(),false); // 旧配置没有 limits，与空映射等价。
baseline.limits = {model_concurrency_limits:{'A/X':2,'hidden/old':4}};
ctx.workbenchDraft = ctrl.cloneConfig(baseline);
ctx.workbenchData.models.push(row('A/X'),row('unsafe"<&/name'),row('hidden/new',{visibility:'hide'}));
const render = isSidecarSurface => api.renderModelsView({data:ctx.workbenchData,draft:ctx.workbenchDraft,
  isSidecarSurface,modelManager:state,update:{},searchQuery:'a/x',excludeOrchestratorModels:true});
assert.doesNotMatch(render(true),/id="(?:cfg-model-limits|model-manager-panel)"/);
assert.match(render(true),/id="cfg-map-max-conc"/);
assert.match(render(true),/class="catalog-row-meta"[^]*并发上限 2\/5[^]*data-open-model-manager="limited">调整并发/);
state.open = true;
const html = render(true);
assert.doesNotMatch(html,/id="cfg-model-limits"/);
assert.match(html,/id="model-manager-panel"[^]*data-model-limit="A\/X"[^>]*><option value="">跟随全局 \(5\)<\/option><option value="1">1<\/option><option value="2" selected>/);
assert.match(html,/data-model-limit="unsafe&quot;&lt;&amp;\/name"/);
assert.match(html,/data-model-limit="a\/y"/);
assert.match(html,/data-model-limit="hidden\/new"/);
assert.doesNotMatch(html,/<option value="6">/);
const fallback = render(false);
assert.match(fallback,/id="cfg-model-limits"[^]*data-model-limit="A\/X"/);
assert.match(fallback,/data-model-limit="hidden\/old"/);
assert.doesNotMatch(fallback,/id="model-manager-panel"|data-open-model-manager|data-model-limit="(?:a\/y|a\/orchestrator|hidden\/new)"/);
let alias;
[x,alias,z] = modelLimitFields('a/x','A/X','a/z');
x.value=alias.value='2'; ctrl.syncDraftFromDom(); assert.equal(ctrl.isWorkbenchDirty(),false);
x.value='1'; z.value='5'; ctrl.syncDraftFromDom(); assert.equal(ctrl.isWorkbenchDirty(),true);
assert.equal(alias.value,'1');
assert.deepEqual(ctx.workbenchDraft.limits.model_concurrency_limits,{'A/X':1,'hidden/old':4,'a/z':5});
assert.equal(baseline.limits.model_concurrency_limits['A/X'],2);
x.value=''; z.value=''; ctrl.syncDraftFromDom();
assert.deepEqual(ctx.workbenchDraft.limits.model_concurrency_limits,{'hidden/old':4});
assert.equal(alias.value,'');
x.value='2'; ctrl.syncDraftFromDom(); assert.equal(ctrl.isWorkbenchDirty(),false);
assert.equal(api.hasDirtyModelLimits(baseline,{...baseline,limits:{model_concurrency_limits:{'HIDDEN/OLD':4,'a/x':2}}}),false);
const [proto] = modelLimitFields('__proto__'); proto.value='3'; ctrl.syncDraftFromDom();
assert.equal(Object.hasOwn(ctx.workbenchDraft.limits.model_concurrency_limits,'__proto__'),true);
assert.equal(ctx.workbenchDraft.limits.model_concurrency_limits.__proto__,3);
assert.equal(calls.length,0);
""")

    def test_limited_filter_orphans_and_save_close_preserve_hidden_limits(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,state,calls} = setup();
ctx.workbenchData.providers[0].base_url = '';
const saved = ctx.workbenchData.workbench_config;
saved.mapping.max_concurrent_runs = 5;
saved.limits = {model_concurrency_limits:{'A/X':2,'a/y':3,'orphan/OLD':4}};
ctx.workbenchDraft = ctrl.cloneConfig(saved);
ctrl.openModelManager('limited');
assert.equal(state.filter,'limited');
ctrl.setModelManagerFilter('invalid');
assert.equal(state.filter,'limited');
const panel = options => api.renderModelManagerPanel(ctx.workbenchData,ctx.workbenchDraft,state,true,options);
assert.match(panel(),/全局并发上限 5 \| 已单独限额 3/);
assert.match(panel(),/data-manager-filter="limited" aria-pressed="true">已设限 <span data-manager-limited-count>3/);
assert.match(panel(),/id="manager-save-done-btn"[^>]* hidden/);
assert.match(panel(),/id="close-model-manager-btn"[^>]*>完成/);
assert.match(panel(),/data-model-limit="a\/x"/);
assert.match(panel(),/data-model-limit="a\/y"/); // excluded but still limited
assert.doesNotMatch(panel(),/data-model-limit="a\/z"/);
const orphan = panel().split('data-manager-orphan-group')[1];
assert.match(orphan,/仅保留限额记录[^]*已移出目录[^]*data-model-limit="orphan\/OLD"/);
assert.doesNotMatch(orphan,/data-manager-(?:switch|edit-toggle|group-toggle)/);
ctrl.setModelManagerFilter('on');
assert.doesNotMatch(panel(),/data-manager-orphan-group/);
ctrl.setModelManagerFilter('limited');
ctrl.setModelManagerQuery('OrPhAn');
assert.doesNotMatch(panel(),/data-model-limit="a\/x"|没有匹配的模型/);
const [orphanField] = modelLimitFields('orphan/OLD');
orphanField.value='5'; ctrl.syncDraftFromDom();
assert.equal(ctx.workbenchDraft.limits.model_concurrency_limits['orphan/OLD'],5);
orphanField.value=''; ctrl.syncDraftFromDom();
assert.doesNotMatch(panel(),/data-manager-orphan-group/);
assert.match(panel({configWritePending:true}),/id="manager-save-done-btn"[^>]* disabled>保存配置并完成/);
assert.match(panel(),/id="manager-save-done-btn"[^>]*class="btn btn-primary btn-sm">保存配置并完成/);
assert.match(panel(),/id="close-model-manager-btn"[^>]*>仅收起/);
const request = ctrl.saveAndCloseModelManager();
assert.deepEqual(calls.map(c=>c.name),['save_workbench_config']);
assert.deepEqual(calls[0].args.limits,{model_concurrency_limits:{'A/X':2,'a/y':3}});
assert.equal(state.open,true);
calls[0].reply({saved:calls[0].args});
assert.equal(await request,true);
assert.equal(state.open,false);
""")

    def test_manager_save_conflict_reveals_limit_and_updates_ui_in_place(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,state,calls,toasts} = setup();
const saved = ctx.workbenchData.workbench_config;
saved.mapping.max_concurrent_runs=5;
saved.limits={model_concurrency_limits:{'A/X':4}};
ctx.workbenchDraft=ctrl.cloneConfig(saved);
const [z] = modelLimitFields('a/z'); z.value='1';
const summary={}, count={}, save={}, close={};
const elements={'[data-manager-limit-summary]':summary,'[data-manager-limited-count]':count,
  '#manager-save-done-btn':save,'#close-model-manager-btn':close};
nodes.set('model-manager-panel',{querySelector:selector=>elements[selector]});
nodes.set('cfg-def-model',{value:'a/default'});
nodes.set('cfg-def-provider',{value:'A'});
nodes.set('cfg-map-max-conc',{value:'2',reportValidity:()=>true});
document.querySelector=()=>null;
state.open=true; state.filter='all'; state.query='a/z';
let renders=0, focus=0, scroll=[];
ctx.renderBackground=()=>{};
ctx.render=()=>{
  renders++;
  if (state.filter==='limited' && state.query==='') {
    const [field] = modelLimitFields('a/x'); field.value='4';
    field.scrollIntoView=options=>scroll.push(options);
    field.focus=()=>focus++;
  }
};
ctrl.syncDraftFromDom(); ctrl.updateDirtySaveBar();
assert.equal(renders,0);
assert.match(summary.innerHTML,/全局并发上限 2 \| 已单独限额 2 <span class="badge badge-warn">超限 1/);
assert.equal(count.textContent,'2'); assert.equal(save.hidden,false); assert.equal(save.disabled,false);
assert.equal(close.textContent,'仅收起');
ctx.configWritePending=true; ctrl.updateDirtySaveBar(); assert.equal(save.disabled,true);
ctx.configWritePending=false;
assert.deepEqual(api.modelLimitStats(ctx.workbenchDraft),{max:2,count:2,overflowCount:1,firstInvalidSlug:'A/X'});
assert.equal(await ctrl.saveAndCloseModelManager(),false);
assert.equal(calls.length,0); assert.match(toasts.at(-1),/A\/X.*全局上限 2/);
assert.equal(state.open,true); assert.equal(state.filter,'limited'); assert.equal(state.query,'');
assert.equal(renders,1); assert.equal(focus,1); assert.deepEqual(scroll,[{block:'center'}]);
const panel = api.renderModelManagerPanel(ctx.workbenchData,ctx.workbenchDraft,state,true);
assert.match(panel,/manager-limit-label">并发上限 <span class="badge badge-warn">超限<\/span>/);
assert.match(panel,/data-model-limit="a\/x"[^>]*aria-invalid="true"[^]*<option value="4" selected disabled>/);
""")

    def test_remote_limit_is_draft_only_and_inline_add_has_correct_label(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,state,calls} = setup();
state.open=true; state.provider='A';
state.preview={ok:true,provider:'A',remote_count:1,remote_models:[row('gw/new')]};
ctrl.toggleManagerRowEdit('a/x'); ctrl.toggleManagerRowEdit('gw/new');
const panel = () => api.renderModelManagerPanel(ctx.workbenchData,ctx.workbenchDraft,state,true);
assert.match(panel(),/data-manager-save-params="a\/x"[^>]*>保存参数/);
assert.match(panel(),/data-manager-save-params="gw\/new"[^>]*>添加并启用/);
assert.match(panel(),/data-model-limit="gw\/new"/);
const [limit] = modelLimitFields('gw/new'); limit.value='3'; ctrl.syncDraftFromDom();
assert.deepEqual(ctx.workbenchDraft.limits.model_concurrency_limits,{'gw/new':3});
assert.deepEqual(calls,[]);
const add = ctrl.saveManagerRowParams('gw/new'); await flush();
assert.equal(calls[0].name,'apply_catalog_sync');
assert.equal(calls[0].args.add[0].slug,'gw/new'); assert(!('limits' in calls[0].args));
calls[0].reply({ok:true,workbench:data()}); await add;
assert.deepEqual(ctx.workbenchDraft.limits.model_concurrency_limits,{'gw/new':3});
""")

    def test_async_settings_renders_background_and_batch_renders_once_per_reply(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,calls} = setup();
const paints=[];
ctx.render=()=>paints.push('foreground');
ctx.renderBackground=()=>paints.push(ctx.batchProbeProgress?.done ?? 'background');
const load=ctrl.loadWorkbenchConfig(); calls[0].reply(data()); await load;
assert.deepEqual(paints.splice(0),['background']);
const sync=ctrl.syncProviderModels();
assert.deepEqual(paints.splice(0),['foreground']);
calls[1].reply({ok:true,provider:'A',remote_count:0,remote_models:[]}); await sync;
assert.deepEqual(paints.splice(0),['background']);
ctx.modelSearchQuery='x';
const batch=ctrl.toggleBatchProbe();
assert.deepEqual(paints.splice(0),['foreground']);
assert.equal(calls[2].args.model,'a/x');
calls[2].reply({fingerprint:'a/x',status:'verified',checked_at:11}); await flush();
assert.deepEqual(paints.splice(0),[1]);
assert.equal(calls[3].args.model,'b/x');
calls[3].reply({fingerprint:'b/x',status:'verified',checked_at:11}); await batch;
assert.deepEqual(paints.splice(0),[2,'background']);
const write=ctrl.toggleModelEnabled('a/z',false); await flush();
assert.deepEqual(paints.splice(0),['foreground']);
calls[4].reply({ok:true,workbench:data()}); await write;
assert.deepEqual(paints.splice(0),['background']);
delete ctx.renderBackground;
const fallback=ctrl.loadWorkbenchConfig(); calls[5].reply(data()); await fallback;
assert.deepEqual(paints.splice(0),['foreground']);
""")

    def test_model_limit_draft_survives_catalog_queue_refresh_and_save_failure(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,calls,state} = setup();
const baseline = ctx.workbenchData.workbench_config;
baseline.mapping.max_concurrent_runs=5;
ctx.workbenchDraft = ctrl.cloneConfig(baseline);
const [x] = modelLimitFields('a/x'); x.value='1'; ctrl.syncDraftFromDom();
const first = ctrl.toggleModelEnabled('a/x',false), second = ctrl.toggleModelEnabled('a/z',false);
await ctrl.saveWorkbenchConfig(); await ctrl.refreshWorkbenchConfig(true); await flush();
assert.deepEqual(calls.map(c=>c.name),['apply_catalog_sync']);
assert.deepEqual(calls[0].args.hide,['a/x']); assert(!('limits' in calls[0].args));
const next = data(); next.workbench_config.mapping.max_concurrent_runs=5;
next.workbench_config.excluded_models.push('a/x');
modelLimitFields(); // 隐藏该行后，不再从 DOM 提供它的值。
calls[0].reply({ok:true,workbench:next}); await first; await flush();
assert.equal(ctx.configWritePending,true); assert.equal(state.pendingSlugs.size,1);
assert.deepEqual(ctx.workbenchDraft.limits.model_concurrency_limits,{'a/x':1});
await ctrl.saveWorkbenchConfig(); assert.equal(calls.length,2);
const last = structuredClone(next); last.workbench_config.excluded_models.push('a/z');
calls[1].reply({ok:true,workbench:last}); await second; await flush();
assert.equal(calls[2].name,'get_workbench_config'); calls[2].reply(last); await flush();
assert.deepEqual(ctx.workbenchDraft.excluded_models,['a/y','a/x','a/z']);
assert.deepEqual(ctx.workbenchDraft.limits.model_concurrency_limits,{'a/x':1});
assert.equal(ctrl.isWorkbenchDirty(),true); assert.equal(ctx.configWritePending,false);
const refused = ctrl.saveWorkbenchConfig(); await ctrl.saveWorkbenchConfig(); await ctrl.toggleModelEnabled('a/y',true);
assert.equal(calls.length,4); assert.equal(calls[3].name,'save_workbench_config');
assert.deepEqual(calls[3].args.limits,{model_concurrency_limits:{'a/x':1}});
assert.deepEqual(calls[3].args.mapping,{max_concurrent_runs:5});
calls[3].reject(Error('refused')); assert.equal(await refused,false);
assert.equal(ctrl.isWorkbenchDirty(),true); assert.equal(ctx.configWritePending,false);
const saved = ctrl.saveWorkbenchConfig();
const config = structuredClone(calls[4].args);
calls[4].reply({saved:config}); assert.equal(await saved,true);
assert.equal(ctrl.isWorkbenchDirty(),false);
assert.deepEqual(ctx.workbenchDraft.limits,config.limits);
const [clear] = modelLimitFields('A/X'); ctrl.syncDraftFromDom();
assert.equal(ctrl.isWorkbenchDirty(),true);
const cleared = ctrl.saveWorkbenchConfig();
assert.deepEqual(calls[5].args.limits,{model_concurrency_limits:{}});
calls[5].reply({saved:calls[5].args}); await cleared;
assert.equal(ctrl.isWorkbenchDirty(),false); assert.equal(ctx.configWritePending,false);
""")

    def test_model_limit_global_changes_and_invalid_values_never_write(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,calls,toasts} = setup();
const [x] = modelLimitFields('a/x'); x.value='4';
ctx.workbenchDraft.mapping.max_concurrent_runs=2;
ctrl.syncDraftFromDom();
assert.equal(x['aria-invalid'],'true'); assert.match(x.innerHTML,/value="4" selected disabled/);
assert.doesNotMatch(x.innerHTML,/value="3"/);
await ctrl.saveWorkbenchConfig(); assert.match(toasts.at(-1),/a\/x.*全局上限 2/);
assert.equal(ctx.workbenchDraft.limits.model_concurrency_limits['a/x'],4);
ctx.workbenchDraft.mapping.max_concurrent_runs=5;
ctrl.syncDraftFromDom(); assert.equal(x['aria-invalid'],'false');
assert.match(x.innerHTML,/value="4" selected>4/); assert.match(x.innerHTML,/value="5"/);
modelLimitFields();
for (const bad of [0,-1,1.5,NaN,Infinity,true,'2',6]) {
  ctx.workbenchDraft.limits.model_concurrency_limits = {'a/x':bad};
  await ctrl.saveWorkbenchConfig();
  assert.equal(ctx.configWritePending,false); assert.match(toasts.at(-1),/a\/x.*上限/);
}
ctx.workbenchDraft.limits.model_concurrency_limits = Object.fromEntries(Array.from({length:129},(_,i)=>['a/'+i,1]));
await ctrl.saveWorkbenchConfig(); assert.match(toasts.at(-1),/128/); assert.equal(calls.length,0);
""")

    def test_custom_visibility_dirty_and_escaped_prefix_title(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,state} = setup();
const custom = row('a/custom');
ctx.workbenchData.workbench_config.custom_models = [custom];
ctx.workbenchDraft.custom_models = [{...custom,visibility:'list'}];
assert.equal(ctrl.isWorkbenchDirty(),false);
ctx.workbenchDraft.custom_models[0].visibility = 'hide';
assert.equal(ctrl.isWorkbenchDirty(),true);
ctx.workbenchData.workbench_config.custom_models[0].visibility = 'hide';
assert.equal(ctrl.isWorkbenchDirty(),false);
state.open = true;
ctx.workbenchData.models.push(row('vendor"<&/model'));
const panel = api.renderModelManagerPanel(ctx.workbenchData,ctx.workbenchDraft,state,true);
assert.match(panel, /<button[^>]*data-manager-filter="prefix:vendor&quot;&lt;&amp;"[^>]*title="vendor&quot;&lt;&amp;"/);
""")

    def test_filtered_bulk_operations_and_pending_default_protection(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,state,calls} = setup();
state.open = true; state.provider = 'A';
const panel = () => api.renderModelManagerPanel(ctx.workbenchData, ctx.workbenchDraft, state, true);
ctrl.setModelManagerQuery('a/x');
assert.match(panel(), /data-manager-group-action="on" disabled>全开可见 0 项/);
assert.match(panel(), /data-manager-group-action="off">全关可见 1 项/);
nodes.set('manager-search-input',{defaultValue:'a/x'});
ctrl.setModelManagerQuery(''); // Debounce has not repainted hidden rows yet.
const off = ctrl.toggleManagerGroup('a',false); await flush();
nodes.delete('manager-search-input'); ctrl.setModelManagerQuery('a/x');
assert.deepEqual(calls[0].args.hide,['a/x']);
assert.match(panel(), /data-manager-group-action="on" disabled>全开可见 0 项/);
calls[0].reply({ok:true,workbench:data()}); await off;
ctrl.setModelManagerFilter('off'); ctrl.setModelManagerQuery('');
assert.match(panel(), /data-manager-group-action="on">全开可见 1 项/);
await ctrl.toggleManagerGroup('a',false); assert.equal(calls.length,1);
const on = ctrl.toggleManagerGroup('a',true); await flush();
assert.deepEqual(calls[1].args.unhide,['a/y']);
calls[1].reply({ok:true,workbench:data()}); await on;
ctrl.setModelManagerFilter('prefix:b'); await ctrl.toggleManagerGroup('a',false);
assert.equal(calls.length,2);
ctrl.setModelManagerFilter('all'); ctrl.setModelManagerQuery('default');
assert.match(panel(), /data-manager-group-action="off" disabled>全关可见 0 项/);
""")

    def test_switch_provider_while_loading_or_discarding(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,calls,state} = setup();
const preview = provider => ({ok:true,provider,catalog_writable:true,remote_count:1,
  endpoint:'https://'+provider+'.example/v1/models',remote_models:[row(provider+'/new')]});
ctrl.openModelManager(); ctrl.closeModelManager();
ctx.workbenchDraft.defaults.provider='B'; ctrl.openModelManager();
assert.deepEqual(calls.map(c => c.args.provider),['A','B']);
calls[0].reply(preview('A')); await flush();
assert.equal(state.preview,null); assert.equal(state.loading,true);
calls[1].reply(preview('B')); await flush();
assert.equal(state.preview.provider,'B'); assert.equal(state.loading,false);
ctx.workbenchDraft = data().workbench_config;
const panel = () => api.renderModelManagerPanel(ctx.workbenchData,ctx.workbenchDraft,state,true);
assert.doesNotMatch(panel(), /网关已同步|b.example|B.new/);
assert.equal(api.managerCatalogWritable(ctx.workbenchData,state,ctx.workbenchDraft),false);
nodes.set('cfg-def-model',{value:'a/default'}); nodes.set('cfg-def-provider',{value:'B'});
ctrl.syncModelManagerProvider('A');
assert.equal(calls[2].args.provider,'A');
calls[2].reply(preview('B')); await flush();
assert.equal(state.preview,null); assert.match(state.error,/Provider/);
""")

    def test_manager_and_global_writes_are_mutually_exclusive(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,calls,state} = setup();
const toggle = () => ctrl.toggleConfigFlag('enabled',false,'toggle_codex_enabled',['yes','no']);
ctx.workbenchDraft.presets.unsaved = {label:'draft'};
const first=ctrl.toggleModelEnabled('a/x',false);
const second=ctrl.toggleModelEnabled('a/z',false);
await toggle(); await ctrl.saveWorkbenchConfig(); await flush();
assert.equal(ctx.configWritePending,true);
assert.deepEqual(calls.map(c=>c.name),['apply_catalog_sync']);
const next=data(); next.workbench_config.excluded_models.push('a/x');
next.workbench_config.custom_models = [row('a/custom')];
calls[0].reply({ok:true,workbench:next}); await first; await flush();
assert.equal(ctx.workbenchDraft.presets.unsaved.label,'draft');
assert.deepEqual(ctx.workbenchDraft.excluded_models,['a/y','a/x']);
assert.equal(ctx.workbenchDraft.custom_models[0].slug,'a/custom');
await toggle(); assert.equal(calls.length,2); assert.equal(ctx.configWritePending,true);
calls[1].reject(new Error('rejected')); await second;
assert.equal(ctx.configWritePending,false); assert.equal(state.pendingSlugs.size,0);
const flag=toggle(); assert.equal(ctx.codexEnabled,false);
await ctrl.toggleModelEnabled('a/z',false); assert.equal(calls.length,3);
calls[2].reply({enabled:false}); await flag; assert.equal(ctx.codexEnabled,false);
const saved=ctrl.saveWorkbenchConfig(); await ctrl.toggleModelEnabled('a/z',false);
assert.equal(calls.length,4); assert.equal(calls[3].name,'save_workbench_config');
calls[3].reply({...next,saved:next.workbench_config,enabled:false}); await saved;
assert.equal(ctx.configWritePending,false); assert.equal(ctx.codexEnabled,false);
""")

    def test_stale_read_is_requeued_once_after_write(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,calls} = setup();
const load = ctrl.refreshWorkbenchConfig(); await flush();
const flag = ctrl.toggleConfigFlag('enabled',false,'toggle_codex_enabled',['yes','no']);
calls[0].reply(data()); await load; await flush();
assert.equal(ctx.codexEnabled,false); assert.equal(calls.length,2);
await ctrl.refreshWorkbenchConfig(true); assert.equal(calls.length,2);
calls[1].reply({enabled:false}); await flag; await flush();
assert.equal(calls.length,3); assert.equal(calls[2].name,'get_workbench_config');
calls[2].reply({...data(),enabled:false,retention_hours:120}); await flush();
assert.equal(ctx.retentionHours,120); assert.equal(ctx.codexEnabled,false);
assert.equal(calls.length,3);
""")

    def test_workbench_revisions_for_load_save_and_catalog(self) -> None:
        self.run_js(r"""
for (const operation of ['load','save','catalog']) {
  const {ctx,ctrl,calls} = setup();
  const snapshot = operation==='load' ? ctrl.loadWorkbenchConfig() : operation==='save'
    ? ctrl.saveWorkbenchConfig() : ctrl.toggleModelEnabled('a/x',false);
  await flush();
  const oauth = ctrl.handlePrivateOAuthAction('get_private_oauth_status');
  const probe = ctrl.probeModel(ctx.workbenchData.models[1]);
  calls[1].reply({private_oauth:{state:'running'}});
  calls[2].reply({fingerprint:'a/x',status:'failed',checked_at:10});
  ctrl.acceptCliInstall({status:'completed',doctor:{checks:{},ok:true}});
  await Promise.all([oauth,probe]);
  const stale=data(); stale.retention_hours=72;
  stale.models[2].probe = {fingerprint:'changed',status:'untested',checked_at:null};
  calls[0].reply(operation==='load' ? stale : operation==='save'
    ? {...stale,saved:stale.workbench_config} : {ok:true,workbench:stale});
  await snapshot;
  assert.equal(ctx.retentionHours,72,operation);
  assert.equal(ctx.cliInstall.status,'completed',operation);
  assert.equal(ctx.workbenchData.cli_install.status,'completed',operation);
  assert.equal(ctx.workbenchData.doctor.ok,true,operation);
  assert.equal(ctx.workbenchData.private_oauth.state,'running',operation);
  assert.equal(ctx.workbenchData.models[1].probe.status,'failed',operation);
  assert.equal(ctx.workbenchData.models[2].probe.fingerprint,'changed',operation);
}
const {ctx,ctrl,calls} = setup();
const load = ctrl.refreshWorkbenchConfig(); await flush();
const doctor = ctrl.runDoctorCheck(); calls[1].reply({checks:{},ok:true}); await flush();
calls[0].reply(data()); await load; await flush();
assert.equal(ctx.workbenchData.doctor.ok,true);
assert.equal(calls[2].name,'get_workbench_config');
calls[2].reply({...data(),doctor:{checks:{},ok:true}}); await doctor;
""")

    def test_mcp_hides_private_actions_and_returns_explicit_refusal(self) -> None:
        self.run_js(r"""
const {ctx,ctrl,calls,state} = setup(false);
ctx.workbenchData.private_eligible = false;
state.open = true;
const render = sidecar => api.renderModelsView({isSidecarSurface:sidecar,data:ctx.workbenchData,
  draft:ctx.workbenchDraft,searchQuery:'',modelManager:state,update:{},excludeOrchestratorModels:true});
assert.match(render(true),/id="manage-models-btn"/);
assert.match(render(true),/data-private-oauth-action/);
assert.match(render(false),/打开 Sidecar 工作台/);
assert.doesNotMatch(render(false),/manage-models-btn|data-hide-model|data-private-oauth-action|data-open-model-manager|model-manager-panel/);
ctrl.openModelManager(); await ctrl.syncProviderModels(); await ctrl.toggleModelEnabled('a/x',false);
await ctrl.handlePrivateOAuthAction('start_private_oauth_login'); assert.equal(calls.length,0);
const app = {callServerTool:request => {calls.push(request.name); return ok({});}};
const transport = api.createWorkbenchTransport({isSidecarSurface:false,app});
for (const name of ['steer_run','force_stop_broker','apply_catalog_sync','sync_provider_models','restart_sidecar',
                    'start_private_oauth_login','get_private_oauth_status','cancel_private_oauth_login','logout_private_oauth']) {
  const response = await transport.callTool(name,{});
  assert.equal(response.isError,true);
  assert.equal(response.structuredContent.reason_code,'sidecar_required');
  assert.match(api.extractToolErrorMessage(response,''), /打开 Sidecar 工作台/);
  assert.doesNotMatch(response.structuredContent.error, /网络|投递未知/);
}
await transport.callTool('cancel_run',{}); assert.deepEqual(calls,['cancel_run']);
""")

    def test_update_notice_uses_running_disk_and_remote_builds(self) -> None:
        self.run_js(r"""
const {ctx} = setup();
const update = api.createUpdaterController(ctx);
ctx.updateCheck = {ok:true,can_self_update:true,channel:'release',current_version:'1.5.0',
  remote_version:'1.6.0',update_available:true,is_dismissed:false};
ctx.updateStatus = {status:'completed',can_self_update:true,server_version:'1.5.0',disk_version:'1.5.0',
  current_version:'1.5.0',target_version:'v1.5.0',restart_required:true};
const card = () => api.renderUpdateCard(update.getUpdateViewState());
const reason = () => api.updateBlockReason(update.getUpdateViewState());
assert.equal(update.hasUpdateNotice(),true); assert.equal(reason(),null);
assert.match(card(), /发现新版 v1.6.0/); assert.match(card(), /id="start-update-btn">/);
assert.doesNotMatch(card(), /刷新 agy-codex/);
ctx.updateCheck.remote_version='1.5.0';
assert.equal(update.hasUpdateNotice(),false);
const a='a'.repeat(40), b='b'.repeat(40), c='c'.repeat(40);
Object.assign(ctx.updateCheck,{channel:'main',current_commit:b,remote_commit:c});
Object.assign(ctx.updateStatus,{target_commit:b,server_commit:b,disk_commit:b,current_commit:b});
assert.equal(update.hasUpdateNotice(),true); assert.equal(reason(),null);
assert.match(card(), /发现新版 v1.5.0 \/ cccccccc/);
ctx.updateStatus.server_commit=a;
assert.equal(update.hasUpdateNotice(),true); assert.match(reason(), /刷新 MCP/);
assert.match(card(), /id="start-update-btn" disabled/);
ctx.updateCheck.remote_commit=b;
assert.equal(update.hasUpdateNotice(),false); assert.match(card(), /已安装，待重载/);
ctx.updateStatus.server_commit=b;
ctx.updateCheck.remote_commit=c;
const banner={innerHTML:'',querySelectorAll:()=>[],querySelector:()=>null};
nodes.set('panel-update-region',banner);
update.renderUpdateUi();
assert.match(banner.innerHTML,/发现新版本/);
assert.equal(ctx.slotHtmlCache.get('update'),banner.innerHTML);
ctx.updateCheck.is_dismissed=true; update.renderUpdateUi();
assert.equal(ctx.slotHtmlCache.get('update'),''); assert.equal(banner.innerHTML,'');
ctx.updateCheck.is_dismissed=false; ctx.updateStatus.can_self_update=false;
assert.match(reason(),/不支持在线更新/);
""")
