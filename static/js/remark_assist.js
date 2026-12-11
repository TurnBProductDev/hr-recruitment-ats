/* Remarks helper: a mic button (speak your remarks) and an AI "Tidy up"
 * suggestion under every <textarea data-remark-assist>.
 *
 * - Mic: the browser's own speech recognition (Chrome, Edge, Safari;
 *   English - India). Words are added to the box as you speak. Where it
 *   isn't available (e.g. Firefox) the button is hidden - the phone
 *   keyboard's mic still works in any box.
 * - Tidy up: after you stop speaking, pause typing, or click "Tidy up",
 *   the text goes to /hr/ai/tidy-remarks/ (chatbot/remarks.py), which fixes
 *   grammar and summarises anything over 100 words. The result is only a
 *   suggestion - "Use this" puts it in the box, "Keep mine" leaves your
 *   text. Nothing is saved until the form itself is submitted.
 *
 * window.RemarkAssist.listen() is reused by the Ask the ATS mic.
 */
(function () {
  'use strict';
  var script = document.currentScript;
  var TIDY_URL = script && script.getAttribute('data-tidy-url');
  var SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  var MOBILE = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
  var PAUSE_MS = 2500;
  var MIN_WORDS = 3;

  var css = '' +
    '.ra-bar{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:4px;font-size:.74rem}' +
    '.ra-btn{border:1px solid var(--border-color,#ccd);background:var(--bg-surface,#fff);color:var(--text-primary,#222);' +
    'border-radius:999px;padding:2px 10px;font-size:.74rem;line-height:1.6;cursor:pointer}' +
    '.ra-btn:hover{border-color:var(--primary-green,#0e6f6b)}' +
    '.ra-btn.ra-on{background:#dc3545;border-color:#dc3545;color:#fff;animation:ra-pulse 1.2s ease-in-out infinite}' +
    '@keyframes ra-pulse{50%{box-shadow:0 0 0 4px rgba(220,53,69,.25)}}' +
    '.ra-status{color:var(--text-muted,#6c757d);flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis}' +
    '.ra-suggest{margin-top:6px;border:1px solid var(--primary-green,#0e6f6b);border-radius:8px;padding:8px 10px;' +
    'background:var(--bg-hover,#f3f8f7);font-size:.8rem}' +
    '.ra-suggest[hidden]{display:none}' +
    '.ra-suggest .ra-head{font-weight:600;font-size:.72rem;color:var(--primary-green,#0e6f6b);margin-bottom:3px}' +
    '.ra-suggest .ra-text{white-space:pre-wrap;color:var(--text-primary,#222)}' +
    '.ra-suggest .ra-actions{display:flex;gap:6px;margin-top:6px}' +
    '.ra-use{background:var(--primary-green,#0e6f6b);border-color:var(--primary-green,#0e6f6b);color:#fff}' +
    '@media (prefers-reduced-motion: reduce){.ra-btn.ra-on{animation:none}}';
  var style = document.createElement('style');
  style.textContent = css;
  document.head.appendChild(style);

  function csrf() {
    var el = document.querySelector('[name=csrfmiddlewaretoken]');
    if (el) return el.value;
    var m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : '';
  }
  function words(t) { return (t || '').trim().split(/\s+/).filter(Boolean).length; }
  function fire(el) {
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  }

  var MIC_ERRORS = {
    'not-allowed': 'Microphone is blocked - allow it in the browser (the lock icon by the address).',
    'service-not-allowed': 'Microphone is blocked - allow it in the browser.',
    'no-speech': "Didn't hear anything - tap the mic and speak.",
    'audio-capture': 'No microphone found.',
    'network': 'Speech recognition needs an internet connection.'
  };

  // One recogniser at a time. opts: onText(finalChunk), onInterim(text),
  // onError(message), onEnd(). Returns {stop} or null if not supported.
  var active = null;
  function listen(opts) {
    if (!SR) return null;
    if (active) active.stop();
    var rec = new SR();
    rec.lang = 'en-IN';
    rec.continuous = !MOBILE;     // phones repeat words in continuous mode
    rec.interimResults = true;
    var handle = {stopped: false, stop: function () {
      if (handle.stopped) return;
      handle.stopped = true;
      try { rec.stop(); } catch (e) { /* already stopped */ }
    }};
    rec.onresult = function (e) {
      var interim = '';
      for (var i = e.resultIndex; i < e.results.length; i++) {
        var r = e.results[i];
        if (r.isFinal) { if (opts.onText) opts.onText(r[0].transcript); }
        else { interim += r[0].transcript; }
      }
      if (opts.onInterim) opts.onInterim(interim);
    };
    rec.onerror = function (e) {
      if (e.error === 'aborted') return;
      if (opts.onError) opts.onError(MIC_ERRORS[e.error] || 'The mic stopped (' + e.error + ').');
    };
    rec.onend = function () {
      if (active === handle) active = null;
      if (opts.onEnd) opts.onEnd();
    };
    try { rec.start(); } catch (e) { return null; }
    active = handle;
    return handle;
  }

  function appendSpoken(ta, chunk) {
    chunk = (chunk || '').trim();
    if (!chunk) return;
    var cur = ta.value.replace(/\s+$/, '');
    if (!cur || /[.!?]$/.test(cur)) chunk = chunk.charAt(0).toUpperCase() + chunk.slice(1);
    ta.value = cur ? cur + ' ' + chunk : chunk;
  }

  function enhance(ta) {
    if (!ta || ta.getAttribute('data-ra-ready')) return;
    ta.setAttribute('data-ra-ready', '1');

    var bar = document.createElement('div');
    bar.className = 'ra-bar';
    var mic = null;
    if (SR) {
      mic = document.createElement('button');
      mic.type = 'button'; mic.className = 'ra-btn';
      mic.innerHTML = '<i class="bi bi-mic-fill"></i> Speak';
      mic.title = 'Speak your remarks (English)';
      bar.appendChild(mic);
    }
    var tidyBtn = null;
    if (TIDY_URL) {
      tidyBtn = document.createElement('button');
      tidyBtn.type = 'button'; tidyBtn.className = 'ra-btn';
      tidyBtn.innerHTML = '<i class="bi bi-stars"></i> Tidy up';
      tidyBtn.title = 'Let AI fix grammar and shorten long remarks - you choose whether to use it';
      bar.appendChild(tidyBtn);
    }
    var status = document.createElement('span');
    status.className = 'ra-status';
    status.setAttribute('aria-live', 'polite');
    bar.appendChild(status);

    var box = document.createElement('div');
    box.className = 'ra-suggest'; box.hidden = true;
    box.innerHTML = '<div class="ra-head"><i class="bi bi-stars"></i> Suggested remarks</div>' +
      '<div class="ra-text"></div><div class="ra-actions">' +
      '<button type="button" class="ra-btn ra-use">Use this</button>' +
      '<button type="button" class="ra-btn ra-keep">Keep mine</button></div>';
    var boxText = box.querySelector('.ra-text');

    ta.insertAdjacentElement('afterend', box);
    ta.insertAdjacentElement('afterend', bar);

    var lastChecked = null, reqId = 0, timer = null, listening = null, beforeSpeech = '';

    function say(text) { status.textContent = text || ''; }
    function hide() { box.hidden = true; }

    function request(auto) {
      if (!TIDY_URL) return;
      clearTimeout(timer);
      var text = ta.value.trim();
      if (words(text) < MIN_WORDS) { if (!auto) say('Write or say a few words first.'); return; }
      if (auto && text === lastChecked) return;
      lastChecked = text;
      var id = ++reqId;
      say('Checking your remarks…');
      fetch(TIDY_URL, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest', 'X-CSRFToken': csrf()},
        body: JSON.stringify({text: text})
      })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (d) {
          if (id !== reqId) return;
          if (ta.value.trim() !== text) { say(''); return; }   // changed meanwhile
          if (d.error) { say(d.error); return; }
          if (!d.changed) { hide(); say(auto ? '' : 'Looks good - no changes needed.'); return; }
          boxText.textContent = d.suggestion;
          box.setAttribute('data-source', text);
          box.hidden = false;
          say('');
        })
        .catch(function () { if (id === reqId) say('Could not reach the AI - your remarks are unchanged.'); });
    }

    box.querySelector('.ra-use').addEventListener('click', function () {
      ta.value = boxText.textContent;
      lastChecked = ta.value.trim();
      hide(); say('Suggestion used - you can still edit it.');
      fire(ta);
      ta.focus();
    });
    box.querySelector('.ra-keep').addEventListener('click', function () {
      lastChecked = ta.value.trim();
      hide(); say('');
      ta.focus();
    });

    ta.addEventListener('input', function () {
      if (!box.hidden && box.getAttribute('data-source') !== ta.value.trim()) hide();
      if (listening) return;
      clearTimeout(timer);
      timer = setTimeout(function () { request(true); }, PAUSE_MS);
    });
    ta.addEventListener('focus', function () {
      if (!box.hidden && box.getAttribute('data-source') !== ta.value.trim()) hide();
    });
    if (tidyBtn) tidyBtn.addEventListener('click', function () { request(false); });

    function stopMic() { if (listening) listening.stop(); }
    if (mic) {
      mic.addEventListener('click', function () {
        if (listening) { stopMic(); return; }
        beforeSpeech = ta.value;
        hide(); clearTimeout(timer);
        listening = listen({
          onText: function (chunk) { appendSpoken(ta, chunk); fire(ta); },
          onInterim: function (t) { say(t ? 'Hearing: ' + t : 'Listening… tap Stop when done.'); },
          onError: function (m) { say(m); },
          onEnd: function () {
            listening = null;
            mic.classList.remove('ra-on');
            mic.innerHTML = '<i class="bi bi-mic-fill"></i> Speak';
            if (ta.value !== beforeSpeech) { request(true); } else if (/Hearing|Listening/.test(status.textContent)) { say(''); }
          }
        });
        if (!listening) { say('Could not start the mic in this browser.'); return; }
        mic.classList.add('ra-on');
        mic.innerHTML = '<i class="bi bi-stop-fill"></i> Stop';
        say('Listening… tap Stop when done.');
      });
    }
    ta._raReset = function () { stopMic(); hide(); clearTimeout(timer); reqId++; say(''); };
  }

  function enhanceAll(root) {
    (root || document).querySelectorAll('textarea[data-remark-assist]').forEach(enhance);
  }
  // A closed popup forgets its suggestion and stops the mic, so it doesn't
  // reappear next time the popup opens for a different action.
  document.addEventListener('hidden.bs.modal', function (e) {
    e.target.querySelectorAll('textarea[data-ra-ready]').forEach(function (ta) {
      if (ta._raReset) ta._raReset();
    });
  });

  window.RemarkAssist = {listen: listen, supported: !!SR, enhance: enhance, enhanceAll: enhanceAll};
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { enhanceAll(); });
  } else {
    enhanceAll();
  }
})();
