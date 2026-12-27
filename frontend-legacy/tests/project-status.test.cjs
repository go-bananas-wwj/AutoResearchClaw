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
