const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const {chromium}=require('playwright');
(async()=>{
const browser=await chromium.launch({...(process.env.WHAT_TEST_BROWSER?{executablePath:process.env.WHAT_TEST_BROWSER}:{}),headless:true});
const page=await browser.newPage({viewport:{width:1120,height:1100}}),errors=[];page.on('pageerror',e=>errors.push(e.message));
const source=fs.readFileSync(path.join(__dirname,'../custom_components/what/frontend/display-layout-card.js'),'utf8');
await page.route('https://fixture.test/**',route=>route.fulfill({contentType:new URL(route.request().url()).pathname.endsWith('.js')?'text/javascript':'text/html',body:new URL(route.request().url()).pathname.endsWith('.js')?source:'<html><body style="background:#101723;margin:24px"><what-display-layout-card style="display:block;max-width:980px;margin:auto"></what-display-layout-card><script type="module" src="/card.js"></script></body></html>'}));
await page.goto('https://fixture.test/');await page.waitForFunction(()=>customElements.get('what-display-layout-card'));
await page.evaluate(() => {
  window.editor = customElements.get('what-display-layout-card').getConfigElement();
  document.body.append(editor);
  editor.setConfig({type: 'custom:what-display-layout-card'});
  const id = 'sensor.display';
  window.editorHass = {states: {[id]: {entity_id: id, attributes: {friendly_name: 'Desk', monitors: []}}}};
  editor.hass = editorHass;
  editor.addEventListener('config-changed', event => { window.editorConfig = event.detail.config; });
});
const editorSelect = page.locator('what-display-layout-editor select');
assert.equal(await editorSelect.inputValue(), '');
await editorSelect.selectOption('sensor.display');
assert.equal(await page.evaluate(() => editorConfig.entity), 'sensor.display');
await editorSelect.focus();
assert.ok(await page.evaluate(() => {
  const select = editor.shadowRoot.activeElement;
  const option = select.selectedOptions[0];
  editor.hass = {states: {...editorHass.states, 'light.desk': {entity_id: 'light.desk', attributes: {}}}};
  return editor.shadowRoot.activeElement === select && select.selectedOptions[0] === option;
}));
await page.evaluate(() => {
  editorHass.states['sensor.display'].attributes.friendly_name = 'Renamed desk';
  editor.hass = editorHass;
});
assert.equal(await editorSelect.locator('option:checked').innerText(), 'Renamed desk');
await page.evaluate(() => editor.remove());
await page.evaluate(()=>{
 const A='a'.repeat(24),B='b'.repeat(24),C='c'.repeat(24);const monitor=(id,x,w,h)=>({id,name:id===A?'Main display':id===B?'Side display':'Projector',connected:true,enabled:id!==C,primary:id===A,group:id,x,y:0,width:w,height:h,rotation:1,refresh:60,modes:[{width:w,height:h,refresh:60},{width:w,height:h,refresh:120}]});
 window.fixtureMonitors=[monitor(A,0,1920,1080),monitor(B,1920,1920,1080),monitor(C,0,1920,1080)];window.calls=[];
 window.updateDisplay=()=>{
   const id='sensor.pc_display_arrangement', previous=fixtureHass.states[id];
   fixtureHass.states[id]={...previous,attributes:{...previous.attributes,monitors:structuredClone(fixtureMonitors)}};
   card.hass=fixtureHass;
 };
 window.fixtureHass={states:{'sensor.pc_display_arrangement':{entity_id:'sensor.pc_display_arrangement',state:'2',attributes:{monitors:fixtureMonitors,layout_editor:true,control_enabled:true,busy:false,pending:false}}},callService:async(...args)=>{calls.push(args);const rows=args[2].layout;fixtureMonitors=fixtureMonitors.map(m=>{const row=rows.find(r=>r.id===m.id);return row?{...m,...row,enabled:true,primary:row.x===0&&row.y===0}:{...m,enabled:false};});fixtureHass.states["sensor.pc_display_arrangement"].attributes.monitors=fixtureMonitors;updateDisplay();}};
 window.card=document.querySelector('what-display-layout-card');card.setConfig({entity:'sensor.pc_display_arrangement',title:'Desk displays'});updateDisplay();
});
const A='a'.repeat(24),B='b'.repeat(24),C='c'.repeat(24);
// A keyboard edit rebuilds the board. Further keystrokes belong to the same display.
await page.locator(`.screen[data-id="${B}"]`).focus();
// Reproduce the same synchronous redraw as a resize observer, including its
// initial callback when the first key arrives before the next animation frame.
await page.evaluate(() => card.render());
assert.equal(await page.evaluate(() => card.shadowRoot.activeElement?.dataset.id),B);
for (const [key,x,rotation] of [['ArrowRight',1930,1],['ArrowRight',1940,1],['r',1940,2]]) {
  await page.keyboard.press(key);
  assert.deepEqual(await page.evaluate(() => [
    card.shadowRoot.activeElement?.dataset.id, card._draft[1].x, card._draft[1].rotation,
  ]), [B,x,rotation]);
}
await page.keyboard.press('Tab');
assert.equal(await page.evaluate(() => card.shadowRoot.activeElement?.dataset.rotate),B);
await page.evaluate(()=>{fixtureMonitors[1].name='Renamed monitor';updateDisplay();});
assert.equal(await page.evaluate(() => card.shadowRoot.activeElement?.dataset.rotate),B);
await page.locator('[data-field="rotation"]').focus();
await page.evaluate(()=>card.render());
assert.equal(await page.evaluate(() => card.shadowRoot.activeElement?.dataset.field),'rotation');
await page.evaluate(() => card.reload());
// A refused edit and edits subsequently undone must never submit an unchanged layout.
await page.evaluate(async () => {
  const original=structuredClone(fixtureMonitors);
  fixtureMonitors=fixtureMonitors.slice(0,1);updateDisplay();card.reload();
  card.action('disable');
  if(card._dirty || !card._message.includes('at least one')) throw Error('Refused edit became a draft');
  await card.apply();
  fixtureMonitors=original;updateDisplay();card.reload();
  card.field('selected',fixtureMonitors[1].id);
  card.edit(()=>card.move(card._selected,10,0));
  card.edit(()=>card.move(card._selected,-10,0));
  if(card._dirty) throw Error('Undoing a move left Apply enabled');
  await card.apply();
  if(calls.length) throw Error('An unchanged display layout was submitted');
});
// Home Assistant preserves the object identity of entities that did not change.
assert.equal(await page.evaluate(()=>{
  const stringify=JSON.stringify;
  let calls=0;
  try {
    JSON.stringify=(...args)=>{++calls;return stringify(...args);};
    for(let i=0;i<100;i++)card.hass={...fixtureHass,states:{...fixtureHass.states,'sensor.outside':{state:String(i)}}};
    card.hass=fixtureHass;
    return calls;
  } finally { JSON.stringify=stringify; }
}),0);
await page.locator(`[data-id="${B}"]`).click();
const rotationTile=await page.locator(`[data-id="${B}"]`).boundingBox(),handle=await page.locator(`[data-rotate="${B}"]`).boundingBox();
const cx=rotationTile.x+rotationTile.width/2,cy=rotationTile.y+rotationTile.height/2,hx=handle.x+handle.width/2,hy=handle.y+handle.height/2;
await page.mouse.move(hx,hy);await page.mouse.down();await page.mouse.move(cx-(hy-cy),cy+(hx-cx),{steps:10});await page.mouse.up();
assert.equal(await page.evaluate(()=>card._draft[1].rotation),2);assert.equal(await page.evaluate(()=>calls.length),0);
await page.locator('[data-action="reload"]').click();
await page.locator(`[data-id="${B}"]`).click();await page.locator('[data-action="rotate"]').click();
assert.equal(await page.evaluate(()=>card._draft[1].rotation),2);assert.equal(await page.evaluate(()=>calls.length),0);
await page.locator('[data-action="primary"]').click();await page.locator('[data-action="apply"]').click();
let sent=await page.evaluate(()=>calls[0][2]);assert.equal(sent.layout[1].x,0);assert.equal(sent.layout[0].x,-1920);assert.equal(sent.layout[1].rotation,2);assert.equal(sent.expected[1].rotation,1);
await page.evaluate(()=>{fixtureMonitors[0].x=0;fixtureMonitors[0].y=0;fixtureMonitors[0].primary=true;Object.assign(fixtureMonitors[1],{x:1920,y:0,width:1920,height:1080,rotation:1,primary:false});updateDisplay();card.reload();});
let bounds=await page.locator(`[data-id="${B}"]`).boundingBox();await page.mouse.move(bounds.x+bounds.width/2,bounds.y+bounds.height/2);await page.mouse.down();await page.mouse.move(bounds.x+bounds.width/2,bounds.y+bounds.height/2+100,{steps:8});await page.mouse.up();
assert.ok(await page.evaluate(()=>card._draft[1].y>0));assert.equal(await page.evaluate(()=>calls.length),1);
await page.locator('[data-action="reload"]').click();
// Dropping the view or losing edit access mid-drag must leave the last
// completed edit intact. A later Apply must never include a half-finished drag.
for (const interruption of ['disconnect','readOnly','capture']) {
  await page.evaluate(()=>{card.edit(()=>card.move(fixtureMonitors[1].id,0,30));});
  const rect=await page.locator(`[data-id="${B}"]`).boundingBox();
  await page.mouse.move(rect.x+rect.width/2,rect.y+rect.height/2);
  await page.mouse.down();
  await page.mouse.move(rect.x+rect.width/2,rect.y+rect.height/2+80,{steps:3});
  assert.ok(await page.evaluate(()=>card._drag?.moved && card._draft[1].y>30));
  await page.evaluate(kind=>{
    if(kind==='disconnect'){card.remove();document.body.append(card);}
    if(kind==='readOnly'){fixtureHass.user={is_admin:false};card.hass=fixtureHass;}
    if(kind==='capture'){
      const tile=card.shadowRoot.querySelector('.screen.selected');
      tile.releasePointerCapture(card._drag.pointerId);
    }
  },interruption);
  await page.mouse.up();
  assert.deepEqual(await page.evaluate(()=>[!!card._drag,card._draft[1].y,card._dirty]),[false,30,true],interruption);
  await page.evaluate(()=>{fixtureHass.user={is_admin:true};card.hass=fixtureHass;card.reload();});
}
const chip=await page.locator(`[data-inactive="${C}"]`).boundingBox(),board=await page.locator('.board').boundingBox();await page.mouse.move(chip.x+30,chip.y+15);await page.mouse.down();await page.mouse.move(board.x+board.width-30,board.y+board.height-30,{steps:10});await page.mouse.up();assert.ok(await page.evaluate(()=>card._draft[2].enabled));
await page.locator('[data-action="reload"]').click();
await page.locator(`[data-id="${B}"]`).click();await page.locator('[data-field="duplicate"]').selectOption(A);await page.locator('[data-action="apply"]').click();sent=await page.evaluate(()=>calls.at(-1)[2]);assert.equal(sent.layout[0].group,sent.layout[1].group);
await page.locator('[data-action="reload"]').click();await page.locator(`[data-id="${B}"]`).click();await page.locator('[data-action="rotate"]').click();
await page.evaluate(()=>{fixtureMonitors[1].x=2000;updateDisplay();});assert.ok(await page.locator('[data-action="apply"]').isDisabled());assert.ok(await page.evaluate(()=>card._conflict));
await page.locator('[data-action="reload"]').click();await page.evaluate(()=>{fixtureMonitors[1].x=1920;updateDisplay();});
// Live status changes must not replace focused controls or make the footer jump.
await page.evaluate(()=>{
 Object.assign(fixtureMonitors[0],{enabled:true,primary:true,group:'a'.repeat(24),x:0,y:0,width:1920,height:1080,rotation:1,name:'Main monitor'});
 Object.assign(fixtureMonitors[1],{enabled:true,primary:false,group:'b'.repeat(24),x:1920,y:0,width:1080,height:1920,rotation:2,name:'BenQ portrait monitor'});
 fixtureMonitors[2].enabled=false;updateDisplay();card.reload();card._selected='b'.repeat(24);card.render();
});
assert.match(await page.locator(`[data-id="${B}"] .monitor-name`).innerText(),/BenQ portrait monitor/);
await page.locator('[data-place="left"]').click();
assert.equal(await page.evaluate(()=>card._draft[1].x),-1080);
assert.ok(await page.locator('[data-action="apply"]').isEnabled());
// Role changes can reuse the exact same sensor object. Preserve the draft
// while denying both the visible controls and a direct Apply request.
const callsBeforeRoleChange=await page.evaluate(()=>calls.length);
await page.evaluate(()=>{fixtureHass.user={is_admin:false};card.hass=fixtureHass;});
assert.ok(await page.locator('[data-action="apply"]').isDisabled());
assert.ok(await page.locator('[data-field="rotation"]').isDisabled());
assert.match(await page.locator('.footer .message').innerText(),/Home Assistant administrator/);
await page.evaluate(async()=>{card.action('rotate');await card.apply();});
assert.equal(await page.evaluate(()=>calls.length),callsBeforeRoleChange);
await page.evaluate(()=>{fixtureHass.user={is_admin:true};card.hass=fixtureHass;});
assert.deepEqual(await page.evaluate(()=>[card._draft[1].x,card._draft[1].rotation]),[-1080,2]);
assert.ok(await page.locator('[data-field="rotation"]').isEnabled());
assert.ok(await page.locator('[data-action="apply"]').isEnabled());
assert.match(await page.locator('.footer .message').innerText(),/Ready to apply/);
await page.evaluate(()=>{window.originalSelect=card.shadowRoot.querySelector('[data-field="rotation"]');window.footerHeight=card.shadowRoot.querySelector('.footer').getBoundingClientRect().height;fixtureHass.states['sensor.pc_display_arrangement'].attributes.busy=true;updateDisplay();});
assert.ok(await page.locator('[data-action="apply"]').isDisabled());
assert.ok(await page.locator('[data-field="rotation"]').isEnabled());
assert.match(await page.locator('.footer .message').innerText(),/draft is kept/);
assert.ok(await page.evaluate(()=>originalSelect===card.shadowRoot.querySelector('[data-field="rotation"]')));
assert.equal(await page.evaluate(()=>card.shadowRoot.querySelector('.footer').getBoundingClientRect().height),await page.evaluate(()=>footerHeight));
await page.evaluate(()=>{fixtureHass.states['sensor.pc_display_arrangement'].attributes.busy=false;fixtureMonitors[2].width=640;fixtureMonitors[0].refresh=60.00001;updateDisplay();});
assert.ok(await page.locator('[data-action="apply"]').isEnabled());
assert.equal(await page.evaluate(()=>card._conflict),false);
assert.ok(await page.evaluate(()=>originalSelect===card.shadowRoot.querySelector('[data-field="rotation"]')));
// Do not announce success or lose the draft before delayed Windows state arrives.
await page.evaluate(()=>{window.savedService=fixtureHass.callService;fixtureHass.callService=async()=>{};});
await page.locator('[data-action="apply"]').click();
assert.equal(await page.evaluate(()=>card._pending),true);
assert.match(await page.locator('.footer .message').innerText(),/Waiting for Windows/);
await page.evaluate(()=>{Object.assign(fixtureMonitors[1],{x:-1080,y:0});updateDisplay();fixtureHass.callService=savedService;});
assert.equal(await page.evaluate(()=>card._pending),false);
assert.equal(await page.evaluate(()=>card._dirty),false);
// A different layout is a conflict, whether it arrives before the service
// resolves or in the next Home Assistant state update.
for(const duringService of [true,false]){
 await page.locator('[data-place="right"]').click();
 await page.evaluate(during=>{
  window.reportDifferentLayout=()=>{
   fixtureMonitors[1].y+=50;
   updateDisplay();
  };
  fixtureHass.callService=async()=>{if(during)reportDifferentLayout();};
 },duringService);
 await page.locator('[data-action="apply"]').click();
 if(!duringService)await page.evaluate(()=>reportDifferentLayout());
 assert.match(await page.locator('.footer .message').innerText(),/different arrangement/);
 assert.ok(await page.locator('[data-action="apply"]').isDisabled());
 assert.equal(await page.evaluate(()=>card._draft[1].x),1920);
 assert.equal(await page.evaluate(()=>card._dirty),true);
 await page.locator('[data-action="reload"]').click();
 assert.equal(await page.evaluate(()=>card._draft[1].x),-1080);
}
await page.clock.install();
await page.evaluate(()=>{fixtureHass.callService=async()=>{};});
await page.locator('[data-place="right"]').click();
await page.locator('[data-action="apply"]').click();
assert.ok(await page.locator('[data-action="reload"]').isDisabled());
await page.evaluate(()=>card.remove());
await page.clock.fastForward(7000);
await page.evaluate(()=>document.body.append(card));
assert.ok(await page.locator('[data-action="reload"]').isDisabled());
await page.clock.fastForward(3500);
assert.match(await page.locator('.footer .message').innerText(),/not confirmed/);
assert.equal(await page.evaluate(()=>card._dirty),true);
await page.locator('[data-action="reload"]').click();
await page.evaluate(()=>{fixtureHass.callService=savedService;});
await page.screenshot({path:path.join(process.env.WHAT_CARD_ARTIFACTS||require('os').tmpdir(),'display-card-desktop.png'),fullPage:true});
await page.setViewportSize({width:390,height:1100});await page.screenshot({path:path.join(process.env.WHAT_CARD_ARTIFACTS||require('os').tmpdir(),'display-card-mobile.png'),fullPage:true});
assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
// Reproduce the reported pair of adjacent 4K screens. Decoration and controls
// must fit their own rectangles at dashboard-column and phone widths too.
await page.evaluate(()=>{
 Object.assign(fixtureMonitors[0],{enabled:true,primary:true,group:'a'.repeat(24),x:0,y:0,width:3840,height:2160,rotation:1,name:'Odyssey G8 · 41b653'});
 Object.assign(fixtureMonitors[1],{enabled:true,primary:false,group:'b'.repeat(24),x:3840,y:0,width:3840,height:2160,rotation:1,name:'BenQ EW3270U · 4b4c9a'});
 updateDisplay();card.reload();
});
for(const width of [980,440,280]) {
 await page.setViewportSize({width:1120,height:1100});
 await page.evaluate(width=>{card.style.width=width+'px';},width);
 await page.waitForFunction(width=>Math.abs(card._observedWidth-width)<1,width);
 const geometry=await page.evaluate(()=>{
  const root=card.shadowRoot,rect=el=>el.getBoundingClientRect();
  const within=(child,parent)=>child.left>=parent.left-1 && child.top>=parent.top-1 && child.right<=parent.right+1 && child.bottom<=parent.bottom+1;
  const tiles=[...root.querySelectorAll('.screen')],board=rect(root.querySelector('.board'));
  return {
   contained:tiles.every(tile=>within(rect(tile),board)),
   controls:tiles.every(tile=>[...tile.querySelectorAll('strong,.rotate,.monitor-name,.resolution,.primary-marker')].every(el=>!el.getClientRects().length || within(rect(el),rect(tile)))),
   outline:getComputedStyle(root.querySelector('.screen.selected')).outlineStyle,
   overlap:rect(tiles[0]).right>rect(tiles[1]).left+1,
   overflow:root.querySelector('.wrap').scrollWidth>root.querySelector('.wrap').clientWidth,
  };
 });
 assert.equal(geometry.contained,true,`Screen bounds at ${width}px`);
 assert.equal(geometry.controls,true,`In-tile controls at ${width}px`);
 assert.equal(geometry.outline,'none');
 assert.equal(geometry.overlap,false);
 assert.equal(geometry.overflow,false);
 await page.locator('.board').screenshot({path:path.join(process.env.WHAT_CARD_ARTIFACTS||require('os').tmpdir(),`display-card-adjacent-${width}.png`)});
}
// Small canvases still retain full names and orientation controls below them.
assert.match(await page.locator('[data-field="selected"]').innerText(),/Odyssey G8.*41b653/);
await page.locator('[data-field="selected"]').selectOption(B);
await page.locator('[data-field="rotation"]').selectOption('2');
assert.equal(await page.evaluate(()=>card._draft[1].rotation),2);
assert.equal(await page.evaluate(()=>card._draft[1].width),2160);
await page.evaluate(()=>{
 Object.assign(fixtureMonitors[1],{group:'a'.repeat(24),x:0,y:0,width:3840,height:2160,rotation:1});
 Object.assign(fixtureMonitors[2],{enabled:true,group:'c'.repeat(24),x:3840,y:0,width:3840,height:2160,rotation:1});
 card.style.width='350px';updateDisplay();card.reload();
});
await page.waitForFunction(()=>card._observedWidth===350);
// Windows can name an otherwise identical clone group after any member.
assert.ok(await page.evaluate(()=>{
  card._requestedRows=card._expected.map(row=>({...row,group:row.group==='a'.repeat(24)?'b'.repeat(24):row.group}));
  const matches=card.requestedVisible();
  card._requestedRows=null;
  return matches;
}));
await page.locator('[data-field="selected"]').selectOption(A);
await page.locator('[data-action="extend"]').click();
assert.equal(await page.evaluate(()=>card.applyReason()),'Ready to apply your arrangement.');
assert.deepEqual(await page.evaluate(()=>card._draft.map(m=>m.group)),[A,B,C]);
// C mirrors B; then B moves to A's group. C is independent but still carries
// B's former group label. Splitting A must leave all three displays independent.
for (const [target, source] of [[C,B],[B,A]]) {
  await page.locator('[data-field="selected"]').selectOption(target);
  await page.locator('[data-field="duplicate"]').selectOption(source);
  assert.equal(await page.evaluate(()=>card.applyReason()),'Ready to apply your arrangement.');
}
await page.locator('[data-field="selected"]').selectOption(A);
await page.locator('[data-action="extend"]').click();
assert.deepEqual(await page.evaluate(()=>card._draft.map(m=>m.group)),[A,B,C]);
assert.equal(await page.evaluate(()=>card.applyReason()),'Ready to apply your arrangement.');
await page.locator('[data-action="reload"]').click();
assert.ok(await page.evaluate(()=>[...card.shadowRoot.querySelectorAll('.screen')].every(tile=>{
 const number=tile.querySelector('strong').getBoundingClientRect(),rotate=tile.querySelector('.rotate'),marker=tile.querySelector('.primary-marker');
 return (!rotate.getClientRects().length || number.right<=rotate.getBoundingClientRect().left)
  && (!marker || number.left>=marker.getBoundingClientRect().right);
})), 'Mirrored display numbers must not collide with rotation or primary controls');
await page.evaluate(()=>{fixtureHass.states['sensor.pc_display_arrangement'].attributes.control_enabled=false;updateDisplay();});assert.ok(await page.locator('[data-action="apply"]').isDisabled());
await page.evaluate(async()=>{await import('/card.js?manual=1');});assert.equal(await page.evaluate(()=>window.customCards.filter(c=>c.type==='what-display-layout-card').length),1);
assert.deepEqual(errors,[]);await browser.close();console.log('PASS: primary normalization, staged rotation/drag, inactive drop, duplicate, stale state, mobile width, permissions; no browser errors.');
})().catch(e=>{console.error(e);process.exit(1)});
