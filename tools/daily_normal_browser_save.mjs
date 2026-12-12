// Drive the formal WebUI in a disposable Chrome to save Moonlight NORMAL.
// Usage: node daily_normal_browser_save.mjs <debugPort> <origin> <evidence.json> <catalogOptionsJson>
// The page, the POST handler and the reload read-back are the production ones; only the
// native input below and the recorded evidence belong to this entry.
import { writeFile } from 'node:fs/promises';

const [debug, origin, evidence, catalogOptions] = process.argv.slice(2);
if (!debug || !origin || !evidence || !catalogOptions) {
  throw Error('usage: daily_normal_browser_save.mjs <debugPort> <origin> <evidence> <catalogOptions>');
}
const expectedOptions = JSON.parse(catalogOptions);
const expectedControls = [{id:'', disabled:false},
  ...expectedOptions.map(({id, available}) => ({id, disabled:!available}))];
const tabs = await (await fetch(`http://127.0.0.1:${debug}/json/list`)).json();
const target = tabs.find(tab => tab.type === 'page');
const socket = new WebSocket(target.webSocketDebuggerUrl);
const pending = new Map();
const network = [];
let serial = 0;
socket.addEventListener('message', ({data}) => {
  const message = JSON.parse(data);
  if (message.id) {
    const reply = pending.get(message.id);
    if (!reply) return;
    pending.delete(message.id);
    if (message.error) reply.reject(Error(JSON.stringify(message.error)));
    else reply.resolve(message.result);
  } else if (message.method === 'Network.requestWillBeSent' && message.params.request.url.startsWith(origin)) {
    const {request, requestId, type} = message.params;
    network.push({requestId, type, method: request.method, url: request.url, postData: request.postData});
  } else if (message.method === 'Network.responseReceived' && message.params.response.url.startsWith(origin)) {
    const {requestId, response} = message.params;
    network.push({requestId, url: response.url, status: response.status});
  } else if (message.method === 'Network.loadingFailed') {
    const {requestId, errorText, blockedReason} = message.params;
    network.push({requestId, errorText, blockedReason});
  }
});
await new Promise((resolve, reject) => {
  socket.addEventListener('open', resolve, {once:true});
  socket.addEventListener('error', reject, {once:true});
});
function call(method, params = {}) {
  const id = ++serial;
  return new Promise((resolve, reject) => {
    pending.set(id, {resolve, reject});
    socket.send(JSON.stringify({id, method, params}));
  });
}
async function read(expression) {
  const result = await call('Runtime.evaluate', {expression, returnByValue:true});
  if (result.exceptionDetails) throw Error(JSON.stringify(result.exceptionDetails));
  return result.result.value;
}
async function until(expression) {
  for (let attempt = 0; attempt < 100; ++attempt) {
    if (await read(expression)) return;
    await new Promise(resolve => setTimeout(resolve, 70));
  }
  throw Error(`Timed out waiting for ${expression}`);
}
async function click(selector) {
  const {x, y} = await read(`(() => {
    const element = document.querySelector(${JSON.stringify(selector)});
    element.scrollIntoView({block:'center'});
    const bounds = element.getBoundingClientRect();
    const x = bounds.x + bounds.width / 2, y = bounds.y + bounds.height / 2;
    if (!element.contains(document.elementFromPoint(x,y))) throw Error('Click target is obscured');
    return {x,y};
  })()`);
  await call('Input.dispatchMouseEvent', {type:'mousePressed', x, y, button:'left', clickCount:1});
  await call('Input.dispatchMouseEvent', {type:'mouseReleased', x, y, button:'left', clickCount:1});
}
async function key(key, vk, code = key, text) {
  await call('Input.dispatchKeyEvent', {type:text ? 'keyDown' : 'rawKeyDown',
    key, code, windowsVirtualKeyCode:vk, ...(text ? {text, unmodifiedText:text} : {})});
  await call('Input.dispatchKeyEvent', {type:'keyUp', key, code, windowsVirtualKeyCode:vk});
}
const inspect = `(() => {
  const select = document.querySelector('#dailyRaceDifficulty');
  return {
    race:document.querySelector('#dailyRaceRace').value,
    difficulty:select.value,
    enabled:document.querySelector('#dailyRaceEnabled').checked,
    options:[...select.options].map(o=>({id:o.value,label:o.textContent,disabled:o.disabled})),
    directory_status:document.querySelector('#dailyDifficultyStatus').textContent,
    settings_status:document.querySelector('#dailySettingsStatus').textContent,
    save_status:document.querySelector('#saveFlag').textContent,
    visible:select.checkVisibility({visibilityProperty:true}),
    trusted_changes:window.__saveEntryChanges ?? []
  };
})()`;
const ready = `document.querySelector('#dailyRaceDifficulty')?.options.length === ${expectedControls.length}
  && !document.querySelector('#dailyRaceDifficulty').disabled && typeof SET_READY !== 'undefined' && SET_READY`;
const report = {};
try {
  await call('Page.enable');
  await call('Network.enable');
  await call('Network.setCacheDisabled', {cacheDisabled:true});
  await call('Page.navigate', {url:origin + '/'});
  await until(ready);
  await click('[data-tab="settings"]');
  report.before = await read(inspect);
  const controls = ({options}) => JSON.stringify(options.map(({id, disabled}) => ({id, disabled})));
  if (report.before.race !== 'moonlight' || report.before.difficulty !== '' || report.before.enabled || !report.before.visible ||
      controls(report.before) !== JSON.stringify(expectedControls)) throw Error('Unexpected initial difficulty controls');
  await read(`(() => {
    window.__saveEntryChanges = [];
    document.addEventListener('change', event => {
      if (['dailyRaceDifficulty','dailyRaceEnabled'].includes(event.target.id))
        window.__saveEntryChanges.push({id:event.target.id, trusted:event.isTrusted,
          value:event.target.type === 'checkbox' ? event.target.checked : event.target.value});
    }, true);
    const select = document.querySelector('#dailyRaceDifficulty');
    select.scrollIntoView({block:'center'});
    // Focus only. Native Chrome keyboard input performs the selection.
    select.focus();
  })()`);
  await key('n', 78, 'KeyN', 'n');
  await until(`document.querySelector('#dailyRaceDifficulty').value === 'normal'
    && document.querySelector('#dailySettingsStatus').textContent.includes('设置已由后端确认')`);
  report.saved = await read(inspect);
  if (!report.saved.trusted_changes.some(event => event.id === 'dailyRaceDifficulty' &&
      event.value === 'normal' && event.trusted)) throw Error('Missing trusted normal selection');
  await read(`(() => {
    const checkbox = document.querySelector('#dailyRaceEnabled');
    checkbox.scrollIntoView({block:'center'});
    checkbox.focus();
  })()`);
  await key(' ', 32, 'Space', ' ');
  await until(`document.querySelector('#dailyRaceEnabled').checked && document.querySelector('#saveFlag').textContent === '已保存'`);
  for (let attempt = 0; attempt < 100; ++attempt) {
    const post = network.find(item => item.method === 'POST' && item.postData &&
      JSON.parse(item.postData).daily_race?.enabled === true);
    if (post && network.some(item => item.requestId === post.requestId && item.status === 200)) break;
    if (attempt === 99) throw Error('Daily feature setting was not saved');
    await new Promise(resolve => setTimeout(resolve, 70));
  }
  report.enabled = await read(inspect);
  if (!report.enabled.trusted_changes.some(event => event.id === 'dailyRaceEnabled' &&
      event.value === true && event.trusted)) throw Error('Missing trusted enable control change');
  await call('Page.reload', {ignoreCache:true});
  await until(`(${ready}) && document.querySelector('#dailyRaceDifficulty').value === 'normal'
    && document.querySelector('#dailyRaceEnabled').checked && !window.__saveEntryChanges`);
  await click('[data-tab="settings"]');
  report.refreshed = await read(inspect);
  if (!report.refreshed.visible || report.refreshed.difficulty !== 'normal' || !report.refreshed.enabled ||
      controls(report.refreshed) !== JSON.stringify(expectedControls))
    throw Error('Refresh did not restore the persisted selection and catalog controls');
  report.ok = true;
} catch (error) {
  report.error = String(error);
  process.exitCode = 1;
} finally {
  report.network = network;
  await writeFile(evidence, JSON.stringify(report, null, 2) + '\n');
  try { await Promise.race([call('Browser.close'), new Promise(resolve => setTimeout(resolve, 500))]); }
  catch {}
  socket.close();
}
