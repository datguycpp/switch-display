// Runs the viewer's script against a stub browser with a fake clock, to test
// behaviour that a syntax check cannot. Usage: node viewer_test.js <case> <script.js>
// (tests/test_switchdisplay.py extracts the script and calls this).
'use strict';
var fs = require('fs'), vm = require('vm'), assert = require('assert');

function browser(search) {
  var now = 0, timers = [], env = {sockets: [], created: [], pads: [], images: [], draws: [], xhrs: []};
  function element(tag) {
    var listeners = {};
    return {
      tag: tag, style: {}, className: '', value: '',
      listeners: listeners,
      addEventListener: function (type, fn) { (listeners[type] || (listeners[type] = [])).push(fn); },
      dispatch: function (type, ev) {
        var list = listeners[type] || [], i;
        ev.type = type;
        for (i = 0; i < list.length; i++) { list[i](ev); }
      },
      appendChild: function (c) { c.parentNode = this; },
      removeChild: function () {},
      getContext: function () {
        return {drawImage: function (img, x, y) { env.draws.push([x, y]); }};
      },
      getAttribute: function () { return null; }, getElementsByTagName: function () { return []; },
      getBoundingClientRect: function () { return {left: 0, top: 0, width: 100, height: 100}; },
      focus: function () {}, blur: function () {}
    };
  }
  var byId = {};
  function WebSocket(url) { this.url = url; this.sent = []; this.readyState = 1; env.sockets.push(this); }
  WebSocket.prototype.send = function (message) { this.sent.push(message); };
  function XMLHttpRequest() { this.headers = {}; env.xhrs.push(this); }
  XMLHttpRequest.prototype.open = function (method, url) { this.method = method; this.url = url; };
  XMLHttpRequest.prototype.setRequestHeader = function (k, v) { this.headers[k] = v; };
  XMLHttpRequest.prototype.send = function (body) { this.body = body; };
  function timer(fn, ms, repeat) { timers.push({fn: fn, ms: ms, at: now + ms, repeat: repeat}); return timers.length; }
  function FakeDate() {}
  FakeDate.prototype.getTime = function () { return now; };
  var window = {
    innerWidth: 1280, innerHeight: 720, WebSocket: WebSocket,
    addEventListener: function () {},
    setInterval: function (fn, ms) { return timer(fn, ms, true); },
    setTimeout: function (fn, ms) { return timer(fn, ms, false); },
    clearTimeout: function (id) { if (id) { timers[id - 1].dead = true; } },
    URL: {createObjectURL: function () { return 'blob:'; }, revokeObjectURL: function () {}}
  };
  env.context = {
    window: window, WebSocket: WebSocket, Date: FakeDate,
    document: {
      body: element('body'), documentElement: element('html'), addEventListener: function () {},
      getElementById: function (id) { return byId[id] || (byId[id] = element(id)); },
      createElement: function (tag) { var e = element(tag); env.created.push(e); return e; }
    },
    navigator: {getGamepads: function () { return env.pads; }},
    location: {protocol: 'http:', host: 'mac', search: search},
    XMLHttpRequest: XMLHttpRequest, Blob: function () {},
    // decoding is up to the test: it calls onload on env.images entries
    Image: function () { this.width = 240; this.height = 134; env.images.push(this); }
  };
  env.advance = function (ms) {  // run due timers in time order, then stop the clock at now + ms
    var end = now + ms, next, i;
    for (;;) {
      next = null;
      for (i = 0; i < timers.length; i++) {
        if (!timers[i].dead && timers[i].at <= end && (!next || timers[i].at < next.at)) { next = timers[i]; }
      }
      if (!next) { break; }
      now = next.at;
      if (next.repeat) { next.at += next.ms; } else { next.dead = true; }
      next.fn();
    }
    now = end;
  };
  env.now = function () { return now; };
  return env;
}

var cases = {
  // A healthy MJPEG stream must not be reconnected; a silent one must be.
  mjpeg: function (script) {
    var env = browser('?mode=mjpeg'), img, first, i;
    vm.runInNewContext(script, env.context);
    img = env.created.filter(function (e) { return e.tag === 'img'; })[0];
    first = img.src;
    assert.ok(/^\/mjpeg\?/.test(first), 'the fallback opens /mjpeg');
    for (i = 0; i < 12; i++) { env.advance(3000); img.onload(); }  // 36 s of frames
    assert.strictEqual(img.src, first, 'a stream that delivers frames is left alone');
    env.advance(9000);
    assert.strictEqual(img.src, first, 'not yet stalled after 9 s');
    env.advance(2000);
    assert.notStrictEqual(img.src, first, 'reconnects after 10 s without a frame');
  },
  // A slow right-stick tilt on one pad must still move the pointer while a
  // second pad rests (each step is under a pixel, so the fractions must add up).
  twopads: function (script) {
    var env = browser(''), input, moved = 0;
    vm.runInNewContext(script, env.context);
    input = env.sockets.filter(function (s) { return /\/input$/.test(s.url); })[0];
    input.onopen();
    input.onmessage({data: 'ok'});
    env.pads = [{buttons: [], axes: [0, 0, 0.16, 0]}, {buttons: [], axes: [0, 0, 0, 0]}];
    env.advance(1000);
    input.sent.forEach(function (m) { if (m.indexOf('m:') === 0) { moved += parseInt(m.substring(2), 10); } });
    assert.ok(moved >= 15 && moved <= 30, 'pointer moved ' + moved + ' px in 1 s, expected about 23');
  }
};

function frame() { return new Uint8Array([0xFF, 0xD8, 0xFF, 0xD9]).buffer; }
function tile(index, more) { return new Uint8Array([0x54, index, more, 0xFF, 0xD8, 0xFF, 0xD9]).buffer; }
function stream(env) { return env.sockets.filter(function (s) { return /\/ws$/.test(s.url); }); }

// The default mode asks for each frame, so a slow device never has frames queued
// behind the one it is drawing; ?mode=push keeps the old behaviour.
cases.onrequest = function (script) {
  var env = browser(''), ws, second;
  vm.runInNewContext(script, env.context);
  ws = stream(env)[0];
  ws.onopen();
  assert.deepStrictEqual(ws.sent, ['pull']);
  ws.onmessage({data: frame()});
  ws.onmessage({data: frame()});  // arrives while the first is still decoding
  assert.strictEqual(env.images.length, 1, 'one decode at a time');
  env.images[0].onload();
  assert.deepStrictEqual(ws.sent, ['pull', 'n']);
  // the socket drops while a frame is decoding; the request must go to the new one
  ws.readyState = 3; ws.onclose();
  env.advance(1000);
  second = stream(env)[1];
  second.onopen();
  env.images[1].onload();
  assert.deepStrictEqual(second.sent, ['pull', 'n']);
  assert.deepStrictEqual(ws.sent, ['pull', 'n']);

  env = browser('?mode=push');
  vm.runInNewContext(script, env.context);
  ws = stream(env)[0];
  ws.onopen();
  ws.onmessage({data: frame()});
  env.images[0].onload();
  assert.deepStrictEqual(ws.sent, [], 'push mode never asks');
};
// Tiles are drawn at their place in the grid and the next batch is requested
// only when the whole batch is on the canvas. Run with a 4x4 grid.
cases.tiles = function (script) {
  var env = browser('?mode=img'), ws, canvas;  // tiles ignore ?mode=
  vm.runInNewContext(script, env.context);
  ws = stream(env)[0];
  ws.onopen();
  assert.deepStrictEqual(ws.sent, ['pull']);
  ws.onmessage({data: new Uint8Array([0x54, 0]).buffer});          // too short: ignored
  ws.onmessage({data: new Uint8Array([0xFF, 0xD8, 0xFF, 0xD9]).buffer});  // bad magic: ignored
  assert.strictEqual(env.images.length, 0, 'malformed tile packets are dropped');
  ws.onmessage({data: tile(1, 2)});
  ws.onmessage({data: tile(6, 1)});
  ws.onmessage({data: tile(15, 0)});
  env.images[0].onload();
  env.images[1].onerror();  // a tile that fails to decode must not stall the batch
  assert.deepStrictEqual(ws.sent, ['pull'], 'batch not finished');
  env.images[2].onload();
  assert.deepStrictEqual(ws.sent, ['pull', 'n']);
  assert.deepStrictEqual(env.draws, [[240, 0], [720, 402]]);
  canvas = env.context.document.getElementById('c');
  assert.deepStrictEqual([canvas.width, canvas.height], [960, 536]);
};

// Touches fire immediately and suppress a synthetic click for 500 ms;
// standalone clicks (and clicks after 500 ms) still fire.
cases.taps = function (script) {
  var env = browser(''), ws, body, canvas;
  vm.runInNewContext(script, env.context);
  ws = stream(env)[0];
  ws.onopen();
  ws.onmessage({data: frame()});
  env.images[0].onload();
  body = env.context.document.body;
  canvas = env.context.document.getElementById('c');

  body.dispatch('click', {target: canvas, clientX: 50, clientY: 50});
  assert.strictEqual(env.xhrs.length, 1, 'standalone click fires a tap');
  assert.strictEqual(env.xhrs[0].url, '/click');

  env.advance(100);
  body.dispatch('touchend', {target: canvas, changedTouches: [{clientX: 25, clientY: 25}]});
  assert.strictEqual(env.xhrs.length, 2, 'touchend fires a tap');

  env.advance(100);
  body.dispatch('click', {target: canvas, clientX: 25, clientY: 25});
  assert.strictEqual(env.xhrs.length, 2, 'synthetic click within 500 ms is suppressed');

  env.advance(399);
  body.dispatch('click', {target: canvas, clientX: 25, clientY: 25});
  assert.strictEqual(env.xhrs.length, 2, 'click at 499 ms after touch is still suppressed');

  env.advance(1);
  body.dispatch('click', {target: canvas, clientX: 25, clientY: 25});
  assert.strictEqual(env.xhrs.length, 3, 'click at 500 ms after touch fires');

  body.dispatch('touchend', {target: {className: 'ui'}, changedTouches: [{clientX: 25, clientY: 25}]});
  assert.strictEqual(env.xhrs.length, 3, 'taps on UI controls are ignored');
};

// /input stops reconnecting on err:bad secret, but retries after a normal close.
cases.badsecret = function (script) {
  var env = browser(''), inputs;
  vm.runInNewContext(script, env.context);
  inputs = function () { return env.sockets.filter(function (s) { return /\/input$/.test(s.url); }); };
  inputs()[0].onopen();
  inputs()[0].onclose();
  env.advance(1000);
  assert.strictEqual(inputs().length, 2, 'normal close reconnects after 1 s');
  inputs()[1].onopen();
  inputs()[1].onmessage({data: 'err:bad secret'});
  inputs()[1].onclose();
  env.advance(5000);
  assert.strictEqual(inputs().length, 2, 'bad secret stops reconnect loop');
};

cases[process.argv[2]](fs.readFileSync(process.argv[3], 'utf8'));
