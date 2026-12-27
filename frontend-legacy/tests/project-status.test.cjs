const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
test('project failure is visible independently of the connection badge and disappears on resume',()=>{
  const ctx={window:{},I18N:{t:x=>x}};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../src/components/ProjectHome.js'),'utf8')+';globalThis.view=ProjectHome;',ctx);
  const v=ctx.view;v.runId='rc-fixture';v.project={status:'failed',current_stage:9,reason:"name '_pm' is not defined <img>"};
  const failed=v._headHtml();assert.match(failed,/任务已停止/);assert.match(failed,/role="alert"/);assert.match(failed,/_pm/);assert.ok(!failed.includes('<img>'));
  v.project.status='running';assert.ok(!v._headHtml().includes('任务已停止'));
});
test('manifests separate remote submissions from registered files and sample counts',()=>{
  const ctx={window:{},I18N:{t:x=>x}};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../src/components/ProjectHome.js'),'utf8')+';globalThis.view=ProjectHome;',ctx);
  const v=ctx.view;
  assert.equal(v._dataProgressHtml(null),'');
  assert.equal(v._dataProgressHtml({registered_files:'<bad>'}),'');
  const live=v._dataProgressHtml({acquiring:true,registered_files:15,registered_bytes:480000000,
    providers:{source:{submitted_jobs:25,registered_products:3}}});
  assert.match(live,/远端已接单 25 项/);
  assert.match(live,/本地已登记 3 个产品/);
  assert.match(live,/原始文件 15 个/);
  assert.match(live,/480.0 MB/);
  assert.match(live,/不能作为有效样本数/);
  const files=v._dataProgressHtml({registered_files:1,registered_bytes:100,prepared_files:4});
  assert.doesNotMatch(files,/接单|个产品/);
  assert.match(files,/准备文件 4 个/);
});

function projectContext() {
  const sidebar={};
  const ctx={window:{addEventListener(){}},I18N:{t:x=>x},confirm:()=>true,alert:()=>{},
    document:{addEventListener(){},getElementById:id=>id==='sidebar-projects'?sidebar:null}};
  for(const source of ['services/api.js','components/IdeationView.js','components/ProjectHome.js','app.js']){
    vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../src',source),'utf8'),ctx);
  }
  vm.runInNewContext('globalThis.view=ProjectHome;globalThis.api=API;globalThis.App=window.App;',ctx);
  return {...ctx,sidebar};
}

test('abort keeps the selected project across the asynchronous gate lookup',async()=>{
  for (const waiting of [true,false]) {
    const {view,api}=projectContext(),calls=[];
    view.runId='rc-selected';
    api.hitlRunWaiting=async id=>{
      assert.equal(id,'rc-selected');
      view.runId='rc-other';
      return {waiting};
    };
    api.post=async (url,body)=>calls.push({url,body});
    await view.abortRun();
    assert.equal(calls.length,1);
    if(waiting) {
      assert.equal(calls[0].url,'/runs/rc-selected/hitl/respond');
      assert.equal(calls[0].body.action,'abort');
    } else assert.equal(calls[0].url,'/pipeline/stop?run_id=rc-selected');
  }
});

test('last stage without a terminal state never implies completion in the heading or sidebar',()=>{
  const {view,App,sidebar}=projectContext();
  view.runId='rc-selected';
  for(const status of ['unknown','no_checkpoint','failed','blocked','interrupted']){
    view.project={id:view.runId,status,current_stage:23};
    App.projects=[view.project];
    App._renderSidebar();
    assert.doesNotMatch(sidebar.innerHTML + view._headHtml(),/proj-badge done|● Done|稿件已核验/);
  }
  for(const [state,expected] of [['running','正在核验交付'],['verification_failed','交付核验未通过'],['completed','稿件已核验']]){
    view.project={id:view.runId,status:state,current_stage:23,campaign:{state,project_state:'completed'}};
    App.projects=[view.project];
    App._renderSidebar();
    assert.ok(sidebar.innerHTML.includes(expected));
    assert.ok(view._headHtml().includes(expected));
  }
});

test('stage ten displays the current merge count and never treats merging as success',()=>{
  const {view}=projectContext();
  view.runId='rc-progress';
  const campaign={state:'running',project_state:'running',current_stage:10};
  view.project={id:view.runId,status:'running',current_stage:10,campaign};
  for (const [phase,merged,label] of [['methods',1,'实现与审查方法'],['integration',2,'集成实验程序'],
    ['validation',2,'整体验收中'],['repair',1,'按审查意见返修'],['failure',1,'实现未通过']]) {
    campaign.implementation={phase,methods:2,merged};
    const html=view._headHtml();
    assert.ok(html.includes(label) && html.includes(`已合并 ${merged}/2 项方法`));
    assert.doesNotMatch(html,/稿件已核验|验收通过/);
  }
  campaign.implementation={phase:'repair',methods:2,merged:3};
  assert.doesNotMatch(view._headHtml(),/已合并/);
  campaign.implementation={phase:'repair',methods:2,merged:1};
  campaign.current_stage=12;
  assert.doesNotMatch(view._headHtml(),/已合并/);
});
