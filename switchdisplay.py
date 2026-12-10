#!/usr/bin/env python3
"""switchdisplay — a second display for any browser a Nintendo Switch can run.

Serves a JPEG frame stream three ways so an old WebKit (NetFront NX on the
Switch: WebKit 601.6 / Safari 9.1-class, no JIT) can view it:

    GET /        minimal ES5 viewer (WebSocket + <canvas>, <img> MJPEG fallback)
    GET /ws      binary WebSocket stream of JPEG frames
    GET /mjpeg   multipart/x-mixed-replace JPEG stream
    GET /health  JSON counters (frames produced, clients, source running)

Plus an optional tiny DNS responder so the Switch's captive-portal applet can
be pointed at this machine (see README) — the applet loads whatever
conntest.nintendowifi.net resolves to, and has no URL whitelist.

Capture is a pluggable command that writes a JPEG byte stream to stdout
(default: ffmpeg testsrc, so the tool runs anywhere). See README for real
Wayland/X11 capture presets.

No third-party Python packages. No kernel modules. Read-only towards the
running desktop unless you pick a capture command that captures it.
"""
from __future__ import annotations

import argparse
import base64
import collections
import functools
import hashlib
import hmac
import json
import math
import os
import queue
import re
import shlex
import socket
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import signal
import select
from types import SimpleNamespace

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

VIEWER_HTML = b"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,user-scalable=no">
<title>switchdisplay</title>
<style>
 html,body{margin:0;padding:0;background:#000;height:100%;overflow:hidden;
   -webkit-tap-highlight-color:rgba(0,0,0,0)}
 #wrap{position:fixed;top:0;left:0;right:0;bottom:0;display:block;background:#000;overflow:hidden}
 #fill{position:fixed;right:144px;top:6px;z-index:3;font:14px monospace;color:#8f8;
   background:rgba(0,0,0,.45);border:1px solid #4a4;border-radius:4px;padding:2px 8px}
 canvas,img{position:absolute;left:0;top:0;background:#000}
 #hud{position:fixed;left:6px;top:6px;font:12px monospace;color:#8f8;opacity:.6;z-index:3}
 #fs{position:fixed;right:6px;top:6px;z-index:3;font:14px monospace;color:#8f8;
   background:rgba(0,0,0,.45);border:1px solid #4a4;border-radius:4px;padding:2px 8px}
 .dot{position:fixed;width:18px;height:18px;margin:-9px 0 0 -9px;border-radius:9px;
   background:rgba(0,255,128,.55);pointer-events:none;z-index:2}
 #padbtn{position:fixed;right:48px;top:6px;z-index:3;font:14px monospace;color:#8f8;display:none;
   background:rgba(0,0,0,.45);border:1px solid #4a4;border-radius:4px;padding:2px 8px}
 #pad{display:none}
 #ptr{display:none;position:fixed;width:26px;height:26px;margin:-15px 0 0 -15px;border-radius:15px;
   border:2px solid #000;background:rgba(255,230,0,.35);box-shadow:0 0 0 2px #ff0;
   pointer-events:none;z-index:2}
 #kbd{position:fixed;right:96px;top:6px;z-index:3;font:14px monospace;color:#8f8;display:none;
   background:rgba(0,0,0,.45);border:1px solid #4a4;border-radius:4px;padding:2px 8px}
 #kbbar{display:none;position:fixed;left:8%;right:8%;top:36px;z-index:4;padding:8px;
   background:rgba(0,0,0,.85);border:1px solid #4a4;border-radius:6px}
 #kbin{width:70%;font:22px sans-serif;padding:6px}
 #kbgo,#kbno{font:18px sans-serif;padding:6px 10px;margin-left:6px}
 #stick{position:fixed;left:24px;bottom:24px;width:150px;height:150px;border-radius:75px;z-index:3;
   background:rgba(255,255,255,.10);border:2px solid rgba(136,255,136,.45)}
 #knob{position:absolute;left:50px;top:50px;width:50px;height:50px;border-radius:25px;
   background:rgba(136,255,136,.45)}
 .pb{position:fixed;width:58px;height:58px;border-radius:29px;z-index:3;font:bold 20px sans-serif;
   line-height:58px;text-align:center;color:#cfc;background:rgba(255,255,255,.10);
   border:2px solid rgba(136,255,136,.45)}
 .pb.on{background:rgba(136,255,136,.55);color:#000}
</style></head>
<body>
<div id="wrap"><canvas id="c"></canvas></div>
<div id="hud">connecting...</div>
<div id="fs" class="ui">&#9974;</div>
<div id="padbtn" class="ui">pad</div>
<div id="ptr"></div>
<div id="fill" class="ui">fit</div>
<div id="kbd" class="ui">kbd</div>
<form id="kbbar" class="ui" action="#"><input id="kbin" class="ui" type="text"
 autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false"
 placeholder="Type for the host"><button id="kbgo" class="ui" type="submit">Send</button><button
 id="kbno" class="ui" type="button">Close</button></form>
<div id="pad" class="ui">
 <div id="stick" class="ui"><div id="knob" class="ui"></div></div>
 <div class="pb ui" data-btn="btn-x" style="right:88px;bottom:148px">X</div>
 <div class="pb ui" data-btn="btn-y" style="right:152px;bottom:86px">Y</div>
 <div class="pb ui" data-btn="btn-a" style="right:24px;bottom:86px">A</div>
 <div class="pb ui" data-btn="btn-b" style="right:88px;bottom:24px">B</div>
</div>
<script>
(function () {
  var CLICK_ON = __CLICK_ON__;
  var CLICK_SECRET = __CLICK_SECRET__;
  var INPUT_ON = __INPUT_ON__;
  var TEXT_ON = __TEXT_ON__;
  var fill = __FILL__;
  var TILES = __TILES__;  // [cols, rows] with --tiles, else null
  var hud = document.getElementById('hud');
  var canvas = document.getElementById('c');
  var ctx = canvas.getContext('2d');
  var wsBase = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host;
  var url = wsBase + '/ws';
  var frames = 0, last = new Date().getTime(), taps = 0, tapError = '';
  var inState = 'keys off', lastInput = '';
  var gpApi = !!(navigator.getGamepads || navigator.webkitGetGamepads);
  window.__frames = 0;
  window.__taps = 0;
  window.__mode = 'none';

  // -- Letterbox manually for the Switch's Safari 9-class WebKit.
  var mediaEl = null;
  function fit() {
    if (!mediaEl) return;
    var vw = window.innerWidth, vh = window.innerHeight;
    var sw = mediaEl.naturalWidth || mediaEl.width || 16, sh = mediaEl.naturalHeight || mediaEl.height || 9;
    if (!sw || !sh) return;
    // fit shows it all with bars; crop overflows #wrap; stretch ignores the shape.
    // Taps map through the element's box, so they stay accurate in every mode.
    var scale = fill === 'crop' ? Math.max(vw / sw, vh / sh) : Math.min(vw / sw, vh / sh);
    var w = fill === 'stretch' ? vw : Math.round(sw * scale);
    var h = fill === 'stretch' ? vh : Math.round(sh * scale);
    mediaEl.style.width = w + 'px';
    mediaEl.style.height = h + 'px';
    mediaEl.style.left = Math.round((vw - w) / 2) + 'px';
    mediaEl.style.top = Math.round((vh - h) / 2) + 'px';
  }
  window.addEventListener('resize', fit, false);
  var fillBtn = document.getElementById('fill');
  var cycleFill = function (ev) {
    ev.stopPropagation(); if (ev.preventDefault) { ev.preventDefault(); }
    fill = fill === 'fit' ? 'crop' : fill === 'crop' ? 'stretch' : 'fit';
    fillBtn.textContent = fill;
    window.__fill = fill;
    fit();
  };
  fillBtn.textContent = fill;
  window.__fill = fill;
  fillBtn.addEventListener('click', cycleFill, false);
  fillBtn.addEventListener('touchend', cycleFill, false);

  function hudUpdate() {
    var now = new Date().getTime();
    var fps = frames * 1000 / Math.max(1, now - last);
    hud.textContent = window.__mode + ' ' + Math.round(fps) + ' fps' +
      (CLICK_ON ? ' \\u00b7 taps ' + taps : ' \\u00b7 view only') +
      (INPUT_ON ? ' \\u00b7 ' + inState + ' ' + (lastInput || '-') + (gpApi ? ' gp' : '') : '') +
      (tapError ? ' \\u00b7 ' + tapError : '');
    if (now - last > 2000) {
      // tell the server what this screen really draws, for /health "viewers"
      if (window.__ws && window.__ws.readyState === 1) {
        window.__ws.send('f:' + fps.toFixed(1) + ',' + window.__mode);
      }
      frames = 0; last = now;
    }
  }
  window.setInterval(hudUpdate, 500);

  // ?mode= picks how frames arrive and are drawn, for comparing on a device:
  //   canvas  drawn on the canvas; the next frame is sent when this one is drawn (default)
  //   push    drawn on the canvas; the server sends frames as fast as the link takes them
  //   img     swapped <img> elements, pushed    pull  swapped <img> elements, on request
  //   mjpeg   one multipart <img> stream, no WebSocket
  // With --tiles the server sends changed tiles only, which needs the canvas.
  function queryMode() {
    var q = location.search.substring(1).split('&'), i, p;
    for (i = 0; i < q.length; i++) { p = q[i].split('=');
      if (p[0] === 'mode' && /^(canvas|push|img|mjpeg|pull)$/.test(p[1])) return p[1]; }
    return 'canvas';
  }
  var wantedMode = TILES ? 'tiles' : queryMode();
  function mjpegFallback() {
    if (window.__mode === 'mjpeg') return;
    if (TILES) { window.__mode = 'tiles need WebSocket'; return; }
    window.__mode = 'mjpeg';
    var img = document.createElement('img'), stall;
    mediaEl = img;
    // Reconnect only after 10 s without a frame: the server repeats the last
    // frame every 3 s, so a healthy stream keeps pushing this timer back.
    function arm(ms) { window.clearTimeout(stall); stall = window.setTimeout(restart, ms); }
    function restart() { img.src = '/mjpeg?' + (new Date().getTime()); arm(10000); }
    img.onload = function () { frames++; window.__frames++; arm(10000); fit(); };
    img.onerror = function () { arm(1000); };  // not at once: a refusing server would be hammered
    restart(); document.getElementById('wrap').appendChild(img);
    canvas.style.display = 'none';
  }

  // Frames wait here to be decoded, one at a time. Whole frames: only the newest is
  // kept. Tiles: every tile of a batch is kept, since each covers a different area.
  var waiting = [];
  var asImg = wantedMode === 'img' || wantedMode === 'pull';
  var onRequest = wantedMode !== 'img' && wantedMode !== 'push';
  function askNext() {
    // On the socket open now: a decode can outlive the connection it came from.
    var cur = window.__ws;
    if (onRequest && cur && cur.readyState === 1) { cur.send('n'); }
  }
  function decodeNext() {
    window.__decoding = false;
    if (waiting.length) { decode(waiting.shift()); }
  }
  function drawn(last) {
    if (last) { frames++; window.__frames++; askNext(); }
    decodeNext();
  }
  function decode(data) {
    window.__decoding = true;
    var tile = null, head;
    if (TILES) {
      if (!data || data.byteLength < 3) { decodeNext(); return; }
      head = new Uint8Array(data, 0, 3);  // magic, tile index, tiles left in the batch
      if (head[0] !== 0x54) { decodeNext(); return; }
      tile = {idx: head[1], more: head[2]};
      data = new Uint8Array(data, 3);
    }
    var blob = new Blob([data], { type: 'image/jpeg' });
    var u = window.URL.createObjectURL(blob);
    var img = new Image();
    img.onload = function () {
      var resized, w, h;
      if (asImg) {
        // swap <img> elements; the previous one and its blob URL are freed
        var old = mediaEl;
        img.__url = u;
        document.getElementById('wrap').appendChild(img);
        canvas.style.display = 'none';
        mediaEl = img; fit();
        if (old && old !== canvas && old !== img) {
          if (old.__url) window.URL.revokeObjectURL(old.__url);
          if (old.parentNode) old.parentNode.removeChild(old);
        }
      } else {
        w = tile ? img.width * TILES[0] : img.width;
        h = tile ? img.height * TILES[1] : img.height;
        resized = canvas.width !== w || canvas.height !== h;
        if (resized) { canvas.width = w; canvas.height = h; }
        if (tile) {
          ctx.drawImage(img, (tile.idx % TILES[0]) * img.width,
                        Math.floor(tile.idx / TILES[0]) * img.height);
        } else { ctx.drawImage(img, 0, 0); }
        window.URL.revokeObjectURL(u);
        if (resized || mediaEl !== canvas) { mediaEl = canvas; fit(); }
      }
      drawn(!tile || !tile.more);
    };
    img.onerror = function () {
      window.URL.revokeObjectURL(u);
      drawn(!tile || !tile.more);
    };
    img.src = u;
  }
  if (wantedMode === 'mjpeg' || !window.WebSocket) { mjpegFallback(); } else {
    (function connect() {
      var ws;
      var gotMessage = false;
      var attempts = window.__wsAttempts || 0;
      window.__wsAttempts = attempts + 1;
      try { ws = new WebSocket(url); } catch (e) { mjpegFallback(); return; }
      window.__mode = wantedMode;
      ws.binaryType = 'arraybuffer';
      ws.onopen = function () {
        hud.textContent = window.__mode + ' open'; window.__ws = ws;
        waiting = [];  // from the connection before; the server starts this one afresh
        if (onRequest) { ws.send('pull'); }
      };
      ws.onmessage = function (ev) {
        if (!gotMessage) { gotMessage = true; window.__wsAttempts = 0; }
        if (typeof ev.data === 'string') { return; }
        if (TILES) { waiting.push(ev.data); } else { waiting = [ev.data]; }
        if (!window.__decoding) { decodeNext(); }
      };
      ws.onclose = function () {
        // tiles have no MJPEG form, so there the socket is simply retried
        if (!TILES && !gotMessage && attempts >= 3) { mjpegFallback(); return; }
        hud.textContent = 'reconnecting...';
        window.setTimeout(connect, 1000);
      };
      ws.onerror = function () { hud.textContent = 'error'; };
    })();
  }

  // ---- fullscreen toggle (its own button: body taps are clicks on the Mac) ----
  function fullscreen(ev) {
    ev.stopPropagation(); if (ev.preventDefault) { ev.preventDefault(); }
    var el = document.documentElement;
    if (el.requestFullscreen) { el.requestFullscreen(); }
    else if (el.webkitRequestFullscreen) { el.webkitRequestFullscreen(); }
  }
  document.getElementById('fs').addEventListener('click', fullscreen, false);
  document.getElementById('fs').addEventListener('touchend', fullscreen, false);

  // ---- tap-to-click: tap only. No drag, no hover, no right click, no keys. ----
  function flash(cx, cy) {
    var d = document.createElement('div');
    d.className = 'dot';
    d.style.left = cx + 'px';
    d.style.top = cy + 'px';
    document.body.appendChild(d);
    window.setTimeout(function () {
      if (d.parentNode) { d.parentNode.removeChild(d); }
    }, 220);
  }

  function sendTap(fx, fy) {
    var xhr = new XMLHttpRequest();
    xhr.open('POST', '/click', true);
    xhr.setRequestHeader('Content-Type', 'application/json');
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) return;
      if (xhr.status === 200 || xhr.status === 429) { tapError = ''; return; }
      var msg = 'tap failed (' + xhr.status + ')';
      try { msg = JSON.parse(xhr.responseText).error || msg; } catch (e) {}
      tapError = msg;
    };
    xhr.send(JSON.stringify({
      x: Math.round(fx), y: Math.round(fy), secret: CLICK_SECRET
    }));
    taps++;
    window.__taps++;
  }

  function tapAt(ev) {
    if (!mediaEl) return;
    var t = (ev.changedTouches && ev.changedTouches[0]) || ev;
    if (typeof t.clientX !== 'number') return;
    var rect = mediaEl.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    // letterboxed element -> frame pixels (the element box is exactly the image)
    var fw = mediaEl.naturalWidth || mediaEl.width;
    var fh = mediaEl.naturalHeight || mediaEl.height;
    if (!fw || !fh) return;
    var fx = (t.clientX - rect.left) * (fw / rect.width);
    var fy = (t.clientY - rect.top) * (fh / rect.height);
    if (fx < 0 || fy < 0 || fx > fw || fy > fh) return;
    sendTap(fx, fy);
    flash(t.clientX, t.clientY);
  }

  if (CLICK_ON) {
    var lastTouch = -500;
    var onTap = function (ev) {
      var target = ev.target;
      while (target) {
        if (/(^| )ui( |$)/.test(target.className || '')) { return; }  // buttons, pad
        target = target.parentNode;
      }
      var now = new Date().getTime();
      if (ev.type === 'touchend') {
        lastTouch = now;
      } else if (now - lastTouch < 500) {
        return;  // swallow the synthetic click after touch
      }
      tapAt(ev);
      if (ev.preventDefault) { ev.preventDefault(); }
    };
    document.body.addEventListener('touchend', onTap, false);
    document.body.addEventListener('click', onTap, false);
  }

  // ---- Joy-Con / keyboard / touch-pad input -> Mac keys (--keys) ----
  // Every source reduces to a name ('up', 'btn-a', 'w', 'k113'...); the server
  // maps names to Mac keys and ignores anything outside its keymap. A name is
  // down while any source holds it, and held names are re-sent every 500 ms so
  // the server can release keys whose key-up was lost.
  if (INPUT_ON) {
    var held = {}, inWs = null, inReady = false;
    var anyHeld = function (name) {
      var h = held[name], s;
      for (s in h) { if (h.hasOwnProperty(s)) { return true; } }
      return false;
    };
    // Switch keyboard (--text): the applet opens it for a focused text input.
    // While the box is open the Joy-Cons belong to the browser, not the Mac.
    var kbOpen = false, kbToggled = 0, kbin = document.getElementById('kbin');
    var kbbar = document.getElementById('kbbar');
    var openKb = function () {
      if (!TEXT_ON || kbOpen) { return; }
      releaseAll();
      kbOpen = true;
      window.__kbOpen = true;
      kbbar.style.display = 'block';
      kbin.value = '';
      kbin.focus();
      probe['kb-opened'] = (probe['kb-opened'] || 0) + 1;
      if (document.activeElement === kbin) { probe['kb-focused'] = (probe['kb-focused'] || 0) + 1; }
    };
    var closeKb = function () {
      kbOpen = false;
      window.__kbOpen = false;
      kbbar.style.display = 'none';
      kbin.blur();
    };
    var sendText = function () {
      if (kbin.value && inReady) {
        probe['kb-sent'] = (probe['kb-sent'] || 0) + 1;
        inWs.send('t:' + kbin.value);
        kbin.value = '';
      }
    };
    var press = function (src, name, down) {
      if (TEXT_ON && name === 'btn-minus') {
        // debounced: blur and releaseAll make a still-held button look pressed again
        var at = new Date().getTime();
        if (down && at - kbToggled > 500) {
          kbToggled = at;
          if (kbOpen) { closeKb(); } else { openKb(); }
        }
        return;
      }
      if (kbOpen && down) { return; }
      var was = anyHeld(name);
      if (down) { if (!held[name]) { held[name] = {}; } held[name][src] = true; }
      else if (held[name]) { delete held[name][src]; }
      var now = anyHeld(name);
      if (now === was) { return; }
      lastInput = src + ' ' + name + (now ? '+' : '-');
      window.__lastInput = lastInput;
      if (inReady) { inWs.send((now ? 'd:' : 'u:') + name); }
    };
    var releaseAll = function () {
      var name, s;
      for (name in held) { if (held.hasOwnProperty(name)) {
        for (s in held[name]) { if (held[name].hasOwnProperty(s)) { press(s, name, false); } } } }
      padHeld = {};  // or the next press of a released input would be ignored
    };
    // probe: which events does the browser deliver at all? Joy-Cons may drive
    // its own pointer or scrolling instead of sending keys.
    var probe = {}, probeSent = {};
    var probeCount = function (ev) { probe[ev.type] = (probe[ev.type] || 0) + 1; };
    var PROBED = ['keydown', 'keyup', 'keypress', 'mousemove', 'mousedown', 'mouseup', 'click',
                  'contextmenu', 'wheel', 'mousewheel', 'scroll', 'touchstart', 'touchend',
                  'focus', 'blur', 'gamepadconnected', 'gamepaddisconnected'], pn;
    for (pn = 0; pn < PROBED.length; pn++) { window.addEventListener(PROBED[pn], probeCount, true); }
    window.setInterval(function () {
      var name, pads, i, n = 0;
      if (!inReady) { return; }
      for (name in held) { if (held.hasOwnProperty(name) && anyHeld(name)) { inWs.send('d:' + name); } }
      probe['viewport-w'] = window.innerWidth;
      probe['viewport-h'] = window.innerHeight;
      if (gpApi) {
        pads = navigator.getGamepads ? navigator.getGamepads() : navigator.webkitGetGamepads();
        for (i = 0; pads && i < pads.length; i++) { if (pads[i]) { n++; } }
        probe['gamepads-connected'] = n;
      } else { probe['no-gamepad-api'] = 1; }
      for (name in probe) { if (probe.hasOwnProperty(name) && probe[name] !== probeSent[name]) {
        probeSent[name] = probe[name];
        inWs.send('p:' + name + '=' + probe[name]);
      } }
    }, 500);
    // The Mac's arrow is a few pixels tall here and games may hide it, so mark where
    // the right stick put the pointer. Fades when the stick rests.
    var ptr = document.getElementById('ptr'), ptrTimer = null;
    var showPointer = function (pos) {
      var c = pos.split(','), r = mediaEl && mediaEl.getBoundingClientRect();
      if (!r || !r.width) { return; }
      // a pointer in cropped-off area sticks to the screen edge rather than vanishing
      ptr.style.left = Math.max(0, Math.min(window.innerWidth, r.left + c[0] * r.width)) + 'px';
      ptr.style.top = Math.max(0, Math.min(window.innerHeight, r.top + c[1] * r.height)) + 'px';
      ptr.style.display = 'block';
      window.__ptr = pos;
      window.clearTimeout(ptrTimer);
      ptrTimer = window.setTimeout(function () { ptr.style.display = 'none'; }, 2500);
    };
    var inBadSecret = false;
    var inputConnect = function () {
      try { inWs = new WebSocket(wsBase + '/input'); } catch (e) { inState = 'keys: no ws'; return; }
      inWs.onopen = function () { inWs.send('auth:' + CLICK_SECRET); };
      inWs.onmessage = function (ev) {
        var t = String(ev.data);
        if (t === 'ok') { inReady = true; inState = 'keys'; probeSent = {}; return; }
        if (t === 'kb') { openKb(); return; }
        if (t.indexOf('c:') === 0) { showPointer(t.substring(2)); return; }
        if (t.indexOf('err:') === 0) {
          tapError = t.substring(4);
          if (tapError === 'bad secret') { inBadSecret = true; }
        }
      };
      inWs.onclose = function () {
        inReady = false;
        if (inBadSecret) { inState = 'keys: bad secret'; return; }
        inState = 'keys...';
        window.setTimeout(inputConnect, 1000);
      };
    };
    inputConnect();
    window.addEventListener('blur', releaseAll, false);

    // keyboard events: what the Joy-Cons (or a USB keyboard) deliver to the page
    var KEYS = {8: 'backspace', 9: 'tab', 13: 'enter', 16: 'shift', 27: 'escape',
                32: 'space', 37: 'dpad-left', 38: 'dpad-up', 39: 'dpad-right', 40: 'dpad-down'};
    var keyName = function (ev) {
      var c = ev.keyCode || ev.which || 0;
      if (KEYS[c]) { return KEYS[c]; }
      if ((c >= 65 && c <= 90) || (c >= 48 && c <= 57)) { return String.fromCharCode(c).toLowerCase(); }
      return 'k' + c;
    };
    var padSeen = false;
    var keyEvent = function (ev, down) {
      if (ev.target === kbin) { return; }  // typing belongs to the text box
      var name = keyName(ev);
      // In its select mode the applet also turns A into Enter; the gamepad
      // already reports A, so forwarding both would press two Mac keys.
      if (!(padSeen && name === 'enter')) { press('key', name, down); }
      if (ev.preventDefault) { ev.preventDefault(); }
    };
    document.addEventListener('keydown', function (ev) { keyEvent(ev, true); }, false);
    document.addEventListener('keyup', function (ev) { keyEvent(ev, false); }, false);

    // Gamepad API, if this browser has it (standard mapping, Nintendo labels)
    var BTN = ['btn-b', 'btn-a', 'btn-y', 'btn-x', 'btn-l', 'btn-r', 'btn-zl', 'btn-zr',
               'btn-minus', 'btn-plus', 'btn-lstick', 'btn-rstick',
               'dpad-up', 'dpad-down', 'dpad-left', 'dpad-right'];
    var padHeld = {};
    var STICK_DEAD = 0.15, STICK_SPEED = 900;  // full tilt: points per second on the Mac
    var sticks = {};  // per gamepad, so a second pad at rest can't cancel the first
    var pointerStick = function (pad, rx, ry) {
      var now = new Date().getTime(), mag, dx, dy, dt;
      var st = sticks[pad] || (sticks[pad] = {x: 0, y: 0, t: now});
      dt = Math.min(now - st.t, 100) / 1000;
      st.t = now;
      if (kbOpen) { st.x = 0; st.y = 0; return; }
      if (typeof rx !== 'number' || typeof ry !== 'number') { return; }
      mag = Math.sqrt(rx * rx + ry * ry);
      if (mag < STICK_DEAD) { st.x = 0; st.y = 0; return; }
      probe['right-stick'] = (probe['right-stick'] || 0) + 1;
      // squared response: small tilts aim precisely, full tilt crosses the screen.
      // Fractions carry over so a slow tilt still moves.
      st.x += rx * mag * STICK_SPEED * dt;
      st.y += ry * mag * STICK_SPEED * dt;
      dx = st.x < 0 ? Math.ceil(st.x) : Math.floor(st.x);
      dy = st.y < 0 ? Math.ceil(st.y) : Math.floor(st.y);
      st.x -= dx; st.y -= dy;
      if ((dx || dy) && inReady) { inWs.send('m:' + dx + ',' + dy); }
    };
    var padSet = function (src, name, on) {
      if (on === !!padHeld[src + name]) { return; }
      padHeld[src + name] = on;
      press(src, name, on);
    };
    if (gpApi) {
      window.setInterval(function () {
        var pads = navigator.getGamepads ? navigator.getGamepads() : navigator.webkitGetGamepads();
        var i, b, p, v, ax;
        for (i = 0; pads && i < pads.length; i++) {
          p = pads[i];
          if (!p) { continue; }
          padSeen = true;
          probe['gamepad-buttons'] = p.buttons.length;
          probe['gamepad-axes'] = (p.axes || []).length;
          for (b = 0; b < p.buttons.length; b++) {
            v = p.buttons[b];
            padSet('pad' + i, BTN[b] || ('pad-b' + b), typeof v === 'object' ? v.pressed : v > 0.5);
          }
          ax = p.axes || [];
          padSet('stick' + i, 'left', ax[0] < -0.5); padSet('stick' + i, 'right', ax[0] > 0.5);
          padSet('stick' + i, 'up', ax[1] < -0.5); padSet('stick' + i, 'down', ax[1] > 0.5);
          pointerStick(i, ax[2], ax[3]);
        }
      }, 33);
    }

    // on-screen touch pad: stick (8-way) + A/B/X/Y
    var pad = document.getElementById('pad'), padbtn = document.getElementById('padbtn');
    var stick = document.getElementById('stick'), knob = document.getElementById('knob');
    padbtn.style.display = 'block';
    var togglePad = function (ev) {
      ev.stopPropagation(); if (ev.preventDefault) { ev.preventDefault(); }
      var show = pad.style.display !== 'block';
      pad.style.display = show ? 'block' : 'none';
      if (!show) { releaseAll(); }
    };
    padbtn.addEventListener('click', togglePad, false);
    padbtn.addEventListener('touchend', togglePad, false);

    if (TEXT_ON) {
      var kbd = document.getElementById('kbd');
      var kbOpenEv = function (ev) {
        ev.stopPropagation(); if (ev.preventDefault) { ev.preventDefault(); }
        openKb();
      };
      kbd.style.display = 'block';
      kbd.addEventListener('click', kbOpenEv, false);
      kbd.addEventListener('touchend', kbOpenEv, false);
      kbbar.addEventListener('submit', function (ev) {
        ev.preventDefault(); sendText(); closeKb();
      }, false);
      // the applet's keyboard returns its text as a change, so the box is done
      kbin.addEventListener('change', function () {
        if (kbin.value) { sendText(); closeKb(); }
      }, false);
      var kbno = document.getElementById('kbno');
      var kbDiscard = function () { kbin.value = ''; };  // before blur can fire change
      kbno.addEventListener('mousedown', kbDiscard, false);
      kbno.addEventListener('touchstart', kbDiscard, false);
      kbno.addEventListener('click', function (ev) {
        ev.preventDefault(); kbin.value = ''; closeKb();
      }, false);
    }

    var stickId = null, stickX = 0, stickY = 0;
    var stickMove = function (x, y) {
      var dx = x - stickX, dy = y - stickY, dz = 18;
      padSet('touch', 'up', dy < -dz); padSet('touch', 'down', dy > dz);
      padSet('touch', 'left', dx < -dz); padSet('touch', 'right', dx > dz);
      var dist = Math.sqrt(dx * dx + dy * dy), m = dist > 50 ? 50 / dist : 1;
      knob.style.left = Math.round(50 + dx * m) + 'px';
      knob.style.top = Math.round(50 + dy * m) + 'px';
    };
    var stickStart = function (x, y, id) {
      var r = stick.getBoundingClientRect();
      stickId = id; stickX = r.left + r.width / 2; stickY = r.top + r.height / 2;
      stickMove(x, y);
    };
    var stickEnd = function () { stickId = null; stickMove(stickX, stickY); };
    var findTouch = function (ev) {
      var i, t = ev.changedTouches || [];
      for (i = 0; i < t.length; i++) { if (t[i].identifier === stickId) { return t[i]; } }
      return null;
    };
    stick.addEventListener('touchstart', function (ev) {
      var t = ev.changedTouches[0];
      stickStart(t.clientX, t.clientY, t.identifier);
      ev.preventDefault(); ev.stopPropagation();
    }, false);
    document.addEventListener('touchmove', function (ev) {
      var t = stickId !== null && findTouch(ev);
      if (t) { stickMove(t.clientX, t.clientY); }
      if (ev.preventDefault) { ev.preventDefault(); }
    }, false);
    var stickTouchEnd = function (ev) { if (stickId !== null && findTouch(ev)) { stickEnd(); } };
    document.addEventListener('touchend', stickTouchEnd, false);
    document.addEventListener('touchcancel', stickTouchEnd, false);
    stick.addEventListener('mousedown', function (ev) {
      stickStart(ev.clientX, ev.clientY, 'mouse'); ev.preventDefault(); ev.stopPropagation();
    }, false);
    document.addEventListener('mousemove', function (ev) {
      if (stickId === 'mouse') { stickMove(ev.clientX, ev.clientY); }
    }, false);
    document.addEventListener('mouseup', function () { if (stickId === 'mouse') { stickEnd(); } }, false);

    var bindBtn = function (el) {
      var name = el.getAttribute('data-btn');
      var on = function (ev) {
        padSet('touch', name, true); el.className = 'pb ui on';
        ev.preventDefault(); ev.stopPropagation();
      };
      var off = function (ev) {
        padSet('touch', name, false); el.className = 'pb ui';
        ev.preventDefault(); ev.stopPropagation();
      };
      el.addEventListener('touchstart', on, false);
      el.addEventListener('touchend', off, false);
      el.addEventListener('touchcancel', off, false);
      el.addEventListener('mousedown', on, false);
      el.addEventListener('mouseup', off, false);
      el.addEventListener('mouseleave', off, false);
    };
    var pbs = pad.getElementsByTagName('div'), pi;
    for (pi = 0; pi < pbs.length; pi++) {
      if (pbs[pi].getAttribute('data-btn')) { bindBtn(pbs[pi]); }
    }
  }
})();
</script>
</body></html>
"""


def render_viewer(click_enabled: bool, secret: str, input_enabled: bool = False,
                  text_enabled: bool = False, fill: str = "fit",
                  tiles: tuple[int, int] | None = None) -> bytes:
    """Inject the click/input flags and secret into the static page (JS literals, JSON-escaped)."""
    literal = json.dumps(secret if click_enabled or input_enabled else "")
    literal = (literal.replace("<", "\\u003c").replace(">", "\\u003e")
               .replace("&", "\\u0026"))
    return (VIEWER_HTML
            .replace(b"__CLICK_ON__", b"true" if click_enabled else b"false")
            .replace(b"__INPUT_ON__", b"true" if input_enabled else b"false")
            .replace(b"__TEXT_ON__", b"true" if input_enabled and text_enabled else b"false")
            .replace(b"__FILL__", json.dumps(fill).encode())
            .replace(b"__TILES__", json.dumps(list(tiles) if tiles else None).encode())
            .replace(b"__CLICK_SECRET__", literal.encode()))


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Width/height from a JPEG's SOF marker (enough for coordinate mapping)."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    i = 2
    n = len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                      0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return (w, h) if w and h else None
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if seg < 2:
            return None
        i += 2 + seg
    return None


@functools.lru_cache(maxsize=1)
def _coregraphics():
    """CoreGraphics via ctypes (macOS only), or None. Keeps the script stdlib-only."""
    if sys.platform != "darwin":
        return None
    import ctypes
    import ctypes.util

    class CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    class CGSize(ctypes.Structure):
        _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

    class CGRect(ctypes.Structure):
        _fields_ = [("origin", CGPoint), ("size", CGSize)]

    try:
        cg = ctypes.CDLL(ctypes.util.find_library("CoreGraphics") or
                         "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation") or
                         "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    except OSError:
        return None
    cg.CGGetActiveDisplayList.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                          ctypes.POINTER(ctypes.c_uint32)]
    cg.CGGetActiveDisplayList.restype = ctypes.c_int32
    cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
    cg.CGDisplayBounds.restype = CGRect
    cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint, ctypes.c_uint32]
    cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
    cg.CGEventCreate.argtypes = [ctypes.c_void_p]
    cg.CGEventCreate.restype = ctypes.c_void_p
    cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
    cg.CGEventGetLocation.restype = CGPoint
    cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
    cg.CGEventSetIntegerValueField.restype = None
    cg.CGEventKeyboardSetUnicodeString.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                                   ctypes.POINTER(ctypes.c_uint16)]
    cg.CGEventKeyboardSetUnicodeString.restype = None
    cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
    cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cg.CGEventPost.restype = None
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None
    return SimpleNamespace(cg=cg, cf=cf, CGPoint=CGPoint, ctypes=ctypes)


def mac_displays() -> list[dict]:
    """Active displays in AVFoundation "Capture screen N" order.

    ffmpeg's avfoundation input numbers screens in CGGetActiveDisplayList order,
    so entry N here is "Capture screen N". Bounds are global points with a
    top-left origin — exactly what CGEvent expects.
    """
    q = _coregraphics()
    if q is None:
        return []
    ids = (q.ctypes.c_uint32 * 16)()
    count = q.ctypes.c_uint32(0)
    if q.cg.CGGetActiveDisplayList(16, ids, q.ctypes.byref(count)) != 0:
        return []
    out = []
    for i in range(count.value):
        b = q.cg.CGDisplayBounds(ids[i])
        out.append({"screen": i, "id": ids[i],
                    "origin": (int(b.origin.x), int(b.origin.y)),
                    "size": (int(b.size.width), int(b.size.height))})
    return out


ACCESSIBILITY_HELP = ("grant Accessibility to the app that launched the server: System Settings "
                      "> Privacy & Security > Accessibility > enable Terminal (or your terminal), "
                      "then quit and reopen it")


_ax_checked: list = [float("-inf"), None]  # when, and what AXIsProcessTrusted said
_ax_lock = threading.Lock()


@functools.lru_cache(maxsize=1)
def _ax_libs():
    """ApplicationServices + CoreFoundation via ctypes (macOS only), or None."""
    if sys.platform != "darwin":
        return None
    import ctypes
    try:
        ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/"
                         "ApplicationServices")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    except OSError:
        return None
    ax.AXIsProcessTrusted.restype = ctypes.c_bool
    ax.AXIsProcessTrustedWithOptions.restype = ctypes.c_bool
    ax.AXIsProcessTrustedWithOptions.argtypes = [ctypes.c_void_p]
    ax.AXUIElementCreateApplication.restype = ctypes.c_void_p
    ax.AXUIElementCreateApplication.argtypes = [ctypes.c_int32]
    ax.AXUIElementSetMessagingTimeout.argtypes = [ctypes.c_void_p, ctypes.c_float]
    ax.AXUIElementCopyAttributeValue.restype = ctypes.c_int32
    ax.AXUIElementCopyAttributeValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                                 ctypes.POINTER(ctypes.c_void_p)]
    cf.CFDictionaryCreate.restype = ctypes.c_void_p
    cf.CFDictionaryCreate.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                      ctypes.POINTER(ctypes.c_void_p), ctypes.c_long,
                                      ctypes.c_void_p, ctypes.c_void_p]
    cf.CFStringCreateWithCString.restype = ctypes.c_void_p
    cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    return SimpleNamespace(ax=ax, cf=cf, ctypes=ctypes)


def accessibility_trusted(prompt: bool = False) -> bool | None:
    """macOS: may this process post input events? None off macOS.

    Without the permission macOS drops synthesized clicks silently, so this is
    the only way to tell "clicked" from "nothing happened". With prompt=True
    macOS shows its own dialog offering to open the Accessibility settings.
    """
    if sys.platform != "darwin":
        return None
    now = time.monotonic()
    if not prompt:
        with _ax_lock:
            if now - _ax_checked[0] < 1.0:
                # asked on every key press and pointer move (30 a second): one real
                # check a second is enough, and a newly granted permission still shows up
                return _ax_checked[1]
    libs = _ax_libs()
    if libs is None:
        return None
    ax, cf, ctypes = libs.ax, libs.cf, libs.ctypes
    try:
        if not prompt:
            trusted = bool(ax.AXIsProcessTrusted())
            with _ax_lock:
                _ax_checked[:] = now, trusted
            return trusted
        keys = (ctypes.c_void_p * 1)(ctypes.c_void_p.in_dll(ax, "kAXTrustedCheckOptionPrompt").value)
        values = (ctypes.c_void_p * 1)(ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue").value)
        options = cf.CFDictionaryCreate(
            None, keys, values, 1,
            ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")),
            ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryValueCallBacks")))
        if not options:
            return None
        try:
            return bool(ax.AXIsProcessTrustedWithOptions(options))
        finally:
            cf.CFRelease(options)
    except (OSError, ValueError, AttributeError):
        return None


def quartz_click(px: int, py: int) -> None:
    """One left click at global point (px, py) via CGEvent (needs Accessibility)."""
    q = _coregraphics()
    if q is None:
        raise OSError("CoreGraphics unavailable")
    point = q.CGPoint(px, py)
    # move, down, up: the move makes hover-sensitive targets see the pointer first
    for kind in (5, 1, 2):  # kCGEventMouseMoved, LeftMouseDown, LeftMouseUp
        event = q.cg.CGEventCreateMouseEvent(None, kind, point, 0)
        if not event:
            raise OSError("CGEventCreateMouseEvent failed")
        q.cg.CGEventPost(0, event)  # kCGHIDEventTap
        q.cf.CFRelease(event)


# macOS virtual keycodes (Carbon kVK_*) for the keys a keymap may target.
# Command and Caps Lock are left out on purpose: a stray Cmd+Q is not a game input.
MAC_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "o": 31, "u": 32,
    "i": 34, "p": 35, "l": 37, "j": 38, "k": 40, "n": 45, "m": 46,
    "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22, "7": 26, "8": 28, "9": 25, "0": 29,
    "minus": 27, "equal": 24, "bracketleft": 33, "bracketright": 30, "semicolon": 41,
    "quote": 39, "comma": 43, "period": 47, "slash": 44, "backslash": 42, "grave": 50,
    "return": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53,
    "shift": 56, "ctrl": 59, "option": 58,
    "left": 123, "right": 124, "down": 125, "up": 126,
}

# Keymap targets that are mouse buttons rather than keys (CGMouseButton numbers).
MOUSE_BUTTONS = {"mouse-left": 0, "mouse-right": 1}

# Viewer input names -> Mac keys. up/left/down/right come from the left stick
# or touch pad (WASD); dpad-* come from the D-pad or USB arrow keys (arrow
# keys); btn-* are Joy-Con/touch buttons; plain letters and digits come from a
# USB keyboard on the Switch. Override with --keymap.
DEFAULT_KEYMAP = {
    "up": "w", "left": "a", "down": "s", "right": "d",
    "dpad-up": "up", "dpad-left": "left", "dpad-down": "down", "dpad-right": "right",
    "btn-a": "space", "btn-b": "e", "btn-x": "f", "btn-y": "r",
    "btn-l": "q", "btn-r": "tab", "btn-zl": "shift", "btn-zr": "mouse-left",
    "btn-rstick": "mouse-left",
    "btn-plus": "escape", "btn-minus": "m",
    "enter": "return", "space": "space", "escape": "escape", "tab": "tab",
    "backspace": "delete", "shift": "shift",
    **{c: c for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
}


def parse_keymap(specs: list[str]) -> dict[str, str]:
    """Merge 'name=key[,name=key]' specs over DEFAULT_KEYMAP; key 'none' unmaps."""
    keymap = dict(DEFAULT_KEYMAP)
    for spec in specs:
        for item in filter(None, (p.strip() for p in spec.split(","))):
            name, sep, key = item.partition("=")
            name, key = name.strip().lower(), key.strip().lower()
            if not sep or not name:
                raise SystemExit(f"--keymap: expected name=key, got {item!r}")
            if key == "none":
                keymap.pop(name, None)
            elif key in MAC_KEYCODES or key in MOUSE_BUTTONS:
                keymap[name] = key
            else:
                raise SystemExit(f"--keymap: unknown Mac key {key!r} "
                                 f"(known: {', '.join(sorted([*MAC_KEYCODES, *MOUSE_BUTTONS]))})")
    return keymap


def quartz_key(code: int, down: bool) -> None:
    """Post one key down/up via CGEvent (needs Accessibility, like clicks)."""
    q = _coregraphics()
    if q is None:
        raise OSError("CoreGraphics unavailable")
    event = q.cg.CGEventCreateKeyboardEvent(None, code, down)
    if not event:
        raise OSError("CGEventCreateKeyboardEvent failed")
    q.cg.CGEventPost(0, event)  # kCGHIDEventTap
    q.cf.CFRelease(event)


def _pointer_location(q):
    event = q.cg.CGEventCreate(None)
    if not event:
        raise OSError("CGEventCreate failed")
    location = q.cg.CGEventGetLocation(event)
    q.cf.CFRelease(event)
    return location


def quartz_mouse_button(button: int, down: bool) -> None:
    """Press or release a mouse button wherever the pointer is now."""
    q = _coregraphics()
    if q is None:
        raise OSError("CoreGraphics unavailable")
    # kCGEventLeftMouseDown/Up = 1/2, kCGEventRightMouseDown/Up = 3/4
    kind = (1 if down else 2) if button == 0 else (3 if down else 4)
    event = q.cg.CGEventCreateMouseEvent(None, kind, _pointer_location(q), button)
    if not event:
        raise OSError("CGEventCreateMouseEvent failed")
    q.cg.CGEventPost(0, event)
    q.cf.CFRelease(event)


def quartz_mouse_move(dx: int, dy: int, bounds: tuple[int, int, int, int] | None,
                      kind: int, button: int) -> tuple[float, float]:
    """Move the pointer by (dx, dy), staying inside bounds; returns where it ended up."""
    q = _coregraphics()
    if q is None:
        raise OSError("CoreGraphics unavailable")
    location = _pointer_location(q)
    x, y = location.x + dx, location.y + dy
    if bounds:
        bx, by, bw, bh = bounds
        x, y = min(max(x, bx), bx + bw - 1), min(max(y, by), by + bh - 1)
    event = q.cg.CGEventCreateMouseEvent(None, kind, q.CGPoint(x, y), button)
    if not event:
        raise OSError("CGEventCreateMouseEvent failed")
    # explicit deltas: a game that captures the pointer reads these, not the position
    q.cg.CGEventSetIntegerValueField(event, 4, dx)  # kCGMouseEventDeltaX
    q.cg.CGEventSetIntegerValueField(event, 5, dy)  # kCGMouseEventDeltaY
    q.cg.CGEventPost(0, event)
    q.cf.CFRelease(event)
    return x, y


MAX_TEXT = 1000  # characters per Switch keyboard submission


def clean_text(text: str) -> str:
    """Printable text only: no newline, tab or escape can act as a key press."""
    return "".join(c for c in text
                   if unicodedata.category(c) not in ("Cc", "Zl", "Zp"))[:MAX_TEXT]


def quartz_text(text: str) -> None:
    """Type text into the focused app as Unicode key events (needs Accessibility)."""
    q = _coregraphics()
    if q is None:
        raise OSError("CoreGraphics unavailable")
    chunks, chunk = [], []
    for char in text:  # a chunk boundary must not split a surrogate pair
        encoded = char.encode("utf-16-le")
        units = len(encoded) // 2
        if len(chunk) + units > 20:  # events carry at most 20 UTF-16 units
            chunks.append(chunk)
            chunk = []
        chunk.extend(int.from_bytes(encoded[i:i + 2], "little")
                     for i in range(0, len(encoded), 2))
    if chunk:
        chunks.append(chunk)
    for chunk in chunks:
        buf = (q.ctypes.c_uint16 * len(chunk))(*chunk)
        for down in (True, False):
            event = q.cg.CGEventCreateKeyboardEvent(None, 0, down)
            if not event:
                raise OSError("CGEventCreateKeyboardEvent failed")
            q.cg.CGEventKeyboardSetUnicodeString(event, len(chunk), buf)
            q.cg.CGEventPost(0, event)
            q.cf.CFRelease(event)
        time.sleep(0.01)


# ---- Linux input: X11 through the XTest extension (ctypes, like CoreGraphics above) ----
# Reaches X11 sessions and XWayland apps. Native Wayland apps ignore XTest events.

# Keymap targets -> X keysyms. The keycode is looked up per keyboard layout.
X11_KEYSYMS = {
    **{c: ord(c) for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
    "minus": 0x2D, "equal": 0x3D, "bracketleft": 0x5B, "bracketright": 0x5D,
    "semicolon": 0x3B, "quote": 0x27, "comma": 0x2C, "period": 0x2E, "slash": 0x2F,
    "backslash": 0x5C, "grave": 0x60,
    "return": 0xFF0D, "tab": 0xFF09, "space": 0x20, "delete": 0xFF08, "escape": 0xFF1B,
    "shift": 0xFFE1, "ctrl": 0xFFE3, "option": 0xFFE9,  # Shift_L, Control_L, Alt_L
    "left": 0xFF51, "up": 0xFF52, "right": 0xFF53, "down": 0xFF54,
}
_MAC_KEY_NAMES = {code: name for name, code in MAC_KEYCODES.items()}
X11_DISPLAY: list = [None]  # the X display to act on; None means $DISPLAY


def _linux() -> bool:
    return sys.platform.startswith("linux")


@functools.lru_cache(maxsize=1)
def _x11():
    """Xlib and XTest via ctypes, with an open display. OSError says why not."""
    import ctypes
    import ctypes.util
    try:
        x = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        xt = ctypes.CDLL(ctypes.util.find_library("Xtst") or "libXtst.so.6")
    except OSError as exc:
        raise OSError(f"X11 libraries not found ({exc}); install libx11-6 and libxtst6") from exc
    c_int, c_uint, c_ulong, c_void_p = ctypes.c_int, ctypes.c_uint, ctypes.c_ulong, ctypes.c_void_p
    int_p, ulong_p = ctypes.POINTER(c_int), ctypes.POINTER(c_ulong)
    for lib, name, restype, argtypes in (
            (x, "XInitThreads", c_int, []),
            (x, "XOpenDisplay", c_void_p, [ctypes.c_char_p]),
            (x, "XDefaultScreen", c_int, [c_void_p]),
            (x, "XDefaultRootWindow", c_ulong, [c_void_p]),
            (x, "XDisplayWidth", c_int, [c_void_p, c_int]),
            (x, "XDisplayHeight", c_int, [c_void_p, c_int]),
            (x, "XQueryPointer", c_int, [c_void_p, c_ulong, ulong_p, ulong_p, int_p, int_p,
                                         int_p, int_p, ctypes.POINTER(c_uint)]),
            (x, "XKeysymToKeycode", ctypes.c_ubyte, [c_void_p, c_ulong]),
            (x, "XkbKeycodeToKeysym", c_ulong, [c_void_p, ctypes.c_ubyte, c_int, c_int]),
            (x, "XDisplayKeycodes", c_int, [c_void_p, int_p, int_p]),
            (x, "XGetKeyboardMapping", ulong_p, [c_void_p, ctypes.c_ubyte, c_int, int_p]),
            (x, "XChangeKeyboardMapping", c_int, [c_void_p, c_int, c_int, ulong_p, c_int]),
            (x, "XFree", c_int, [c_void_p]),
            (x, "XFlush", c_int, [c_void_p]),
            (x, "XSync", c_int, [c_void_p, c_int]),
            (x, "XSetErrorHandler", c_void_p, [c_void_p]),
            (xt, "XTestQueryExtension", c_int, [c_void_p, int_p, int_p, int_p, int_p]),
            (xt, "XTestFakeKeyEvent", c_int, [c_void_p, c_uint, c_int, c_ulong]),
            (xt, "XTestFakeButtonEvent", c_int, [c_void_p, c_uint, c_int, c_ulong]),
            (xt, "XTestFakeMotionEvent", c_int, [c_void_p, c_int, c_int, c_int, c_ulong])):
        function = getattr(lib, name)
        function.restype, function.argtypes = restype, argtypes
    x.XInitThreads()
    name = X11_DISPLAY[0] or os.environ.get("DISPLAY")
    dpy = x.XOpenDisplay(name.encode() if name else None)
    if not dpy:
        raise OSError(f"cannot open X display {name or '(DISPLAY is not set)'}")
    unused = c_int()
    if not xt.XTestQueryExtension(dpy, unused, unused, unused, unused):
        raise OSError("the X server has no XTest extension")
    # Xlib's default handler ends the process on any protocol error
    handler = ctypes.CFUNCTYPE(c_int, c_void_p, c_void_p)(lambda display, event: 0)
    x.XSetErrorHandler(handler)
    return SimpleNamespace(x=x, xt=xt, dpy=dpy, screen=x.XDefaultScreen(dpy),
                           root=x.XDefaultRootWindow(dpy), lock=threading.Lock(),
                           ctypes=ctypes, handler=handler)


def x11_screen_size() -> tuple[int, int] | None:
    """The X screen's size in pixels, or None when there is no usable X display."""
    try:
        q = _x11()
    except OSError:
        return None
    with q.lock:
        return (q.x.XDisplayWidth(q.dpy, q.screen), q.x.XDisplayHeight(q.dpy, q.screen))


def _x11_pointer(q) -> tuple[int, int]:
    c = q.ctypes
    window, child, mask = c.c_ulong(), c.c_ulong(), c.c_uint()
    x, y, wx, wy = c.c_int(), c.c_int(), c.c_int(), c.c_int()
    q.x.XQueryPointer(q.dpy, q.root, c.byref(window), c.byref(child), c.byref(x), c.byref(y),
                      c.byref(wx), c.byref(wy), c.byref(mask))
    return x.value, y.value


def x11_click(px: int, py: int) -> None:
    """One left click at (px, py) on the X screen."""
    q = _x11()
    with q.lock:
        q.xt.XTestFakeMotionEvent(q.dpy, q.screen, int(px), int(py), 0)
        q.xt.XTestFakeButtonEvent(q.dpy, 1, True, 0)
        q.xt.XTestFakeButtonEvent(q.dpy, 1, False, 0)
        q.x.XFlush(q.dpy)


def x11_key(code: int, down: bool) -> None:
    """Press or release a key, named by its MAC_KEYCODES value like quartz_key."""
    q = _x11()
    keysym = X11_KEYSYMS.get(_MAC_KEY_NAMES.get(code))
    with q.lock:
        keycode = q.x.XKeysymToKeycode(q.dpy, keysym) if keysym else 0
        if not keycode:
            raise OSError("this keyboard layout has no such key")
        q.xt.XTestFakeKeyEvent(q.dpy, keycode, down, 0)
        q.x.XFlush(q.dpy)


def x11_mouse_button(button: int, down: bool) -> None:
    """Press or release a mouse button (0 left, 1 right) where the pointer is."""
    q = _x11()
    with q.lock:
        q.xt.XTestFakeButtonEvent(q.dpy, 1 if button == 0 else 3, down, 0)
        q.x.XFlush(q.dpy)


def x11_mouse_move(dx: int, dy: int, bounds: tuple[int, int, int, int] | None,
                   kind: int = 0, button: int = 0) -> tuple[float, float]:
    """Move the pointer by (dx, dy) inside bounds. X turns it into a drag by itself
    while a button is held, so kind and button (needed on macOS) are unused."""
    q = _x11()
    with q.lock:
        x, y = _x11_pointer(q)
        x, y = x + dx, y + dy
        if bounds:
            bx, by, bw, bh = bounds
            x, y = min(max(x, bx), bx + bw - 1), min(max(y, by), by + bh - 1)
        q.xt.XTestFakeMotionEvent(q.dpy, q.screen, x, y, 0)
        q.x.XFlush(q.dpy)
    return x, y


def _x11_keysym(char: str) -> int:
    """Latin-1 characters are their own keysym; the rest use the Unicode range."""
    point = ord(char)
    return point if 0x20 <= point <= 0x7E or 0xA0 <= point <= 0xFF else 0x01000000 | point


def _x11_spare_keycode(q) -> int:
    """A keycode with nothing on it, to borrow for characters the layout lacks."""
    c = q.ctypes
    low, high, per = c.c_int(), c.c_int(), c.c_int()
    q.x.XDisplayKeycodes(q.dpy, c.byref(low), c.byref(high))
    count = high.value - low.value + 1
    table = q.x.XGetKeyboardMapping(q.dpy, low.value, count, c.byref(per))
    if not table:
        raise OSError("cannot read the X keyboard mapping")
    try:
        for index in range(count - 1, -1, -1):
            if not any(table[index * per.value + i] for i in range(per.value)):
                return low.value + index
    finally:
        q.x.XFree(table)
    raise OSError("no spare keycode on this keyboard for typing text")


def x11_text(text: str) -> None:
    """Type text into the focused window.

    A character the layout has is typed with its own key (and Shift if it sits
    on the shifted level). Any other is put on a spare keycode for a moment,
    the way xdotool does it.
    """
    q = _x11()
    c = q.ctypes

    def remap(keycode: int, keysym: int) -> None:
        q.x.XChangeKeyboardMapping(q.dpy, keycode, 1, (c.c_ulong * 1)(keysym), 1)
        q.x.XSync(q.dpy, False)
        time.sleep(X11_REMAP_S)  # applications have to take in the new mapping first

    with q.lock:
        shift = q.x.XKeysymToKeycode(q.dpy, X11_KEYSYMS["shift"])
        spare = None
        try:
            for char in text:
                keysym = _x11_keysym(char)
                keycode = q.x.XKeysymToKeycode(q.dpy, keysym)
                level = next((l for l in (0, 1) if keycode and keycode != spare
                              and q.x.XkbKeycodeToKeysym(q.dpy, keycode, 0, l) == keysym), None)
                if level is None:
                    if spare is None:
                        spare = _x11_spare_keycode(q)
                    remap(spare, keysym)
                    keycode, level = spare, 0
                if level and shift:
                    q.xt.XTestFakeKeyEvent(q.dpy, shift, True, 0)
                q.xt.XTestFakeKeyEvent(q.dpy, keycode, True, 0)
                q.xt.XTestFakeKeyEvent(q.dpy, keycode, False, 0)
                if level and shift:
                    q.xt.XTestFakeKeyEvent(q.dpy, shift, False, 0)
                q.x.XSync(q.dpy, False)
                if keycode == spare:
                    time.sleep(X11_REMAP_S)  # before the key is borrowed for the next one
        finally:
            if spare is not None:
                remap(spare, 0)


X11_REMAP_S = 0.02


def _frontmost_pid() -> int | None:
    """The frontmost app's pid. lsappinfo, as NSWorkspace goes stale without a run loop."""
    try:
        front = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True,
                               timeout=1).stdout.strip()
        info = subprocess.run(["lsappinfo", "info", "-only", "pid", front], capture_output=True,
                              text=True, timeout=1).stdout
        match = re.search(r'\bpid"?\s*=\s*(\d+)', info)  # format varies by macOS version
        return int(match.group(1)) if match else None
    except (OSError, subprocess.SubprocessError):
        return None


def focused_text_field() -> bool | None:
    """Is a non-password text field focused on the Mac? None if that can't be read.

    Only sees fields exposed through Accessibility: games drawing their own text
    boxes never match. Password fields don't count, because the Switch keyboard's
    text would cross the LAN over plain HTTP.
    """
    libs = _ax_libs()
    if libs is None:
        return None
    ax, cf, ctypes = libs.ax, libs.cf, libs.ctypes
    utf8 = 0x08000100

    def copy(element, name: bytes):
        key = cf.CFStringCreateWithCString(None, name, utf8)
        if not key:
            return None
        value = ctypes.c_void_p()
        err = ax.AXUIElementCopyAttributeValue(element, key, ctypes.byref(value))
        cf.CFRelease(key)
        return value.value if err == 0 else None

    def text(element, name: bytes) -> str:
        value = copy(element, name)
        if not value:
            return ""
        buf = ctypes.create_string_buffer(128)
        ok = cf.CFStringGetCString(value, buf, 128, utf8)
        cf.CFRelease(value)
        return buf.value.decode() if ok else ""

    pid = _frontmost_pid()
    if pid is None:
        return None
    # ask the app itself: the system-wide element fails with -25204 on macOS 27
    app = ax.AXUIElementCreateApplication(pid)
    if not app:
        return None
    ax.AXUIElementSetMessagingTimeout(app, 0.25)  # a hung app must not stall us
    focused = copy(app, b"AXFocusedUIElement")
    cf.CFRelease(app)
    if not focused:
        return False
    role, subrole = text(focused, b"AXRole"), text(focused, b"AXSubrole")
    cf.CFRelease(focused)
    return role in ("AXTextField", "AXTextArea", "AXComboBox") and subrole != "AXSecureTextField"


class KeyInjector:
    """Joy-Con/touch input -> held Mac keys and pointer motion, restricted to a keymap.

    The viewer re-sends "down" for every held input twice a second; an input
    not refreshed within hold_s is released. A dropped Wi-Fi link or a closed
    applet therefore cannot leave W held down on the Mac.
    """

    MAX_MOVE = 400  # points per message; a viewer can't fling the pointer further

    def __init__(self, keymap: dict[str, str], dry_run: bool, hold_s: float = 1.5,
                 poster=None, button_poster=None, mover=None,
                 bounds: tuple[int, int, int, int] | None = None,
                 text_enabled: bool = False, text_poster=None, focus_check=None,
                 focus_delay_s: float = 0.25, geometry: "Clicker | None" = None):
        self.geometry = geometry  # the pointer's bounds follow this Clicker's display
        self.keymap = keymap
        self.dry_run = dry_run
        self.hold_s = hold_s
        self.poster = poster or (x11_key if _linux() else quartz_key)
        self.button_poster = button_poster or (x11_mouse_button if _linux()
                                               else quartz_mouse_button)
        self.mover = mover or (x11_mouse_move if _linux() else quartz_mouse_move)
        self.bounds = bounds
        self.last_pointer: tuple[float, float] | None = None
        self.text_enabled = text_enabled
        self.text_poster = text_poster or (x11_text if _linux() else quartz_text)
        self.focus_check = focus_check or focused_text_field
        self.focus_delay_s = focus_delay_s
        self._sockets: dict[socket.socket, threading.Lock] = {}
        self.stats = {"received": 0, "pressed": 0, "released": 0, "unmapped": 0,
                      "expired": 0, "failed": 0, "moves": 0, "typed": 0, "keyboard_prompts": 0}
        self.seen: dict[str, int] = {}
        self.probe: dict[str, int] = {}
        self.connections = 0
        self._holders: dict[str, dict[tuple, float]] = {}  # mac key -> {(conn, name): t}
        self._lock = threading.Lock()
        self._text_lock = threading.Lock()
        self._stop = threading.Event()
        threading.Thread(target=self._expire_loop, daemon=True).start()

    def _post(self, key: str, down: bool) -> None:
        self.stats["pressed" if down else "released"] += 1
        if self.dry_run:
            return
        try:
            if key in MOUSE_BUTTONS:
                self.button_poster(MOUSE_BUTTONS[key], down)
            else:
                self.poster(MAC_KEYCODES[key], down)
        except OSError:
            self.stats["failed"] += 1

    def type_text(self, text: str) -> str | None:
        """Type Switch keyboard text on the host; returns an error for the viewer, or None."""
        if not self.text_enabled:
            return None
        text = clean_text(text)
        if not text:
            return None
        with self._lock:
            self.stats["typed"] += len(text)
            if self.dry_run:
                return None
            if accessibility_trusted() is False:
                self.stats["failed"] += 1
                return "Accessibility permission missing"
        # typing sleeps between chunks/remaps: never hold self._lock across it
        with self._text_lock:
            try:
                self.text_poster(text)
            except OSError:
                with self._lock:
                    self.stats["failed"] += 1
        return None

    def add_socket(self, sock: socket.socket, lock: threading.Lock | None = None) -> threading.Lock:
        lock = lock or threading.Lock()
        with self._lock:
            self._sockets[sock] = lock
        return lock

    def remove_socket(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.pop(sock, None)

    def after_click(self) -> None:
        """A click just happened: if it focused a text field, prompt the viewer."""
        if self.text_enabled and not self._stop.is_set():
            timer = threading.Timer(self.focus_delay_s, self._prompt_if_text_field)
            timer.daemon = True
            timer.start()

    def _prompt_if_text_field(self) -> None:
        if self._stop.is_set() or not self.focus_check():
            return
        with self._lock:
            self.stats["keyboard_prompts"] += 1
            sockets = list(self._sockets.items())
        for sock, lock in sockets:
            try:
                with lock:
                    ws_send_frame(sock, b"kb", 0x1)
            except OSError:
                pass

    def move(self, dx: int, dy: int) -> str | None:
        """Move the pointer by a viewer delta; returns an error for the viewer, or None."""
        dx = max(-self.MAX_MOVE, min(self.MAX_MOVE, dx))
        dy = max(-self.MAX_MOVE, min(self.MAX_MOVE, dy))
        with self._lock:
            self.stats["moves"] += 1
            if self.geometry and self.geometry.display_size:
                self.geometry.refresh()
                self.bounds = (*self.geometry.origin, *self.geometry.display_size)
            if self.dry_run:
                if self.bounds:  # a pretend pointer, so the viewer's marker can be tried safely
                    bx, by, bw, bh = self.bounds
                    x, y = self.last_pointer or (bx + bw / 2, by + bh / 2)
                    self.last_pointer = (min(max(x + dx, bx), bx + bw - 1),
                                         min(max(y + dy, by), by + bh - 1))
                return None
            if accessibility_trusted() is False:
                self.stats["failed"] += 1
                return "Accessibility permission missing"
            # a held button turns motion into a drag; 5/6/7 = moved, left/right dragged
            if "mouse-left" in self._holders:
                kind, button = 6, 0
            elif "mouse-right" in self._holders:
                kind, button = 7, 1
            else:
                kind, button = 5, 0
            try:
                self.last_pointer = self.mover(dx, dy, self.bounds, kind, button)
            except OSError:
                self.stats["failed"] += 1
        return None

    def pointer_message(self) -> bytes | None:
        """Where the pointer is on the captured screen, as 'c:<0..1>,<0..1>' for the viewer."""
        with self._lock:
            bounds, pointer = self.bounds, self.last_pointer
        if not bounds or not pointer:
            return None
        bx, by, bw, bh = bounds
        if not bw or not bh:
            return None
        x, y = pointer
        return b"c:%.4f,%.4f" % ((x - bx) / bw, (y - by) / bh)

    def press(self, conn, name: str, down: bool) -> str | None:
        """Apply one input event; returns an error for the viewer, or None."""
        name = name[:32].lower()
        with self._lock:
            self.stats["received"] += 1
            if name in self.seen or len(self.seen) < 64:  # bounded probe record
                self.seen[name] = self.seen.get(name, 0) + 1
            key = self.keymap.get(name)
            if key is None:
                self.stats["unmapped"] += 1
                if self.seen.get(name) == 1:
                    print(f"[keys] unmapped input '{name}' "
                          f"(map it with --keymap {name}=KEY)", flush=True)
                return None
            if down and not self.dry_run and accessibility_trusted() is False:
                self.stats["failed"] += 1
                return "Accessibility permission missing"
            holders = self._holders.setdefault(key, {})
            if down:
                if not holders:
                    self._post(key, True)
                holders[(conn, name)] = time.monotonic()
            elif holders.pop((conn, name), None) is not None and not holders:
                del self._holders[key]
                self._post(key, False)
                if key == "mouse-left":
                    self.after_click()
        return None

    def note_probe(self, item: str) -> None:
        """Record a viewer 'event=count' total, logging each event type once."""
        name, _, count = item.partition("=")
        name = name[:32]
        if not count.isdigit() or (name not in self.probe and len(self.probe) >= 32):
            return
        with self._lock:
            if name not in self.probe:
                print(f"[probe] page received '{name}'", flush=True)
            self.probe[name] = int(count)

    def release_all(self, conn) -> None:
        with self._lock:
            for key in list(self._holders):
                holders = self._holders[key]
                for owner in [o for o in holders if o[0] is conn]:
                    del holders[owner]
                if not holders:
                    del self._holders[key]
                    self._post(key, False)

    def _expire_loop(self) -> None:
        while not self._stop.wait(0.25):
            now = time.monotonic()
            with self._lock:
                for key in list(self._holders):
                    holders = self._holders[key]
                    for owner in [o for o, t in holders.items() if now - t > self.hold_s]:
                        del holders[owner]
                        self.stats["expired"] += 1
                    if not holders:
                        del self._holders[key]
                        self._post(key, False)

    def close(self) -> None:
        """Release everything (server shutdown) and stop the expiry thread."""
        self._stop.set()
        with self._lock:
            for key in list(self._holders):
                del self._holders[key]
                self._post(key, False)

    def snapshot(self) -> dict:
        with self._lock:
            return {"connections": self.connections, "held": sorted(self._holders),
                    "stats": dict(self.stats), "seen": dict(self.seen),
                    "probe": dict(self.probe)}


class ControlGate:
    """Which client may control the Mac, and so be sent the secret.

    The viewer page carries the secret, so whoever may load the controlling page
    may click and type. With --click-allow only those addresses qualify. Without
    it the first remote client to load the viewer becomes the only controller
    until the server restarts; everyone else gets the view-only page. The Mac
    itself (loopback or its own LAN address) may always control, without taking
    the lock, so checking the page in a Mac browser doesn't lock the Switch out.
    """

    def __init__(self, allow=(), local=()):
        self.allow = set(allow)
        self.local = set(local) | {"127.0.0.1", "::1"}
        self.owner: str | None = None
        self.refused: set[str] = set()
        self._lock = threading.Lock()

    def claim(self, ip: str) -> bool:
        """A viewer page load: may this client control? Takes the lock if it is free."""
        if self.allow:
            return ip in self.allow
        if ip in self.local:
            return True
        with self._lock:
            if self.owner is None:
                self.owner = ip
                print(f"[lock] control locked to {ip}, the first device to open the viewer. "
                      "Other devices are view-only; restart the server to change it, "
                      "or name the device with --click-allow IP.", flush=True)
            elif ip != self.owner and ip not in self.refused and len(self.refused) < 64:
                self.refused.add(ip)
                print(f"[lock] {ip} opened the viewer: view-only, control belongs to "
                      f"{self.owner}", flush=True)
            return ip == self.owner

    def ok(self, ip: str) -> bool:
        """May this client click or send input? Never takes the lock."""
        if self.allow:
            return ip in self.allow
        return ip in self.local or ip == self.owner

    def snapshot(self) -> dict:
        return {"owner": self.owner, "allow": sorted(self.allow),
                "refused": sorted(self.refused)}


class Clicker:
    """Tap-to-click: validate a shared secret, rate-limit, synthesise one left click.

    Deliberately single-purpose — no drag, no hover, no right click, no keyboard.
    """

    def __init__(self, secret: str, display_size: tuple[int, int] | None,
                 origin: tuple[int, int], dry_run: bool,
                 max_per_window: int = 10, window_s: float = 3.0,
                 min_gap_s: float = 0.08, screen: int | None = None,
                 follow_origin: bool = True):
        self.secret = secret
        self.display_size = display_size      # Mac display points; None -> use frame size
        self.origin = origin                  # display origin in global screen coords
        self.screen = screen                  # auto-detected "Capture screen N", else None
        self.follow_origin = follow_origin    # False when --click-display-origin set it
        self._refreshed = time.monotonic()
        self.dry_run = dry_run
        self.max_per_window = max_per_window
        self.window_s = window_s
        self.min_gap_s = min_gap_s
        self.stats = {"received": 0, "rejected": 0, "limited": 0,
                      "synthesized": 0, "bad_coords": 0, "failed": 0}
        self.last_click: dict | None = None
        self._lock = threading.Lock()
        self._by_ip: dict[str, list[float]] = {}
        self._last_time: dict[str, float] = {}  # per client: one device can't throttle another

    def refresh(self) -> None:
        """Re-read an auto-detected display's size and origin, at most once a second.

        A resolution change or a rearranged display would otherwise leave taps
        and the pointer mapped to the geometry the server started with.
        """
        now = time.monotonic()
        with self._lock:
            if self.screen is None or now - self._refreshed < 1.0:
                return
            self._refreshed = now
            screen = self.screen
        match = [d for d in mac_displays() if d["screen"] == screen]
        if not match:
            return
        size = match[0]["size"]
        with self._lock:
            origin = match[0]["origin"] if self.follow_origin else self.origin
            if (size, origin) != (self.display_size, self.origin):
                self.display_size, self.origin = size, origin
                print(f"[click] screen {screen} is now {size[0]}x{size[1]} points at "
                      f"{origin[0]},{origin[1]}", flush=True)

    def check_secret(self, candidate: str) -> bool:
        return hmac.compare_digest(str(candidate).encode(), self.secret.encode())

    def reject(self, ip: str) -> None:
        """Count a failed authentication attempt against the per-IP limiter."""
        with self._lock:
            self.stats["rejected"] += 1
            self._rate_ok(ip)

    def _rate_ok(self, ip: str) -> bool:
        now = time.monotonic()
        if now - self._last_time.get(ip, float("-inf")) < self.min_gap_s:
            return False
        q = self._by_ip.setdefault(ip, [])
        q[:] = [t for t in q if now - t < self.window_s]
        if len(q) >= self.max_per_window:
            return False
        q.append(now)
        self._last_time[ip] = now
        return True

    def click(self, ip: str, x: float, y: float,
              frame_size: tuple[int, int] | None) -> tuple[int, dict]:
        with self._lock:
            self.stats["received"] += 1
            if not self._rate_ok(ip):
                self.stats["limited"] += 1
                return 429, {"error": "rate limited"}

        fw, fh = frame_size or (0, 0)
        if not fw or not fh or not (0 <= x <= fw and 0 <= y <= fh):
            with self._lock:
                self.stats["bad_coords"] += 1
            return 400, {"error": "coordinates outside the frame"}

        # frame pixels -> normalised -> display points (scale-invariant, so the
        # ffmpeg downscale and the page letterbox both cancel out)
        self.refresh()
        nx, ny = x / fw, y / fh
        with self._lock:
            dw, dh = self.display_size or (fw, fh)
            ox, oy = self.origin
        px = ox + min(max(0, int(round(nx * dw))), dw - 1)
        py = oy + min(max(0, int(round(ny * dh))), dh - 1)

        if self.dry_run:
            result = "dry-run"
        elif accessibility_trusted() is False:
            # macOS would swallow the click and we would report success
            with self._lock:
                self.stats["failed"] += 1
            return 503, {"error": "Accessibility permission missing", "fix": ACCESSIBILITY_HELP}
        else:
            try:
                (x11_click if _linux() else quartz_click)(px, py)
                result = "clicked"
            except OSError as exc:
                with self._lock:
                    self.stats["failed"] += 1
                return 502, {"error": f"click failed: {exc}"}

        click = {"nx": round(nx, 4), "ny": round(ny, 4),
                 "px": px, "py": py,
                 "result": result, "ts": round(time.time(), 2)}
        with self._lock:
            self.stats["synthesized"] += 1
            self.last_click = click
        return 200, {"ok": True, "click": click}


class JpegStreamSplitter:
    """Incrementally split a concatenated JPEG stream at SOI/EOI markers."""

    def __init__(self, max_buffer: int = 8 * 1024 * 1024):
        self.max_buffer = max_buffer
        self.buf = bytearray()
        self._pos = 0          # scan position inside the current frame; 0 = no SOI yet
        self._mode = "header"

    def feed(self, chunk: bytes):
        self.buf.extend(chunk)
        if len(self.buf) > self.max_buffer:
            del self.buf[:]
            self._pos = 0
            return
        while True:
            if not self._pos:
                start = self.buf.find(b"\xff\xd8")
                if start < 0:
                    if len(self.buf) > 1:
                        del self.buf[:-1]
                    return
                if start:
                    del self.buf[:start]
                self._pos, self._mode = 2, "header"
            end = self._find_end()
            if end < 0:
                return
            frame = bytes(self.buf[:end])
            del self.buf[:end]
            self._pos = 0
            yield frame

    def _find_end(self) -> int:
        """Index just past the current frame's EOI, or -1 until more data arrives.

        Header segments are skipped by their length, so an FF D9 inside one (an
        EXIF thumbnail, a comment) does not end the frame. Data that is not laid
        out as JPEG segments falls back to the first FF D9.
        """
        buf, n = self.buf, len(self.buf)
        while True:
            pos = self._pos
            if self._mode == "raw":
                end = buf.find(b"\xff\xd9", pos)
                if end < 0:
                    self._pos = max(pos, n - 1)
                    return -1
                return end + 2
            if self._mode == "scan":  # entropy-coded data: look for the next real marker
                pos = buf.find(b"\xff", pos)
                if pos < 0 or pos + 1 >= n:
                    self._pos = n if pos < 0 else pos
                    return -1
                marker = buf[pos + 1]
                if marker == 0x00 or 0xD0 <= marker <= 0xD7:  # stuffed byte, restart marker
                    self._pos = pos + 2
                elif marker == 0xFF:  # fill byte
                    self._pos = pos + 1
                else:
                    self._pos, self._mode = pos, "header"
                continue
            if pos + 2 > n:
                return -1
            if buf[pos] != 0xFF:
                self._mode = "raw"
                continue
            marker = buf[pos + 1]
            if marker == 0xD9:
                return pos + 2
            if marker == 0xFF:
                self._pos = pos + 1
                continue
            if marker == 0xD8:  # a new frame begins: the one before it was cut short
                del buf[:pos]
                n, self._pos = len(buf), 2
                continue
            if marker == 0x01 or 0xD0 <= marker <= 0xD7:  # markers without a length
                self._pos = pos + 2
                continue
            if pos + 4 > n:
                return -1
            seg = int.from_bytes(buf[pos + 2:pos + 4], "big")
            if seg < 2:
                self._mode = "raw"
                continue
            if pos + 2 + seg > n:
                return -1
            self._pos = pos + 2 + seg
            if marker == 0xDA:  # start of scan: entropy-coded data follows
                self._mode = "scan"


class Hub:
    """One capture subprocess feeding N websocket clients and the MJPEG endpoint.

    A supervisor thread restarts the capture when it exits (with backoff) and,
    when asked to, when it never produces a first frame.
    """

    def __init__(self, cmd: list[str], restart_stalled: bool = False,
                 tiles: tuple[int, int] | None = None):
        self.cmd = cmd
        self.restart_stalled = restart_stalled  # also restart when no first frame arrives
        # Tile mode (--tiles CxR): the capture emits each picture as C*R JPEGs in row
        # order. Only tiles whose bytes changed are kept as new, so a viewer is sent
        # (and has to decode) just the parts of the screen that changed.
        self.tiles = tiles
        self.tile_latest: dict[int, tuple[bytes, int]] = {}  # index -> (jpeg, frame_id)
        self.tile_updates = 0    # changed tiles, over all pictures
        self._tile_pending: dict[int, bytes] = {}
        self.latest: bytes | None = None
        self.frame_size: tuple[int, int] | None = None
        self.lock = threading.Lock()
        self.clients: set[Client] = set()
        self.frames = 0          # frames captured
        self.duplicates = 0      # of those, identical to the one before: not sent
        self.restarts = 0
        self.proc: subprocess.Popen | None = None
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=20)
        self.started = time.time()
        self.frame_id = 0
        self.no_frames_warn_s = 8.0
        self.stall_s = 30.0      # a capture that sent frames, then none for this long, is stuck
        self._proc_frames = 0
        self._spawned = time.monotonic()
        self._last_frame = self._spawned
        self._stopping = threading.Event()
        self._proc_lock = threading.Lock()

    def start(self) -> None:
        self._spawn()
        threading.Thread(target=self._supervise, daemon=True).start()

    def _spawn(self) -> None:
        with self._proc_lock:
            if self._stopping.is_set():
                return
            # stdin must not be the terminal: ffmpeg treats keys as commands, and once the
            # terminal is gone it can spin at full CPU instead of exiting, holding the capture.
            proc = subprocess.Popen(self.cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True)
            self.proc = proc
            self._proc_frames = 0
            self._spawned = self._last_frame = time.monotonic()
        threading.Thread(target=self._read_frames, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(proc,), daemon=True).start()

    def _supervise(self) -> None:
        backoff, exited_at, warned = 0.5, None, False
        while not self._stopping.wait(min(0.25, self.no_frames_warn_s)):
            proc, now = self.proc, time.monotonic()
            if proc is None or proc.poll() is not None:
                if exited_at is None:
                    exited_at = now
                    healthy = self._proc_frames and now - self._spawned > 10
                    backoff = 1.0 if healthy else min(backoff * 2, 15.0)
                    code = proc.returncode if proc else None
                    why = next((l for l in reversed(list(self.stderr_tail)) if l), "")
                    self.stderr_tail.append(f"capture process exited ({code})")
                    print(f"[src ] capture exited ({code})" + (f": {why}" if why else "") +
                          f"; restarting in {backoff:g} s", flush=True)
                if now - exited_at >= backoff:
                    try:
                        self._spawn()
                    except OSError as exc:  # e.g. ffmpeg uninstalled meanwhile
                        print(f"[src ] cannot start capture: {exc}", flush=True)
                        exited_at = now
                        continue
                    if not self._stopping.is_set():
                        self.restarts += 1
                    exited_at, warned = None, False
                continue
            if not self._proc_frames and not warned \
                    and now - self._spawned > self.no_frames_warn_s:
                warned = True
                print(f"[src ] WARNING: no frames after {self.no_frames_warn_s:g} s, so the "
                      "viewer will stay black" +
                      ("; restarting the capture" if self.restart_stalled else "") +
                      ". A stuck capture from an earlier run is the usual cause: if this "
                      "repeats, stop this server, run pkill -f avfoundation, then start "
                      "it again.", flush=True)
                if self.restart_stalled:
                    self._terminate(proc)
            # An unchanged screen still yields frames (they are counted, then dropped
            # as duplicates), so a running capture that goes quiet has stalled.
            if self.restart_stalled and self._proc_frames \
                    and now - self._last_frame > self.stall_s:
                self._last_frame = now
                print(f"[src ] WARNING: no frames for {self.stall_s:g} s from a capture that "
                      "was working; restarting it", flush=True)
                self._terminate(proc)

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        try:
            for line in proc.stderr:
                self.stderr_tail.append(line.decode("utf-8", "replace").rstrip())
        except ValueError:  # closed under us
            pass
        finally:
            proc.stderr.close()

    def _read_frames(self, proc: subprocess.Popen) -> None:
        """Split a concatenated JPEG stream at SOI/EOI markers.

        Bytes before the first SOI are discarded.  EOI is used so each frame is
        published immediately; an 8 MiB cap prevents a broken source growing
        memory without bound.
        """
        splitter = JpegStreamSplitter()
        count = 0  # frames from this process: in tile mode, count % tiles is the tile
        try:
            while True:
                # read1 returns whatever is available: read(n) would block until the
                # full 64 KB fills, which throttles a 20 fps stream to a few fps
                # and makes the newest-frame-only client queue drop frames.
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                for frame in splitter.feed(chunk):
                    if self.tiles:
                        if len(frame) < 64:
                            continue
                        self._publish_tile(frame, count % (self.tiles[0] * self.tiles[1]), proc)
                    else:
                        self._publish(frame, proc)
                    count += 1
        finally:
            proc.stdout.close()

    def _publish(self, frame: bytes, proc: subprocess.Popen | None = None) -> None:
        if len(frame) < 64:  # truncated tail: not a frame
            return
        with self.lock:
            if proc is not None and proc is not self.proc:
                return
            self.frames += 1
            self._proc_frames += 1
            self._last_frame = time.monotonic()
            if frame == self.latest:
                # an unchanged screen encodes to the same bytes: sending it again
                # would only make the Switch decode and draw the same picture
                self.duplicates += 1
                return
            self.latest = frame
            self.frame_size = jpeg_size(frame) or self.frame_size
            self.frame_id += 1
            clients = list(self.clients)
        for client in clients:
            client.offer(frame)

    def _publish_tile(self, tile: bytes, index: int,
                      proc: subprocess.Popen | None = None) -> None:
        """One tile of a picture. Changes become visible together once the last tile
        of the picture arrives, so a viewer never draws half of an update."""
        if len(tile) < 64:
            return
        cols, rows = self.tiles
        with self.lock:
            if proc is not None and proc is not self.proc:
                return
            self._proc_frames += 1
            self._last_frame = time.monotonic()
            if index == 0:
                self.frames += 1
                self._tile_pending.clear()  # a picture cut short by a capture restart
            if tile != self.tile_latest.get(index, (None, 0))[0]:
                self._tile_pending[index] = tile
            if index != cols * rows - 1:
                return
            if not self._tile_pending:
                self.duplicates += 1
                return
            self.frame_id += 1
            for i, data in self._tile_pending.items():
                self.tile_latest[i] = (data, self.frame_id)
            self.tile_updates += len(self._tile_pending)
            self._tile_pending.clear()
            size = jpeg_size(tile)
            if size:
                self.frame_size = (size[0] * cols, size[1] * rows)
            clients = list(self.clients)
        for client in clients:
            client.wake()

    def tiles_since(self, sent: dict[int, int]) -> list[tuple[int, bytes, int]]:
        """Tiles newer than the versions a viewer already has, as (index, jpeg, version)."""
        with self.lock:
            return [(i, data, version) for i, (data, version) in sorted(self.tile_latest.items())
                    if sent.get(i) != version]

    def add_client(self, ip: str = "", mode: str = "ws") -> "Client":
        client = Client(ip, mode)
        with self.lock:
            self.clients.add(client)
            if self.tile_latest:
                client.wake()
            # An unchanged screen publishes nothing: show it now. Under the lock, so a
            # frame published meanwhile is offered after this one and not replaced by it.
            if self.latest is not None:
                client.offer(self.latest)
        return client

    def remove_client(self, client: "Client") -> None:
        with self.lock:
            self.clients.discard(client)
        client.close()

    def viewers(self) -> list[dict]:
        with self.lock:
            clients = list(self.clients)
        return [c.snapshot() for c in clients]

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return

        def signal_group(name: str, fallback) -> None:
            # the capture's whole session, so a shell's children go too; Windows
            # has neither process groups of this kind nor these signals
            try:
                os.killpg(proc.pid, getattr(signal, name))
            except (AttributeError, OSError):
                fallback()
        signal_group("SIGTERM", proc.terminate)
        try:
            proc.wait(timeout=3)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            # a second Ctrl-C while waiting must not leave the capture running
            signal_group("SIGKILL", proc.kill)

    def stop(self) -> None:
        self._stopping.set()
        with self._proc_lock:
            proc = self.proc
        if proc:
            self._terminate(proc)


class Client:
    """A newest-frame queue and an fd which wakes its consumer on publish."""

    def __init__(self, ip: str = "", mode: str = "ws"):
        self.ip, self.mode = ip, mode
        self.connected = time.monotonic()
        self.sent = self.sent_bytes = 0
        self.render_fps: float | None = None  # what the viewer says it draws
        self.queue: queue.Queue = queue.Queue(maxsize=1)
        self.wakeup_fd, self.wakeup_write = socket.socketpair()
        self.wakeup_fd.setblocking(False)
        self.wakeup_write.setblocking(False)

    def offer(self, frame: bytes) -> None:
        """Replace any unsent frame with this newer one, then wake the consumer.

        The wakeup is sent even when nobody drains the queue (pull mode reads
        hub.latest instead), so a full queue never silences publish signals.
        """
        try:
            self.queue.get_nowait()  # stale: the newest frame matters, not every frame
        except queue.Empty:
            pass
        try:
            self.queue.put_nowait(frame)
        except queue.Full:
            pass  # the consumer refilled it between the two calls; still fresh
        self.wake()

    def wake(self) -> None:
        try:
            self.wakeup_write.send(b"\0")
        except (BlockingIOError, OSError):
            pass  # already signalled

    def drain_wakeup(self) -> None:
        while True:
            try:
                if not self.wakeup_fd.recv(4096):
                    return
            except BlockingIOError:
                return

    def count(self, frame: bytes) -> None:
        self.sent += 1
        self.sent_bytes += len(frame)

    def report(self, text: str) -> None:
        """A viewer's 'fps,mode' report; anything malformed is ignored."""
        fps, _, mode = text.partition(",")
        try:
            value = float(fps)
        except ValueError:
            return
        if 0 <= value <= 240:  # also rejects nan
            self.render_fps = round(value, 1)
            if mode in ("canvas", "img", "pull", "push", "tiles"):
                self.mode = mode

    def snapshot(self) -> dict:
        seconds = max(time.monotonic() - self.connected, 0.001)
        return {"ip": self.ip, "mode": self.mode, "seconds": round(seconds, 1),
                "sent": self.sent, "sent_fps": round(self.sent / seconds, 1),
                "kb_per_frame": round(self.sent_bytes / self.sent / 1024, 1) if self.sent else None,
                "render_fps": self.render_fps}

    def close(self) -> None:
        self.wakeup_fd.close()
        self.wakeup_write.close()


def ws_upgrade(handler) -> bool:
    key = handler.headers.get("Sec-WebSocket-Key")
    if not key:
        handler.send_error(400, "missing Sec-WebSocket-Key")
        return False
    accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept)
    handler.end_headers()
    handler.wfile.flush()
    return True


def ws_send_frame(sock: socket.socket, payload: bytes, opcode: int = 0x2) -> None:
    """Send one complete frame, waiting for a non-blocking socket as needed."""
    header = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < (1 << 16):
        header.append(126)
        header += struct.pack(">H", n)
    else:
        header.append(127)
        header += struct.pack(">Q", n)
    header = bytes(header)
    if hasattr(sock, "sendmsg"):
        parts, send = [memoryview(header), memoryview(payload)], sock.sendmsg
    else:  # Windows has no sendmsg: one buffer, sent piece by piece
        parts, send = [memoryview(header + payload)], lambda bufs: sock.send(bufs[0])
    deadline = time.monotonic() + 10.0

    def wait_writable() -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("websocket send timed out")
        while True:
            try:
                _, writable, _ = select.select([], [sock], [], remaining)
                break
            except InterruptedError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("websocket send timed out")
        if not writable:
            raise TimeoutError("websocket send timed out")

    while parts:
        try:
            sent = send(parts)
        except (BlockingIOError, InterruptedError):
            wait_writable()
            continue
        if sent <= 0:
            raise ConnectionError("websocket send returned zero")
        while parts and sent >= len(parts[0]):
            sent -= len(parts[0])
            parts.pop(0)
        if parts and sent:
            parts[0] = parts[0][sent:]


class WSClientParser:
    """Incremental parser for the small masked client frames we accept."""

    def __init__(self, max_message: int = 4096):
        self.buf = bytearray()
        self.max_message = max_message
        self.fragment = bytearray()
        self._in_fragment = False

    def feed(self, data: bytes) -> list[tuple[str, bytes]]:
        self.buf.extend(data)
        events = []
        while True:
            if len(self.buf) < 2:
                break
            first, second = self.buf[0], self.buf[1]
            masked = bool(second & 0x80)
            length = second & 0x7f
            pos = 2
            if length == 126:
                if len(self.buf) < 4: break
                length = struct.unpack(">H", self.buf[2:4])[0]; pos = 4
            elif length == 127:
                if len(self.buf) < 10: break
                length = struct.unpack(">Q", self.buf[2:10])[0]; pos = 10
            if length > self.max_message or not masked:
                raise ValueError("invalid or oversized websocket client frame")
            if len(self.buf) < pos + 4 + length:
                break
            mask = self.buf[pos:pos + 4]; pos += 4
            payload = bytes(self.buf[pos + i] ^ mask[i % 4] for i in range(length))
            del self.buf[:pos + length]
            opcode = first & 0x0f
            final = bool(first & 0x80)
            if opcode == 0x8:
                events.append(("close", payload)); continue
            if opcode == 0x9:
                events.append(("ping", payload)); continue
            if opcode == 0xA:
                continue  # pong: the browser's reply to our keep-alive ping
            if opcode == 0x0:
                if not self._in_fragment: raise ValueError("unexpected continuation")
                self.fragment.extend(payload)
                if final:
                    events.append(("text", bytes(self.fragment)))
                    self.fragment.clear()
                    self._in_fragment = False
            elif opcode == 0x1:
                if self._in_fragment: raise ValueError("nested websocket fragment")
                if final: events.append(("text", payload))
                else:
                    self.fragment.extend(payload)
                    self._in_fragment = True
            else:
                raise ValueError("unsupported websocket opcode")
            if len(self.fragment) > self.max_message:
                raise ValueError("oversized websocket message")
        return events


# A tile message on /ws: this byte, the tile index, how many more tiles follow in
# the batch, then the JPEG. A whole frame starts with the JPEG's own 0xFF instead.
TILE_MAGIC = 0x54
WS_IDLE_S = 10.0     # /ws: ping after this long without traffic; three in a row close it
INPUT_IDLE_S = 15.0  # /input: ping after this long without a message; three in a row close it


def _send_mjpeg_frame(sock: socket.socket, frame: bytes) -> None:
    """Send one multipart JPEG frame with minimal syscalls and no full-frame copy."""
    header = (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
              + str(len(frame)).encode() + b"\r\n\r\n")
    if hasattr(sock, "sendmsg"):
        parts = [memoryview(header), memoryview(frame), memoryview(b"\r\n")]
        while parts:
            sent = sock.sendmsg(parts)
            if sent <= 0:
                raise ConnectionError("mjpeg send returned zero")
            while parts and sent >= len(parts[0]):
                sent -= len(parts[0])
                parts.pop(0)
            if parts and sent:
                parts[0] = parts[0][sent:]
    else:
        sock.sendall(header)
        sock.sendall(frame)
        sock.sendall(b"\r\n")


def make_handler(hub: Hub, clicker: "Clicker | None" = None,
                 allowed_hosts: set[str] | None = None,
                 click_allow: set[str] | None = None,
                 injector: "KeyInjector | None" = None, fill: str = "fit",
                 gate: "ControlGate | None" = None):
    from http.server import BaseHTTPRequestHandler

    gate = gate or ControlGate(click_allow or ())

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 10.0  # prevent stalled HTTP requests from holding threads forever
        # Nagle would hold the tail of each frame back until the previous segment
        # is acknowledged; frames and input messages should leave at once.
        disable_nagle_algorithm = True

        def log_message(self, fmt, *args):  # keep stdout clean
            pass

        def _json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            host = self.headers.get("Host", "").rsplit("@", 1)[-1]
            if host.startswith("["):
                host = host[1:].split("]", 1)[0]
            else:
                host = host.split(":", 1)[0]
            if host.lower() in (allowed_hosts or set()):
                return True
            self.send_error(403, "host not allowed")
            return False

        def _click_client_ok(self) -> bool:
            return gate.ok(self.client_address[0])

        def do_POST(self):
            if not self._host_ok():
                return
            path = self.path.split("?")[0]
            if path != "/click":
                self.send_error(404)
                return
            if clicker is None:
                self._json(403, {"error": "tap-to-click is disabled "
                                          "(start with --click-secret)"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > 4096:
                self.close_connection = True  # the unread body must not be parsed as a request
                self._json(413, {"error": "bad body size"})
                return
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._json(400, {"error": "bad json"})
                return
            if not isinstance(payload, dict):
                self._json(400, {"error": "json object required"})
                return
            if not self._click_client_ok():
                self._json(403, {"error": "clicks not allowed from this client"})
                return
            if not clicker.check_secret(payload.get("secret", "")):
                clicker.reject(self.client_address[0])
                self._json(403, {"error": "bad secret"})
                return
            try:
                x = float(payload["x"])
                y = float(payload["y"])
            except (KeyError, TypeError, ValueError):
                self._json(400, {"error": "x and y are required numbers"})
                return
            code, body = clicker.click(self.client_address[0], x, y, hub.frame_size)
            if code == 200 and injector:
                injector.after_click()
            self._json(code, body)

        def do_GET(self):
            if not self._host_ok():
                return
            path = self.path.split("?")[0]
            if path == "/":
                allowed = clicker is not None and gate.claim(self.client_address[0])
                page = render_viewer(allowed, clicker.secret if clicker else "",
                                     allowed and injector is not None,
                                     allowed and injector is not None and injector.text_enabled,
                                     fill, hub.tiles)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(page)
            elif path == "/health":
                # Which keys were pressed and where the last click landed are for the
                # Mac and the controlling device only, not for every LAN client.
                trusted = gate.ok(self.client_address[0])
                keys = injector.snapshot() if injector else None
                if keys and not trusted:
                    keys = {"connections": keys["connections"], "stats": keys["stats"]}
                body = json.dumps({
                    "frames": hub.frames,
                    "duplicate_frames": hub.duplicates,
                    "tiles": hub.tiles,
                    "tile_updates": hub.tile_updates if hub.tiles else None,
                    "source_restarts": hub.restarts,
                    "clients": len(hub.clients),
                    "viewers": hub.viewers(),
                    "control": gate.snapshot() if clicker else None,
                    "uptime_s": round(time.time() - hub.started, 1),
                    "source_alive": bool(hub.proc and hub.proc.poll() is None),
                    "source_exit_code": hub.proc.returncode if hub.proc else None,
                    "source_stderr": list(hub.stderr_tail)[-3:],
                    "frame_size": hub.frame_size,
                    "clicks": clicker.stats if clicker else None,
                    "clicks_enabled": clicker is not None,
                    "last_click": clicker.last_click if clicker and trusted else None,
                    "accessibility": accessibility_trusted() if clicker else None,
                    "input": keys,
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/mjpeg" and hub.tiles:
                self.send_error(503, "the MJPEG stream is not available with --tiles")
            elif path == "/mjpeg":
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                client = hub.add_client(self.client_address[0], "mjpeg")
                try:
                    while True:
                        try:
                            frame = client.queue.get(timeout=3.0)
                        except queue.Empty:
                            with hub.lock:
                                frame = hub.latest
                            if frame is None:
                                # nothing to write means a gone viewer goes unnoticed
                                readable, _, _ = select.select([self.connection], [], [], 0)
                                if readable and not self.connection.recv(1, socket.MSG_PEEK):
                                    break
                                continue
                        _send_mjpeg_frame(self.connection, frame)
                        client.count(frame)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    hub.remove_client(client)
            elif path == "/ws":
                if not ws_upgrade(self):
                    return
                client = hub.add_client(self.client_address[0])
                parser = WSClientParser()
                pull = False
                requested = False
                last_sent = -1
                tiles_sent: dict[int, int] = {}  # tile index -> version this viewer has
                last_ping = time.monotonic()
                silent = 0
                self.connection.setblocking(False)
                try:
                    while True:
                        readable, _, _ = select.select(
                            [self.connection, client.wakeup_fd], [], [], WS_IDLE_S)
                        timed_out = not readable
                        if client.wakeup_fd in readable:
                            client.drain_wakeup()
                        if self.connection in readable:
                            try:
                                data = self.connection.recv(4096)
                            except BlockingIOError:
                                data = None
                            if data == b"":
                                break
                            if data is not None:
                                silent = 0
                                for kind, payload in parser.feed(data):
                                    if kind == "close":
                                        ws_send_frame(self.connection, payload[:125], 0x8)
                                        return
                                    if kind == "ping":
                                        ws_send_frame(self.connection, payload[:125], 0xA)
                                    if kind == "text":
                                        text = payload.decode("ascii", "ignore")
                                        if text.startswith("f:"):
                                            client.report(text[2:])
                                        elif text == "pull":
                                            pull = True
                                            client.mode = "pull"
                                            # Do not wait for a frame that the
                                            # viewer cannot render yet.
                                            requested = True
                                        elif pull and text == "n":
                                            requested = True
                        frame = None
                        if hub.tiles:
                            # Tiles need the pull flow: everything that changed since
                            # the viewer's last request goes out as one batch, and the
                            # viewer asks again once it has drawn the batch.
                            batch = hub.tiles_since(tiles_sent) if requested else []
                            for left, (index, data, version) in zip(
                                    range(len(batch) - 1, -1, -1), batch):
                                ws_send_frame(self.connection,
                                              bytes((TILE_MAGIC, index, left)) + data)
                                tiles_sent[index] = version
                            if batch:
                                requested = False
                                client.sent += 1
                                client.sent_bytes += sum(len(data) for _, data, _ in batch)
                        elif pull:
                            if requested:
                                with hub.lock:
                                    if hub.latest is not None and hub.frame_id != last_sent:
                                        frame = hub.latest
                                        last_sent = hub.frame_id
                                        requested = False
                        else:
                            try:
                                frame = client.queue.get_nowait()
                            except queue.Empty:
                                pass
                        if frame is not None:
                            ws_send_frame(self.connection, frame)
                            client.count(frame)
                        elif timed_out and time.monotonic() - last_ping >= WS_IDLE_S:
                            silent += 1
                            if silent > 2:
                                break
                            ws_send_frame(self.connection, b"", opcode=0x9)
                            last_ping = time.monotonic()
                except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
                    pass
                finally:
                    hub.remove_client(client)
                self.close_connection = True
            elif path == "/input":
                self._input()
            else:
                self.send_error(404)

        def _input(self) -> None:
            """Input socket: 'auth:<secret>', then 'd:<name>', 'u:<name>', 'm:<dx>,<dy>', 't:<text>', 'p:<probe>'."""
            if injector is None or clicker is None:
                self.send_error(403, "input is disabled (start with --keys)")
                return
            if not self._click_client_ok():
                self.send_error(403, "input not allowed from this client")
                return
            if not ws_upgrade(self):
                return
            self.close_connection = True
            ip = self.client_address[0]
            conn = object()
            parser = WSClientParser()
            authed = False
            budget, refill = 60.0, time.monotonic()  # ~60 events/s per socket
            send_lock = threading.Lock()

            def send(payload: bytes, opcode: int = 0x1) -> None:
                with send_lock:  # a keyboard prompt may arrive from a timer thread
                    ws_send_frame(self.connection, payload, opcode)
            with injector._lock:
                injector.connections += 1
            # A viewer with nothing held sends nothing, so silence alone proves
            # nothing: ping it, and give up once the pings go unanswered too. A
            # Switch that dropped off Wi-Fi would otherwise hold this thread forever.
            self.connection.settimeout(INPUT_IDLE_S)
            silent = 0
            try:
                while True:
                    try:
                        data = self.connection.recv(4096)
                    except socket.timeout:
                        silent += 1
                        if silent > 2:
                            return
                        send(b"", 0x9)
                        continue
                    silent = 0
                    if not data:
                        return
                    for kind, payload in parser.feed(data):
                        if kind == "close":
                            send(payload[:125], 0x8)
                            return
                        if kind == "ping":
                            send(payload[:125], 0xA)
                            continue
                        text = payload.decode("utf-8", "ignore")
                        if not authed:
                            if text.startswith("auth:") and clicker.check_secret(text[5:]):
                                authed = True
                                injector.add_socket(self.connection, send_lock)
                                send(b"ok")
                                continue
                            clicker.reject(ip)
                            send(b"err:bad secret")
                            return
                        now = time.monotonic()
                        budget = min(60.0, budget + (now - refill) * 60.0)
                        refill = now
                        if budget < 1:
                            continue  # over budget: drop; held keys still expire
                        budget -= 1
                        if text.startswith("p:"):
                            injector.note_probe(text[2:])
                        elif text.startswith("m:"):
                            dx, _, dy = text[2:].partition(",")
                            try:
                                err = injector.move(int(dx), int(dy))
                            except ValueError:
                                continue
                            if err:
                                send(b"err:" + err.encode())
                            else:
                                msg = injector.pointer_message()
                                if msg:
                                    send(msg)
                        elif text.startswith("t:"):
                            err = injector.type_text(text[2:])
                            if err:
                                send(b"err:" + err.encode())
                        elif text[:2] in ("d:", "u:"):
                            err = injector.press(conn, text[2:], text[0] == "d")
                            if err:
                                send(b"err:" + err.encode())
            except (OSError, ValueError):
                pass
            finally:
                injector.remove_socket(self.connection)
                injector.release_all(conn)
                with injector._lock:
                    injector.connections -= 1

    return Handler


def dns_answer(data: bytes, answer: str, wanted: set[str]) -> bytes | None:
    """Build a minimal DNS response, or None for malformed/non-query input."""
    try:
        tid, flags, qd = struct.unpack(">HHH", data[:6])
        if flags & 0x8000 or qd != 1:
            return None
        pos, labels = 12, []
        while pos < len(data) and data[pos]:
            ln = data[pos]
            if ln > 63 or pos + 1 + ln > len(data):
                return None
            labels.append(data[pos + 1:pos + 1 + ln].decode("ascii", "replace"))
            pos += 1 + ln
        pos += 1
        if pos + 4 > len(data):
            return None
        qtype, qclass = struct.unpack(">HH", data[pos:pos + 4])
        question = data[12:pos + 4]
        name = ".".join(labels).lower()
        if wanted and name not in wanted:
            return struct.pack(">HHHHHH", tid, 0x8183, 1, 0, 0, 0) + question
        if qtype != 1:  # NOERROR/NODATA for non-A queries
            return struct.pack(">HHHHHH", tid, 0x8180, 1, 0, 0, 0) + question
        rr = b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 30, 4) + socket.inet_aton(answer)
        return struct.pack(">HHHHHH", tid, 0x8180, 1, 1, 0, 0) + question + rr
    except (IndexError, struct.error, OSError, UnicodeError):
        return None


def dns_responder(sock: socket.socket, answer: str, names: list[str] | None) -> None:
    """Answer A queries with `answer` so the Switch's portal check lands here.

    Only the plain DNS subset needed for an A lookup is implemented.
    """
    wanted = {n.lower() for n in (names or [])}
    print(f"[dns] answering A queries -> {answer}", flush=True)
    failures = 0
    while True:
        try:
            data, addr = sock.recvfrom(1500)
            resp = dns_answer(data, answer, wanted)
            if resp:
                sock.sendto(resp, addr)
            failures = 0
        except OSError as exc:
            # a Wi-Fi blip ("No route to host") must not end DNS for good
            failures += 1
            if failures == 1:
                print(f"[dns] {exc}; still answering", flush=True)
            time.sleep(min(0.05 * failures, 1.0))  # a dead socket must not spin


def _qv(quality: int) -> int:
    """Map a friendly 1..100 quality to ffmpeg's -q:v 1..31 (inverted)."""
    return max(1, min(31, 31 - int(quality * 0.31)))


def _tile_step(tiles: tuple[int, int] | None) -> int:
    """Frame sides must divide by this so every tile is the same, even-sided size."""
    return math.lcm(2 * tiles[0], 2 * tiles[1]) if tiles else 2


def _output_filters(gray: bool, tiles: tuple[int, int] | None) -> list[str]:
    """Filters after scaling: gray drops colour (smaller, quicker to decode);
    untile turns each picture into its tiles, one frame each, in row order."""
    return (["format=gray"] if gray else []) + ([f"untile={tiles[0]}x{tiles[1]}"] if tiles else [])


def _scale_filter(width: int, height: int, sharp: bool, stretch: bool = False,
                  gray: bool = False, tiles: tuple[int, int] | None = None) -> str:
    """Scale to fit. sharp costs some CPU and data but keeps small text readable.

    stretch fills width x height exactly, so the viewer needn't enlarge the frame again.
    """
    flags, extra = ("lanczos", ",unsharp=3:3:0.5") if sharp else ("fast_bilinear", "")
    shape = "" if stretch else ("force_original_aspect_ratio=decrease:"
                                f"force_divisible_by={_tile_step(tiles)}:")
    return ",".join([f"scale={width}:{height}:{shape}flags={flags}{extra}",
                     *_output_filters(gray, tiles)])


def default_capture_cmd(width: int, height: int, fps: int, quality: int,
                        gray: bool = False, tiles: tuple[int, int] | None = None) -> list[str]:
    filters = _output_filters(gray, tiles)
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-re", "-f", "lavfi", "-i", f"testsrc=size={width}x{height}:rate={fps}",
        *(["-vf", ",".join(filters), "-fps_mode", "passthrough"] if filters else []),
        "-pix_fmt", "yuvj420p", "-huffman", "optimal",
        "-c:v", "mjpeg", "-q:v", str(_qv(quality)), "-f", "mjpeg", "-",
    ]


def mac_capture_cmd(index: str, width: int, height: int, fps: int, quality: int,
                    sharp: bool = False, stretch: bool = False, gray: bool = False,
                    tiles: tuple[int, int] | None = None) -> list[str]:
    """macOS: AVFoundation screen device -> MJPEG on stdout.

    `index` is an AVFoundation video device name such as "Capture screen 0". The
    numeric indexes ffmpeg also accepts shift whenever a camera, iPhone Continuity
    Camera or Desk View appears ahead of the screens, so they are not offered.
    Requires Screen Recording permission for the calling terminal, else frames
    come out black with no error.
    """
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "avfoundation", "-framerate", str(fps), "-pixel_format", "nv12",
        "-capture_cursor", "1", "-i", f"{index}:none",
        "-vf", _scale_filter(width, height, sharp, stretch, gray, tiles),
        # passthrough: the default CFR mode duplicates AVFoundation frames to
        # hundreds of fps (measured ~680 fps for -framerate 15), flooding Wi-Fi
        "-fps_mode", "passthrough",
        "-pix_fmt", "yuvj420p", "-huffman", "optimal",
        "-c:v", "mjpeg", "-q:v", str(_qv(quality)), "-f", "mjpeg", "-",
    ]


def x11_capture_cmd(display: str, width: int, height: int, fps: int, quality: int,
                    sharp: bool = False, stretch: bool = False, gray: bool = False,
                    tiles: tuple[int, int] | None = None) -> list[str]:
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "x11grab", "-framerate", str(fps), "-i", display,
        "-vf", _scale_filter(width, height, sharp, stretch, gray, tiles),
        *(["-fps_mode", "passthrough"] if tiles else []),
        "-pix_fmt", "yuvj420p", "-huffman", "optimal",
        "-c:v", "mjpeg", "-q:v", str(_qv(quality)), "-f", "mjpeg", "-",
    ]


def windows_capture_cmd(width: int, height: int, fps: int, quality: int,
                        sharp: bool = False, stretch: bool = False, gray: bool = False,
                        tiles: tuple[int, int] | None = None) -> list[str]:
    """Windows: the whole desktop through GDI -> MJPEG on stdout."""
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "1", "-i", "desktop",
        "-vf", _scale_filter(width, height, sharp, stretch, gray, tiles),
        *(["-fps_mode", "passthrough"] if tiles else []),
        "-pix_fmt", "yuvj420p", "-huffman", "optimal",
        "-c:v", "mjpeg", "-q:v", str(_qv(quality)), "-f", "mjpeg", "-",
    ]


PRESETS = {
    # name: (default width, height, fps)
    "test": (960, 540, 20),
    "windows": (960, 540, 15),
    "mac-mirror": (960, 540, 15),
    "mac-extended": (1280, 720, 15),
    "x11": (960, 540, 20),
}
# text is sized to the Switch viewer's 1280x648 (the footer takes the rest), so the
# browser draws frames close to 1:1 instead of blurring them with a second scale.
PROFILES = {"sharp": (1280, 720), "balanced": (960, 540), "low": (800, 450),
            "text": (1280, 648)}


def resolve_capture(args) -> "list[str] | str":
    """Turn CLI flags into the capture argv (or a shell command).

    On Windows a --source is returned as the command line itself: there is no
    /bin/sh, and quoting it again for cmd.exe would mangle its own quotes.
    """
    if args.source:
        tiles = getattr(args, "tiles", None)
        values = {"{w}": str(args.width), "{h}": str(args.height), "{fps}": str(args.fps),
                  "{q}": str(args.quality), "{qv}": str(_qv(args.quality)),
                  "{tiles}": "%dx%d" % tiles if tiles else "1x1"}
        source = args.source
        for key, value in values.items():
            source = source.replace(key, value)
        return source if sys.platform == "win32" else ["/bin/sh", "-c", source]
    preset = args.preset or "test"
    quality = args.quality
    gray, tiles = getattr(args, "gray", False), getattr(args, "tiles", None)
    if preset == "test":
        return default_capture_cmd(args.width, args.height, args.fps, quality, gray, tiles)
    if preset in ("mac-mirror", "mac-extended"):
        return mac_capture_cmd(f"Capture screen {_mac_screen(args)}", args.width, args.height, args.fps, quality,
                               getattr(args, "profile", None) == "text",
                               getattr(args, "fill", "fit") == "stretch", gray, tiles)
    if preset == "windows":
        return windows_capture_cmd(args.width, args.height, args.fps, quality,
                                   getattr(args, "profile", None) == "text",
                                   getattr(args, "fill", "fit") == "stretch", gray, tiles)
    if preset == "x11":
        return x11_capture_cmd(args.display, args.width, args.height, args.fps, quality,
                               getattr(args, "profile", None) == "text",
                               getattr(args, "fill", "fit") == "stretch", gray, tiles)
    raise SystemExit(f"unknown preset: {preset}")


def _shown(cmd) -> str:
    """A capture command for the log: an argv list, or a Windows command line."""
    return cmd if isinstance(cmd, str) else shlex.join(cmd)


def _mac_screen(args) -> int:
    """The "Capture screen N" a mac preset captures."""
    screen = getattr(args, "screen", None)
    if screen is None:
        screen = 1 if args.preset == "mac-extended" else 0
    return screen


def list_displays() -> int:
    displays = mac_displays()
    if not displays:
        print("no CoreGraphics displays (macOS only)")
        return 1
    print("screen  size (points)  origin (points)")
    for d in displays:
        size = "%dx%d" % d["size"]
        origin = "%d,%d" % d["origin"]
        print(f"  {d['screen']:<5} {size:<14} {origin}")
    print("\nPick one with --screen N (mac-mirror defaults to 0, mac-extended to 1);"
          "\ntap-to-click size/origin are taken from this table automatically.")
    return 0


def _parse_size(text: str) -> tuple[int, int]:
    if not text:
        raise argparse.ArgumentTypeError("expected WIDTHxHEIGHT")
    w, _, h = text.lower().partition("x")
    try:
        value = (int(w), int(h))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected WIDTHxHEIGHT") from exc
    if min(value) <= 0:
        raise argparse.ArgumentTypeError("size must be positive")
    return value


def _parse_grid(text: str) -> tuple[int, int]:
    cols, rows = _parse_size(text)
    if cols > 8 or rows > 8 or cols * rows < 2:
        raise argparse.ArgumentTypeError("expected COLSxROWS from 2x1 to 8x8")
    return cols, rows


def _parse_xy(text: str) -> tuple[int, int]:
    x, _, y = text.partition(",")
    try:
        return (int(x), int(y))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected X,Y") from exc


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Second display for the Nintendo Switch's browser.",
        fromfile_prefix_chars="@",
        epilog="Options can live in a file, one per line (for example --click-secret=...), "
               "loaded with @FILE: that keeps the secret out of shell history and ps.")
    ap.add_argument("--switch", action="store_true",
                    help="everything a stock Switch needs, on this machine's LAN address: "
                         "--bind LAN-IP --port 80 --dns-port 53 --dns-answer LAN-IP "
                         "(needs sudo; each can still be set explicitly)")
    ap.add_argument("--port", type=int, default=None,
                    help="HTTP port (default 8090, or 80 with --switch)")
    ap.add_argument("--bind", default=None,
                    help="HTTP bind address (default 0.0.0.0, or the LAN address with "
                         "--switch or --click-secret)")
    ap.add_argument("--preset", choices=sorted(PRESETS), default=None,
                     help="capture preset: test | mac-mirror | mac-extended | x11 | windows "
                          "(default test)")
    ap.add_argument("--profile", choices=sorted(PROFILES), default=None,
                     help="size profile: sharp 1280x720, balanced 960x540, low 800x450, or text: "
                          "sized for the Switch viewer with better scaling and quality 85, "
                          "for readable words at some cost in frame rate")
    ap.add_argument("--source", default=None,
                    help="explicit capture command writing JPEG to stdout; placeholders "
                         "{w} {h} {fps} {q} (1..100) {qv} (ffmpeg -q:v 1..31)")
    ap.add_argument("--screen", type=int, default=None,
                    help="mac presets: capture \"Capture screen N\" (default 0 for "
                         "mac-mirror, 1 for mac-extended); see --list-displays")
    ap.add_argument("--list-displays", action="store_true",
                    help="macOS: list screens with their size/origin in points and exit")
    ap.add_argument("--display", default=":0.0", help="X11 display for the x11 preset")
    ap.add_argument("--width", type=int, default=None)
    ap.add_argument("--height", type=int, default=None)
    ap.add_argument("--fps", type=int, default=None)
    ap.add_argument("--quality", type=int, default=None,
                    help="1..100 (default 65, or 85 with --profile text)")
    ap.add_argument("--fill", choices=("fit", "crop", "stretch"), default="fit",
                    help="how the picture fills the Switch screen: fit keeps it all with black "
                         "bars, crop cuts the overflow, stretch changes its shape (default fit; "
                         "the viewer's fill button switches live)")
    ap.add_argument("--tiles", type=_parse_grid, default=None, metavar="COLSxROWS",
                    help="send the picture as a grid of tiles, e.g. 4x4, and only the tiles "
                         "that changed: far less for the Switch to decode when most of the "
                         "screen stays still (text, logs). No gain for video or games. Needs "
                         "the WebSocket viewer (/mjpeg is off), and a custom --source must "
                         "emit the tiles itself, e.g. with ffmpeg's untile={tiles}")
    ap.add_argument("--gray", action="store_true",
                    help="capture in greyscale: smaller frames that decode faster; for text")
    ap.add_argument("--dns-port", type=int, default=None,
                    help="also answer DNS A queries on this port (53 needs root)")
    ap.add_argument("--dns-answer", default=None, help="IP to answer with (default: LAN IP)")
    ap.add_argument("--dns-bind", default=None,
                    help="address to bind the DNS responder to (default: --dns-answer); "
                         "binding the LAN IP avoids mDNSResponder on macOS")
    ap.add_argument("--print-source", action="store_true",
                    help="print the resolved capture command and exit (no server)")
    ap.add_argument("--click-secret", default=None,
                    help="enable tap-to-click with this shared secret "
                         "(or set SWITCHDISPLAY_SECRET); without it /click is refused")
    ap.add_argument("--click-display-size", type=_parse_size, default=None, metavar="WxH",
                    help="target display size in POINTS, e.g. 1512x982 (Retina!) — "
                         "omit to map frame pixels 1:1")
    ap.add_argument("--click-display-origin", type=_parse_xy, default=None, metavar="X,Y",
                    help="display origin in global screen coordinates (default 0,0; "
                         "negative needs the = form: --click-display-origin=-1920,0)")
    ap.add_argument("--click-dry-run", action="store_true",
                     help="resolve and log clicks and keys but perform none (safe test)")
    ap.add_argument("--keys", action="store_true",
                    help="forward Joy-Con/touch-pad input as Mac key presses "
                         "(needs --click-secret; only keys in the keymap can be pressed)")
    ap.add_argument("--keymap", action="append", default=[], metavar="NAME=KEY,...",
                    help="remap inputs, e.g. 'btn-a=e,up=up'; KEY 'none' unmaps "
                         "(default: left stick/D-pad -> WASD, A space, B e, X f, Y r, "
                         "L q, R tab, ZL shift, ZR and right-stick press mouse-left, "
                         "+ escape, - m; the right stick moves the pointer)")
    ap.add_argument("--text", action="store_true",
                    help="with --keys: type Switch keyboard text on the Mac, opening the "
                         "keyboard when a click focuses a text field. Allows any text, "
                         "beyond the keymap; it crosses the LAN over plain HTTP")
    ap.add_argument("--allow-host", action="append", default=[],
                    help="additional HTTP Host name allowed (repeatable)")
    ap.add_argument("--click-allow", action="append", default=[], metavar="IP",
                    help="only this client IP may click or receive the secret (repeatable). "
                         "Without it, the first device to open the viewer is the only one "
                         "that can control this machine until the server restarts")
    args = ap.parse_args()
    if args.list_displays:
        return list_displays()
    lan_ip = _lan_ip()
    bind_given = args.bind is not None
    if args.switch:
        if lan_ip.startswith("127.") and not (args.bind and args.dns_answer):
            raise SystemExit("--switch: this machine has no LAN address, so a Switch could not "
                             "reach it. Join the Switch's Wi-Fi network, or name the address "
                             "with --bind IP --dns-answer IP.")
        args.bind = args.bind or lan_ip
        args.port = 80 if args.port is None else args.port
        args.dns_port = 53 if args.dns_port is None else args.dns_port
    args.bind = args.bind or "0.0.0.0"
    args.port = 8090 if args.port is None else args.port
    args.dns_port = args.dns_port or 0

    pw, ph, pf = PRESETS[args.preset or "test"]
    if args.profile:
        pw, ph = PROFILES[args.profile]
    if args.profile == "text" and args.fill == "crop":
        ph = 830  # crop draws the full width, so frames need the width, not the height
    if args.quality is None:
        args.quality = 85 if args.profile == "text" else 65
    if args.width is None:
        args.width = pw
    if args.height is None:
        args.height = ph
    if args.fps is None:
        args.fps = pf
    if args.width <= 0 or args.height <= 0:
        raise SystemExit("--width and --height must be positive")
    if args.fps <= 0:
        raise SystemExit("--fps must be positive")
    if not 1 <= args.quality <= 100:
        raise SystemExit("--quality must be between 1 and 100")
    if not 1 <= args.port <= 65535:
        raise SystemExit("--port must be between 1 and 65535")
    if not 0 <= args.dns_port <= 65535:
        raise SystemExit("--dns-port must be between 0 and 65535")
    if args.tiles:
        # every tile must come out the same, even-sided size
        args.width -= args.width % (2 * args.tiles[0])
        args.height -= args.height % (2 * args.tiles[1])
        if min(args.width, args.height) <= 0:
            raise SystemExit("--tiles: the frame is too small for that grid")

    cmd = resolve_capture(args)
    if args.print_source:
        print(_shown(cmd))
        return 0
    if not args.source and args.preset in ("mac-mirror", "mac-extended"):
        # otherwise ffmpeg fails on "Capture screen N" and is restarted forever
        displays, wanted = mac_displays(), _mac_screen(args)
        if displays and not 0 <= wanted < len(displays):
            raise SystemExit(
                f"screen {wanted} does not exist: this Mac has {len(displays)} active "
                f"display{'s' if len(displays) != 1 else ''} (screen 0"
                f"{'..%d' % (len(displays) - 1) if len(displays) > 1 else ''}). "
                + ("--preset mac-extended captures a second display; with one display use "
                   "--preset mac-mirror. " if args.screen is None else "")
                + "See --list-displays.")

    from http.server import ThreadingHTTPServer
    import socketserver

    class LocalThreadingHTTPServer(ThreadingHTTPServer):
        # HTTPServer.server_bind calls getfqdn(), which can block on an offline
        # host; the server never needs a reverse-DNS name.
        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
    secret = args.click_secret or os.environ.get("SWITCHDISPLAY_SECRET") or ""
    clicker = None
    if _linux():  # input goes to the display that is captured, else to $DISPLAY
        X11_DISPLAY[0] = args.display if args.preset == "x11" and not args.source else None
    if secret:
        size, origin = args.click_display_size, args.click_display_origin
        if size is None and _linux():
            size = x11_screen_size()
            if size:
                print(f"[click] X screen: {size[0]}x{size[1]} pixels (auto-detected)", flush=True)
        screen = _mac_screen(args) if args.preset in ("mac-mirror", "mac-extended") else None
        if screen is not None and size is None:
            match = [d for d in mac_displays() if d["screen"] == screen]
            if match:
                size = match[0]["size"]
                origin = match[0]["origin"] if origin is None else origin
                print(f"[click] screen {screen}: {size[0]}x{size[1]} points at "
                      f"{origin[0]},{origin[1]} (auto-detected)", flush=True)
            else:
                print(f"[click] warning: screen {screen} not found; see --list-displays",
                      flush=True)
        clicker = Clicker(
            secret=secret,
            display_size=size,
            origin=origin or (0, 0),
            dry_run=args.click_dry_run,
            # only geometry that was auto-detected follows later display changes
            screen=screen if args.click_display_size is None and size else None,
            follow_origin=args.click_display_origin is None,
        )
    injector = None
    if args.text and not args.keys:
        raise SystemExit("--text needs --keys")
    if args.keys:
        if not clicker:
            raise SystemExit("--keys needs --click-secret (or SWITCHDISPLAY_SECRET)")
        injector = KeyInjector(parse_keymap(args.keymap), dry_run=args.click_dry_run,
                               bounds=(*clicker.origin, *clicker.display_size)
                               if clicker.display_size else None,
                               text_enabled=args.text, geometry=clicker)
    if clicker and args.bind == "0.0.0.0":
        args.bind = lan_ip
        print(f"[http] click enabled; binding to LAN IP {lan_ip} instead of 0.0.0.0", flush=True)
    allowed_hosts = _allowed_hosts(args.bind, lan_ip, args.allow_host)
    dns_sock = None
    if args.dns_port:
        answer = args.dns_answer or lan_ip
        try:
            socket.inet_aton(answer)
        except OSError:
            raise SystemExit(f"--dns-answer: {answer!r} is not an IPv4 address")
        dns_bind = args.dns_bind or answer
        dns_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        dns_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            dns_sock.bind((dns_bind, args.dns_port))
        except OSError as exc:
            raise SystemExit(_bind_help("DNS", dns_bind, args.dns_port, exc))
    # A preset that sends no first frame is stuck; a custom --source may just be slow
    # to start (a portal dialog, say), so that one is only restarted when it exits.
    hub = Hub(cmd, restart_stalled=not args.source, tiles=args.tiles)
    # the Mac itself may always control: loopback, or its own LAN address
    gate = ControlGate(args.click_allow, local={lan_ip, args.bind} - {"0.0.0.0", "::"})
    try:
        server = LocalThreadingHTTPServer(
            (args.bind, args.port),
            make_handler(hub, clicker, allowed_hosts, set(args.click_allow), injector,
                         args.fill, gate))
    except OSError as exc:
        raise SystemExit(_bind_help("HTTP", args.bind, args.port, exc))
    server.daemon_threads = True
    if hasattr(os, "geteuid") and os.geteuid() == 0 and os.environ.get("SUDO_UID"):
        import pwd
        uid = int(os.environ["SUDO_UID"])
        gid = int(os.environ["SUDO_GID"]) if os.environ.get("SUDO_GID") else pwd.getpwuid(uid).pw_gid
        try:
            os.setgroups([])
        except OSError:
            pass
        os.setgid(gid)
        os.setuid(uid)
        print(f"[priv] dropped privileges to uid={uid} gid={gid}", flush=True)
    try:
        hub.start()
    except OSError as exc:
        raise SystemExit(f"cannot start the capture command ({exc}). The presets need ffmpeg: "
                         "brew install ffmpeg (macOS), your package manager (Linux) or "
                         "winget install ffmpeg (Windows).")
    if dns_sock:
        threading.Thread(target=dns_responder,
                         args=(dns_sock, answer,
                               ["conntest.nintendowifi.net", "ctest.cdn.nintendo.net"]),
                         daemon=True).start()
    shown = args.bind
    print(f"[http] http://{shown}:{args.port}/  (viewer, /ws, /mjpeg, /click, /health)", flush=True)
    if shown.startswith("127.") and not bind_given:
        print("[http] warning: no LAN address was found, so only this machine can open that. "
              "Restart once the network is up, or pass --bind IP.", flush=True)
    elif args.switch and not bind_given:
        print(f"[http] {lan_ip} was picked as this machine's LAN address. If the Switch is on "
              "another network (a VPN can take over the default route), pass --bind IP "
              "--dns-answer IP.", flush=True)
    print(f"[src ] {_shown(cmd)}", flush=True)
    if args.tiles:
        print(f"[src ] tiles {args.tiles[0]}x{args.tiles[1]}: only changed tiles are sent "
              "(WebSocket viewer only)", flush=True)
    if clicker:
        size = clicker.display_size or "frame size"
        if clicker.display_size is None:
            print("[click] warning: --click-display-size omitted; mapping to frame size", flush=True)
        print(f"[click] tap-to-click ON{' (DRY RUN)' if clicker.dry_run else ''} "
              f"secret=set display={size} origin={clicker.origin}", flush=True)
        if args.click_allow:
            print(f"[lock] control allowed only from {', '.join(sorted(args.click_allow))}",
                  flush=True)
        else:
            print("[lock] the first device to open the viewer becomes the only one that can "
                  "control this machine (others are view-only)", flush=True)
        if not clicker.dry_run and _linux():
            try:
                _x11()
                if os.environ.get("XDG_SESSION_TYPE") == "wayland":
                    print("[click] note: this is a Wayland session. Input goes through X11, "
                          "so only XWayland applications will react to it.", flush=True)
            except OSError as exc:
                print(f"[click] warning: input will be refused: {exc}. It needs an X11 "
                      "session (or XWayland) with the XTest extension.", flush=True)
        elif not clicker.dry_run and sys.platform != "darwin":
            print("[click] warning: clicks, keys and text are implemented on macOS and "
                  "Linux/X11 only; here they will be refused (viewing works).", flush=True)
        if not clicker.dry_run and accessibility_trusted(prompt=True) is False:
            print(f"[click] warning: taps will be refused until you {ACCESSIBILITY_HELP}. "
                  "macOS has been asked to show its permission prompt.", flush=True)
    else:
        print("[click] tap-to-click OFF (no --click-secret / SWITCHDISPLAY_SECRET)", flush=True)
    if injector:
        shown = ("up", "left", "down", "right", "btn-a", "btn-b", "btn-x", "btn-y",
                 "btn-l", "btn-r", "btn-zl", "btn-zr", "btn-rstick", "btn-plus", "btn-minus",
                 "enter")
        print(f"[keys] Joy-Con/touch input ON{' (DRY RUN)' if args.click_dry_run else ''}: " +
              " ".join(f"{n}={injector.keymap[n]}" for n in shown if n in injector.keymap
                       and not (args.text and n == "btn-minus")),  # the viewer keeps - for the keyboard
              flush=True)
        if args.text:
            print("[text] Switch keyboard ON: - or kbd opens it; any text can be typed on this "
                  "host, sent over plain HTTP", flush=True)
    def _terminate(signum, frame):
        raise KeyboardInterrupt  # run the finally below: ffmpeg is in its own session
    signal.signal(signal.SIGTERM, _terminate)
    if hasattr(signal, "SIGHUP"):  # not on Windows
        signal.signal(signal.SIGHUP, _terminate)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if injector:
            injector.close()
        hub.stop()
        server.server_close()
        if dns_sock:
            dns_sock.close()
    return 0


def _bind_help(what: str, addr: str, port: int, exc: OSError) -> str:
    hint = ""
    if hasattr(os, "geteuid") and (isinstance(exc, PermissionError)
                                    or (port < 1024 and os.geteuid() != 0)):
        hint = " Ports below 1024 need sudo."
    return f"cannot bind {what} to {addr}:{port} ({exc.strerror or exc}).{hint}"


def _lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def _strip_host_port(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    if host.count(":") == 1:
        return host.split(":", 1)[0]
    return host


def _allowed_hosts(bind: str, lan_ip: str, allow_hosts: list[str]) -> set[str]:
    """Build Host values, replacing wildcard binds with the effective LAN IP."""
    hosts = {"localhost", "127.0.0.1", "::1", "conntest.nintendowifi.net",
             "ctest.cdn.nintendo.net", lan_ip.lower()}
    if bind not in ("0.0.0.0", "::"):
        hosts.add(_strip_host_port(bind))
    hosts.update(_strip_host_port(h) for h in allow_hosts)
    return hosts


if __name__ == "__main__":
    sys.exit(main())
