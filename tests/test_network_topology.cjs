// Offline UI regression. Run with Node, Playwright and Edge: node --test tests/test_network_topology.cjs
const { test } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require("playwright");

test("withdrawal clears both planes and queued signals without erasing history", async t => {
  const browser = await chromium.launch({channel: "msedge"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", err => errors.push(err.message));
  const web = path.resolve(__dirname, "../agent/services/cluster_dashboard/web");
  const stamp = offset => new Date(Date.now() + offset).toISOString();
  const at = stamp(-3000);
  const node = (id, slot = "") => ({id, label:id, icon:"box", details:{}, subtitle:"", slot});
  const link = (source, target, kind = "reference") =>
    ({source, target, kind, at, label:kind, evidence:"fixture"});
  const base = {nodes:[node("gateway"),node("sensor","sensor")],edges:[link("sensor","gateway")]};
  const hops = ["split","scrub","store","index"];
  const edges = hops.slice(1).map((id,i) => ({...link(hops[i],id,"observed"),slot:"sensor",service:"archive"}));
  const user = {nodes:[...base.nodes,...hops.map(id => node(id,"sensor"))],edges:[...base.edges,...edges]};
  const control = {nodes:[node("a"),node("b"),node("c")],edges:[link("a","b"),link("b","c")]};
  const event = (e, i, plane) => ({...e, id:plane+i, plane, title:"event", category:"test",seenAt:at});
  const signals = Array.from({length:4}, (_,i) => event({...control.edges[i%2],kind:"observed"},i,"control"));
  const events = [...signals,...edges.map((e,i) => event(e,i,"user"))];
  const running = {at,observedAt:at,user,control,events};
  const withdrawn = {plane:"control",kind:"withdrawn",id:"reset",at:stamp(-2000),seenAt:stamp(-2000)};
  const idle = {...running, user:base, events:[withdrawn,...events]};
  let current = running;
  await page.route("**/*", route => {
    const file = new URL(route.request().url()).pathname.slice(1) || "index.html";
    if (["index.html","app.js","style.css"].includes(file)) return route.fulfill({path:path.join(web,file)});
    if (file === "api/state") return route.fulfill({json:{source:"local",data:{observedAt:at,pods:[],errors:{}}}});
    if (file === "api/network/current") return route.fulfill({json:{frame:current}});
    if (file === "api/network/history") return route.fulfill({json:{entries:[
      {id:"previous",at,label:"archive",matches:events.map(e => e.id)}
    ]}});
    if (file === "api/network/previous") return route.fulfill({json:{frame:{...running,replay:true}}});
    return route.fulfill({status:204});
  });
  const refresh = async () => {
    await page.waitForFunction(() => !net.busy);
    await page.evaluate(() => netPoll());
  };
  const clear = async () => {
    assert.equal(await page.locator(".tone-lit,.net-pulse,.trace-signal,.trace-logical,.trace-observed").count(),0);
    assert.equal(await page.evaluate(() => net.queue.length),0);
  };
  await page.goto("http://dashboard.test/#topology");
  await page.waitForSelector(".net-state.live");
  assert.match(await page.innerText("#net-warning"),/旧版本/);
  assert.equal(await page.locator(".tone-lit").count(),4);
  current = idle;
  await refresh();
  await clear();
  assert.equal(await page.getByRole("button",{name:"查看转发快照"}).count(),0);
  await page.click('#net-list [data-event="user0"] strong');
  await page.waitForSelector(".net-history .tone-lit");
  assert.equal(await page.innerText("#net-position"),"1 / 1");
  assert.equal(await page.locator(".tone-lit").count(),4);
  await page.click("#net-now");
  await page.waitForSelector(".net-state.live");
  await clear();

  await page.click("[data-topology=control]");
  await refresh();
  await clear();
  assert.equal(await page.getByRole("button",{name:"回看信令"}).count(),0);
  await page.click("#net-sequence");
  await page.waitForSelector(".net-history .net-pulse");
  assert.equal(await page.innerText("#net-sequence"),"停止回看");
  await page.click("#net-sequence");
  await clear();
  await page.selectOption("#net-filter","sensor");
  await page.click("#trace-clear");
  assert.equal(await page.inputValue("#net-filter"),"");
  const next = signals.map(e => ({...e,id:"next"+e.id,at:stamp(-500),seenAt:stamp(-400)}));
  current = {...idle, events:[...next,...idle.events]};
  await refresh();
  assert.ok(await page.evaluate(() => net.queue.length > 0));
  const reset = {...withdrawn,id:"reset2",at:stamp(-200),seenAt:stamp(-200)};
  const late = {...next[0],id:"delayed",seenAt:stamp(0)};
  current = {...idle, events:[reset,late,...current.events]};
  await refresh();
  await clear();
  await page.waitForTimeout(1300); // One animation tick must not revive the old group.
  await clear();
  assert.deepEqual(errors,[]);
});

test("live orchestration follows navigation and switching planes preserves unseen events", async t => {
  const browser = await chromium.launch({channel:"msedge"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport:{width:1366,height:800}});
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", err => errors.push(err.message));
  const web = path.resolve(__dirname,"../agent/services/cluster_dashboard/web");
  const now = () => new Date().toISOString();
  const at = now();
  const node = id => ({id,label:id,icon:"box",details:{},subtitle:""});
  const edge = (source,target,kind) => ({source,target,label:kind,kind,at,evidence:"fixture"});
  const frame = {observedAt:at, events:[],
    user:{nodes:["in","process","out"].map(node),edges:[edge("in","process","planned"),edge("process","out","planned")]},
    control:{nodes:["a","b","c"].map(node),edges:[edge("a","b","reference"),edge("b","c","reference")]}};
  const stages = ["decision","validate","dispatch","container","policy","effective"]
    .map((id,i)=>({id,index:i+1,title:id,status:i===3?"running":i<3?"done":"idle",details:[]}));
  const job = {id:"abc123456789",mode:"live",status:"running",stages,createdAt:at,messages:["test"]};
  let starts = 0;
  await page.route("**/*", route => {
    const file = new URL(route.request().url()).pathname.slice(1) || "index.html";
    if (["index.html","app.js","agent.js","style.css","agent.css"].includes(file))
      return route.fulfill({path:path.join(web,file)});
    if (file === "api/state") return route.fulfill({json:{source:"local",data:{observedAt:at,pods:[],errors:{}}}});
    if (file === "api/agent/state") return route.fulfill({json:{enabled:true,turns:[]}});
    if (file === "api/agent/run") starts++;
    if (file === "api/agent/run" || file === "api/agent/jobs/"+job.id) return route.fulfill({json:job});
    if (file === "api/network/current") return route.fulfill({json:{frame:{...frame,at:now()}}});
    return route.fulfill({status:204});
  });
  await page.goto("http://dashboard.test/#agent");
  for (const selector of [".cf-stage-name",".agent-stage-title"]) {
    const labels = (await page.locator(selector).allTextContents()).slice(2,5).map(s=>s.trim());
    assert.deepEqual(labels,["③ 提交服务链容器调度","④ 等待服务链容器就绪","⑤ 配置服务链具体参数"]);
  }
  await page.click("#agent-run-btn");
  await page.click("[data-view=topology]");
  await page.waitForSelector("#net-progress:not([hidden])");
  assert.match(await page.innerText("#net-progress"),/等待服务链容器就绪/);
  await page.waitForSelector(".tone-planned");
  assert.equal(await page.locator(".tone-planned").count(),2);
  assert.equal(await page.locator(".tone-lit").count(),0);
  stages[3].status="done";
  stages[4].status="running";
  frame.events=frame.control.edges.map((e,i)=>({...e,id:"signal"+i,at:now(),seenAt:now(),
    kind:"observed",title:"signal",category:"log",plane:"control"}));
  await page.waitForSelector("[data-topology=control] .net-notice:not([hidden])");
  await page.waitForFunction(()=>document.querySelector("#net-progress").textContent.includes("配置服务链具体参数"));
  await page.click("[data-topology=control]");
  await page.waitForSelector(".net-pulse");
  const first = await page.locator(".net-row.selected").getAttribute("data-event");
  await page.click("[data-topology=user]");
  await page.click("[data-topology=control]");
  await page.waitForSelector(".net-pulse");
  assert.notEqual(await page.locator(".net-row.selected").getAttribute("data-event"),first);
  job.status="completed";
  job.passed=true;
  await page.waitForSelector("#net-result:not([hidden])");
  assert.equal(await page.locator("#agent-finish-dialog[open]").count(),0);
  await page.click("#net-result");
  await page.waitForSelector("#agent-finish-dialog[open]");
  assert.equal(starts,1);
  assert.deepEqual(errors,[]);
});

test("job selection isolates both planes and pins snapshots while live capture advances", async t => {
  const browser = await chromium.launch({channel:"msedge"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", err => errors.push(err.message));
  const web = path.resolve(__dirname,"../agent/services/cluster_dashboard/web");
  const origin = Date.now();
  const stamp = offset => new Date(origin + offset).toISOString();
  const a = {id:"aaaaaa123456",startedAt:stamp(-7000),finishedAt:stamp(-6000),status:"completed"};
  const b = {id:"bbbbbb123456",startedAt:stamp(-4000),status:"running"};
  const c = {id:"cccccc123456",startedAt:stamp(-1000),status:"running"};
  const nodes = ["a","b","c"].map(id => ({id,label:id,icon:"box",subtitle:"",details:{}}));
  const edge = {source:"a",target:"b",kind:"reference",label:"ref",evidence:"test"};
  const control = {nodes,edges:[edge,{...edge,target:"c"}]};
  const evt = (id,at,extra) => ({...edge,id,title:id,category:"log",plane:"control",at,seenAt:at,kind:"observed",...extra});
  const old = evt("old",stamp(-6500),{jobId:a.id,plane:"user"});
  const fresh = evt("new",stamp(-3000),{jobId:b.id,plane:"user",target:"c"});
  const signals = [evt("signal",stamp(-2500),{duringJobId:b.id,target:"c"}),
    evt("unknown",stamp(-2600)),evt("previous",old.at,{duringJobId:a.id})];
  const frame = (job,at,events,edges) => ({at,observedAt:at,job,snapshotJobs:[job],events,
    activity:job.status==="running"?job:null,user:{nodes,edges},control});
  const files = {
    previous:frame(a,a.finishedAt,[old,signals[2]],[old]),
    start:frame(b,b.startedAt,[old,signals[2]],[old]),
    latest:frame(b,stamp(-2000),[fresh,old,...signals],[fresh,old]),
  };
  let current = files.latest;
  await page.route("**/*", route => {
    const file = new URL(route.request().url()).pathname.slice(1) || "index.html";
    if (["index.html","app.js","style.css"].includes(file)) return route.fulfill({path:path.join(web,file)});
    if (file === "api/state") return route.fulfill({json:{source:"local",data:{observedAt:stamp(0),pods:[],errors:{}}}});
    if (file === "api/network/current") return route.fulfill({json:{frame:current}});
    if (file === "api/network/history") return route.fulfill({json:{entries:
      Object.entries(files).reverse().map(([id,f])=>({id,at:f.at,jobs:f.snapshotJobs,label:id,matches:[]}))}});
    const saved = files[file.split("/").pop()];
    if (saved) return route.fulfill({json:{frame:{...saved,replay:true}}});
    return route.fulfill({status:204});
  });
  const ids = () => page.locator(".net-row").evaluateAll(rows=>rows.map(r=>r.dataset.event));
  await page.goto("http://dashboard.test/#topology");
  await page.waitForSelector(".net-state.live");
  assert.equal(await page.inputValue("#net-job"),b.id);
  assert.deepEqual(await ids(),["new"]);
  assert.equal(await page.locator(".tone-lit").count(),2);
  await page.click("[data-topology=control]");
  assert.deepEqual(await ids(),["signal"]);
  assert.equal(await page.innerText(".net-scope"),"同期观测");
  assert.equal(await page.locator(".trace-signal,.trace-observed").count(),1);
  assert.equal(await page.locator("#net-history").count(),0);
  assert.equal(await page.isVisible("#net-now"),false);
  await page.selectOption("#net-job",{label:"查看快照"});
  await page.waitForSelector("#net-playback:not(.hidden)");
  assert.equal(await page.innerText("#net-position"),"2 / 2");
  await page.selectOption("#net-frames","0");
  await page.waitForFunction(()=>net.index === 0);
  assert.deepEqual(await ids(),[]);
  await page.click("[data-topology=user]");
  assert.equal(await page.locator(".tone-lit").count(),0);
  files.extra = frame(b,stamp(-1500),[fresh,old,...signals],[fresh,old]);
  await page.selectOption("#net-job",{label:"更新快照"});
  await page.waitForFunction(()=>net.index === 2);
  assert.equal(await page.innerText("#net-position"),"3 / 3");
  current = files.next = frame(c,stamp(0),[fresh,old,...signals],[]);
  await page.evaluate(detail=>document.dispatchEvent(new CustomEvent("network-jobs",{detail})),[a,b,c]);
  assert.equal(await page.inputValue("#net-job"),b.id);
  assert.deepEqual(await ids(),["new"]);
  await page.click("#net-now");
  await page.waitForSelector(".net-state.live");
  assert.equal(await page.inputValue("#net-job"),c.id);
  assert.deepEqual(await ids(),[]);
  await page.selectOption("#net-job",a.id);
  await page.waitForSelector(".net-state.history");
  assert.equal(await page.innerText("#net-position"),"1 / 1");
  assert.deepEqual(await ids(),["old"]);
  await page.selectOption("#net-job","*");
  await page.waitForSelector(".net-state.live");
  assert.deepEqual(await ids(),["new","old"]);
  await page.click("[data-topology=control]");
  assert.deepEqual(await ids(),["signal","unknown","previous"]);
  await page.selectOption("#net-job",c.id);
  assert.deepEqual(await ids(),[]);
  assert.equal(await page.locator(".net-pulse,.trace-signal").count(),0);
  await page.selectOption("#net-job","*");
  await page.selectOption("#net-job",{label:"查看快照"});
  await page.waitForSelector(".net-state.history");
  assert.equal(await page.innerText("#net-position"),"5 / 5");
  await page.click("#net-now");
  await page.waitForSelector(".net-state.live");
  assert.equal(await page.inputValue("#net-job"),c.id);
  assert.deepEqual(errors,[]);
});

test("stage records are separate from network evidence and queries never draw protocol links", async t => {
  const browser = await chromium.launch({channel:"msedge"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", err => errors.push(err.message));
  const web = path.resolve(__dirname,"../agent/services/cluster_dashboard/web");
  const at = new Date().toISOString();
  const stages = ["decision","validate","dispatch","container","policy","effective"]
    .map(id=>({id,status:"done",elapsedMs:0.12}));
  const job = {id:"123456abc123",startedAt:at,finishedAt:at,status:"completed",stages};
  const earlier = {...job,status:"running",finishedAt:null,stages:[{id:"decision",status:"running"}]};
  const nodes = ["PCF","SMF"].map(id=>({id,label:id,icon:"box",details:{},subtitle:""}));
  const graph = {nodes,edges:[{source:"PCF",target:"SMF",kind:"reference",label:"N7",evidence:"fixture"}]};
  const query = {plane:"control",category:"查询",target:"SMF",title:"会话查询",kind:"query",httpStatus:200,
    at,seenAt:at,duringJobId:job.id,evidence:"test"};
  const events = [{...query,id:"q1"},{...query,id:"q2"},
    {...query,id:"q3",httpStatus:404,kind:"error",title:"未找到（HTTP 404）"},
    {...query,id:"q4",duringJobId:"other"},
    {id:"step",jobId:job.id,plane:"user",category:"编排",title:"legacy stage",at,kind:"planned"},
    {id:"gateway",jobId:job.id,plane:"user",category:"网关",title:"引导网关就绪",at,kind:"ready",evidence:"test"}];
  const frame = {at,observedAt:at,user:graph,control:graph,events,job,snapshotJobs:[job]};
  await page.route("**/*",route=>{
    const file = new URL(route.request().url()).pathname.slice(1) || "index.html";
    if (["index.html","app.js","style.css"].includes(file)) return route.fulfill({path:path.join(web,file)});
    if (file === "api/state") return route.fulfill({json:{source:"local",data:{observedAt:at,pods:[],errors:{},nodes:[],services:[]}}});
    if (file === "api/network/current") return route.fulfill({json:{frame}});
    if (file === "api/network/history") return route.fulfill({json:{entries:[{id:"early",at,label:"start",jobs:[earlier]}]}});
    if (file === "api/network/early") return route.fulfill({json:{frame:{...frame,events:[],job:earlier,replay:true}}});
    return route.fulfill({status:204});
  });
  await page.goto("http://dashboard.test/#topology");
  await page.waitForSelector(".net-state.live");
  assert.equal(await page.isVisible("#net-warning"),false);
  assert.match(await page.innerText("#net-progress"),/6\/6/);
  await page.click("#net-progress");
  await page.waitForSelector("#drawer-content .detail-list");
  assert.match(await page.innerText("#drawer-content"),/0\.12 ms/);
  assert.match(await page.innerText("#drawer-content"),/核验配置生效/);
  await page.click("#close-drawer");
  assert.equal(await page.locator(".net-row").count(),1);
  assert.match(await page.innerText("#trace-summary"),/没有转发回执/);
  await page.click("[data-topology=control]");
  assert.equal(await page.locator(".net-row").count(),2);
  assert.equal(await page.innerText("#net-count"),"3 条 · 2 组");
  assert.match(await page.innerText("#net-list"),/× 2/);
  assert.match(await page.innerText("#net-list"),/404/);
  assert.equal(await page.locator(".tone-query").count(),1);
  assert.equal(await page.locator(".trace-signal,.trace-observed,.tone-lit,.net-pulse").count(),0);
  await page.click('[data-event="q1"] strong');
  await page.waitForSelector("#drawer-content .detail-list");
  assert.match(await page.innerText("#drawer-content"),/查询次数/);
  await page.click("#close-drawer");
  await page.selectOption("#net-job","snapshots");
  await page.waitForSelector(".net-state.history");
  await page.click("#net-progress");
  await page.waitForSelector("#drawer-content .detail-list");
  assert.doesNotMatch(await page.innerText("#drawer-content"),/核验配置生效/);
  assert.match(await page.innerText("#drawer-content"),/执行中/);
  assert.deepEqual(errors,[]);
});

test("user service lanes distinguish plans, shared Pods, isolated receipts, retention and reset", async t => {
  const browser = await chromium.launch({channel:"msedge"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport:{width:1366,height:890}});
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", err => errors.push(err.message));
  const web = path.resolve(__dirname,"../agent/services/cluster_dashboard/web");
  const stamp = ms => new Date(Date.now()+ms).toISOString();
  const at = stamp(-1000);
  const slot = "UE37";
  const job = {id:"123abc123abc",startedAt:stamp(-6000),finishedAt:at,status:"completed",retentionState:"pending_choice"};
  const node = (id,extra={}) => ({id,label:id,icon:"box",subtitle:"",details:{},...extra});
  const link = (source,target,extra={}) => ({source,target,kind:"reference",label:"N6",evidence:"fixture",...extra});
  const base = {nodes:[node(slot,{slot,icon:"phone"}),node("gNB",{icon:"radio"}),node("UPF",{icon:"route"}),node("DN",{icon:"cloud"})],
    edges:[link(slot,"gNB",{slot,label:"接入"}),link("gNB","UPF",{label:"N3"}),link("UPF","DN")]};
  const chain = (service,serviceLabel,names,kind="planned",time=at) => {
    const fields = {slot,service,jobId:job.id};
    const nodes = names.map((label,i) => node(service+i,{...fields,label,serviceLabel,functionId:label,
      ready:true,pod:i?service+i:"shared",details:{"功能位置":i?"edge":"core"}}));
    const edges = nodes.map((n,i) => link(i ? nodes[i-1].id : "UPF",n.id,{...fields,kind:i?kind:kind==="planned"?kind:"reference",at:time}));
    return {nodes,edges};
  };
  const docs = (kind,time) => chain("docs","文档归档",["脱敏","签名"],kind,time);
  const metrics = chain("metrics","遥测分析",["脱敏","压缩","存储"]);
  const frame = (...paths) => ({at,observedAt:at,job,snapshotJobs:[job],control:base,events:[],
    user:{chainVersion:1,nodes:[base,...paths].flatMap(c=>c.nodes),edges:[base,...paths].flatMap(c=>c.edges)}});
  let current = frame(docs(),metrics);
  const running = {...job,status:"running",finishedAt:null,retentionState:"running"};
  const archived = {...frame(docs(),metrics),at:stamp(-3500),job:running};
  delete archived.user.chainVersion;
  await page.route("**/*",route=>{
    const file = new URL(route.request().url()).pathname.slice(1) || "index.html";
    if (["index.html","app.js","style.css"].includes(file)) return route.fulfill({path:path.join(web,file)});
    if (file === "api/state") return route.fulfill({json:{source:"local",data:{observedAt:at,pods:[],errors:{}}}});
    if (file === "api/network/current") return route.fulfill({json:{frame:current}});
    if (file === "api/network/history") return route.fulfill({json:{entries:[
      {id:"other",at:stamp(-2000),jobs:[{...running,id:"unrelated"}]},
      {id:"earlier",at:archived.at,jobs:[running],matches:[]}
    ]}});
    if (file === "api/network/earlier") return route.fulfill({json:{frame:archived}});
    return route.fulfill({status:204});
  });
  const refresh = async () => {
    await page.waitForFunction(()=>!net.busy);
    await page.evaluate(()=>netPoll());
  };
  const count = selector => page.locator(selector).count();
  await page.goto("http://dashboard.test/#topology");
  await page.waitForSelector(".chain-lane");
  assert.equal(await count(".chain-lane.planned"),2);
  assert.equal(await count(".net-caption:text('共享')"),2);
  assert.equal(await count(".tone-ready"),5);
  assert.equal(await count(".tone-lit,.net-pulse"),0);
  await page.selectOption("#net-filter",slot+"/docs");
  assert.deepEqual(await page.locator(".chain-title").allTextContents(),["UE37 · 文档归档"]);
  assert.equal(await count(".net-card"),6);
  await page.selectOption("#net-filter","");
  current = frame(docs("configured"),metrics);
  await refresh();
  assert.equal(await count(".chain-lane.configured"),1);
  assert.equal(await count(".tone-lit,.net-pulse"),0);
  current = frame(docs("observed",stamp(0)),metrics);
  await refresh();
  assert.equal(await count(".chain-lane.observed"),1);
  assert.equal(await count(".trace-observed"),1);
  assert.equal(await count(".trace-logical"),1);
  assert.equal(await count(".tone-lit"),2); // UPF has no forwarding receipt.
  assert.equal(await count(".chain-lane.planned"),1);
  current = frame(docs("observed",stamp(-15000)),metrics);
  await refresh();
  assert.equal(await count(".chain-lane.resident"),1);
  assert.equal(await count(".tone-lit,.net-pulse"),0);
  current = frame(metrics);
  await refresh();
  assert.equal(await count(".chain-lane"),1);
  current = frame();
  await refresh();
  assert.equal(await count(".chain-lane"),0);
  // Only the old collector needs a same-task archived plan after completion.
  delete current.user.chainVersion;
  await page.reload();
  await page.waitForSelector(".chain-lane");
  assert.equal(await count(".chain-lane.planned"),2);
  assert.equal(await count(".tone-ready,.tone-lit,.net-pulse"),0);
  job.retentionState = "reset";
  await refresh();
  assert.equal(await count(".chain-lane"),0);
  assert.deepEqual(errors,[]);
});

test("control plane plays requests and replies in opposite directions with stationary endpoints", async t => {
  const browser = await chromium.launch({channel:"msedge"});
  t.after(()=>browser.close());
  const page = await browser.newPage({viewport:{width:1366,height:890}});
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror",e=>errors.push(e.message));
  const web = path.resolve(__dirname,"../agent/services/cluster_dashboard/web");
  const stamp = n=>new Date(Date.now()+n).toISOString();
  const at = stamp(-100);
  const job = {id:"acb012345678",status:"running",startedAt:stamp(-3000),retentionState:"running"};
  const nodes = ["Executor","Assure","PCF","SMF","UPF"].map(id=>({id,label:id,icon:"box",details:{}}));
  const edges = nodes.slice(1).map((n,i)=>({source:nodes[i].id,target:n.id,label:"test",kind:"reference"}));
  const event = (id,source,target,at,direction)=>({id,source,target,jobId:job.id,at,seenAt:at,
    slot:"UE37",service:"sample",plane:"control",kind:"observed",title:"策略 · "+direction,
    signalLabel:"配置保障策略",direction,category:"执行接口",evidence:"test"});
  const events = [event("reply","Assure","Executor",at,"响应"),
                  event("request","Executor","Assure",stamp(-750),"请求")];
  const frame = {at,observedAt:at,job,snapshotJobs:[job],events,user:{nodes:[],edges:[]},control:{nodes,edges}};
  await page.route("**/*",route=>{
    const file=new URL(route.request().url()).pathname.slice(1)||"index.html";
    if (["index.html","app.js","style.css"].includes(file)) return route.fulfill({path:path.join(web,file)});
    if (file==="api/state") return route.fulfill({json:{source:"local",data:{observedAt:at,pods:[],errors:{}}}});
    if (file==="api/network/current") return route.fulfill({json:{frame}});
    if (file==="api/network/history") return route.fulfill({json:{entries:[]}});
    return route.fulfill({status:204});
  });
  await page.goto("http://dashboard.test/#topology");
  await page.waitForSelector(".net-state.live");
  await page.click("[data-topology=control]");
  await page.waitForSelector(".signal-caption:has-text('请求')");
  const positions = () => page.locator(".net-card").evaluateAll(cards=>cards.map(el=>el.getAttribute("transform")));
  const before = await positions();
  const direction = () => page.locator(".net-pulse animateMotion").getAttribute("keyPoints");
  assert.equal(await direction(),"0;1");
  assert.equal(await page.locator(".tone-lit").count(),2);
  assert.match(await page.innerText("#trace-summary"),/Executor → Assure/);
  await page.waitForSelector(".signal-caption:has-text('响应')");
  assert.equal(await direction(),"1;0");
  assert.match(await page.innerText("#trace-summary"),/Assure → Executor/);
  assert.deepEqual(await positions(),before);
  events.unshift({id:"reset",plane:"control",jobId:job.id,kind:"withdrawn",category:"撤销",
    title:"已撤场",at:stamp(0),seenAt:stamp(0),evidence:"test"});
  await page.waitForFunction(()=>!net.busy);
  await page.evaluate(()=>netPoll());
  assert.equal(await page.locator(".signal-caption,.net-pulse,.tone-lit").count(),0);
  await page.click('[data-event="reply"] strong');
  await page.waitForSelector(".net-history .signal-caption");
  assert.equal(await direction(),"1;0");
  assert.deepEqual(errors,[]);
});
