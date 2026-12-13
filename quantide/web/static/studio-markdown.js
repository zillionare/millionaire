/* Studio Markdown renderer: offline, no raw HTML, sandboxed diagrams.
 *
 * The server stores every assistant reply as inert text.  This script turns a
 * `.studio-markdown` block into formatted HTML with a Markdown engine whose
 * `html` rule is disabled, so model-authored HTML is shown as text and never
 * executed.  Links are restricted to http(s)/mailto and relative targets;
 * images are not fetched.  Fenced math and diagrams are enhanced only after a
 * local bundle loads.  Mermaid parses the reply inside an `iframe sandbox`
 * with an opaque origin and no network access, and its SVG is displayed in a
 * second, script-free sandbox; so a diagram cannot read the app, run script,
 * submit a form, navigate, or reach the network.  When anything is missing the
 * readable source stays in place.
 */
(function () {
  'use strict';

  if (window.__studioMarkdownLoaded) {
    return;
  }
  window.__studioMarkdownLoaded = true;

  var VENDOR = '/static/vendor';
  var ASSETS = {
    markdown: VENDOR + '/markdown-it-14.1.0.min.js',
    texmath: VENDOR + '/texmath-1.0.0.js',
    katex: VENDOR + '/katex-0.16.11.min.js',
    katexCss: VENDOR + '/katex-0.16.11-local.min.css',
    highlight: VENDOR + '/highlight-11.9.0.min.js',
    highlightCss: VENDOR + '/highlightjs-11.9.0.min.css',
    mermaid: VENDOR + '/mermaid-8.14.0.min.js',
  };
  var MAX_DIAGRAM_CHARS = 12000;
  var MAX_DIAGRAMS = 12;
  /* Per-diagram work limit inside the sandbox, and the parent deadline that
   * only exists to release a frame that never answers at all. */
  var MERMAID_TIMEOUT_MS = 10000;
  var RENDER_READY_MS = 30000;
  var RENDER_CHANNEL = 'studio-mermaid';
  var DIAGRAM_CSP = [
    "default-src 'none'",
    "img-src data:",
    "style-src 'unsafe-inline'",
    "font-src 'none'",
    "script-src 'none'",
    "connect-src 'none'",
    "frame-src 'none'",
    "object-src 'none'",
    "form-action 'none'",
    "base-uri 'none'",
  ].join('; ');
  /* The rendering frame executes Mermaid in an opaque origin.  Inline script
   * is unavoidable for a srcdoc bundle, so the policy allows only that (plus
   * the eval Mermaid needs); every network, frame, font and form target is
   * denied, which keeps the untrusted diagram source away from the app. */
  var RENDER_CSP = [
    "default-src 'none'",
    "script-src 'unsafe-inline' 'unsafe-eval'",
    "style-src 'unsafe-inline'",
    "img-src data:",
    "font-src data:",
    "connect-src 'none'",
    "frame-src 'none'",
    "object-src 'none'",
    "form-action 'none'",
    "base-uri 'none'",
  ].join('; ');
  var SAFE_SCHEME = /^(https?|mailto):/i;
  var ANY_SCHEME = /^[a-z][a-z0-9+.-]*:/i;

  var loads = {};
  var engine = null;
  var diagramCounter = 0;
  var rendererState = null;
  var rendererFrameEl = null;
  var rendererNonce = null;
  var pendingRenders = Object.create(null);
  var rendererBundlePromise = null;
  var batchChain = Promise.resolve();

  function loadScript(src) {
    if (loads[src]) return loads[src];
    loads[src] = new Promise(function (resolve, reject) {
      var script = document.createElement('script');
      script.src = src;
      script.async = true;
      script.onload = function () { resolve(); };
      script.onerror = function () { reject(new Error('failed to load ' + src)); };
      (document.head || document.body).appendChild(script);
    });
    return loads[src];
  }

  function loadStyle(href) {
    if (loads[href]) return loads[href];
    loads[href] = new Promise(function (resolve) {
      var link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = href;
      link.onload = function () { resolve(); };
      link.onerror = function () { resolve(); };
      (document.head || document.body).appendChild(link);
    });
    return loads[href];
  }

  /** Return a safe link target, or null when the URL scheme must not be used. */
  function safeUrl(raw) {
    var value = String(raw == null ? '' : raw).trim();
    if (!value) return null;
    if (/[\u0000-\u001f\u007f\\]/.test(value)) return null;
    if (ANY_SCHEME.test(value)) {
      return SAFE_SCHEME.test(value) ? value : null;
    }
    if (value.slice(0, 2) === '//') return null;
    return value;
  }

  function escapeHtml(value) {
    return String(value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  /** Wrap a rendered SVG in a script-free document for a sandboxed iframe. */
  function sandboxDocument(svg) {
    return (
      '<!doctype html><html><head><meta charset="utf-8">' +
      '<meta http-equiv="Content-Security-Policy" content="' + DIAGRAM_CSP + '">' +
      '<meta name="referrer" content="no-referrer">' +
      '<style>html,body{margin:0;padding:0;background:transparent;overflow:hidden}' +
      'svg{display:block;max-width:100%;height:auto}</style></head><body>' +
      String(svg || '') +
      '</body></html>'
    );
  }

  function applyLinkSafety(md) {
    md.renderer.rules.link_open = function (tokens, idx, options, env, self) {
      var token = tokens[idx];
      var target = safeUrl(token.attrGet('href'));
      if (target === null) {
        token.attrSet('href', '');
        token.attrSet('data-blocked-link', '1');
        token.attrSet('title', '已阻止不安全的链接');
      } else {
        token.attrSet('href', target);
        token.attrSet('target', '_blank');
        token.attrSet('rel', 'noopener noreferrer');
      }
      return self.renderToken(tokens, idx, options);
    };
    md.renderer.rules.image = function (tokens, idx) {
      var alt = tokens[idx].content || '';
      return '<span class="studio-image-blocked">[图片已阻止] ' + escapeHtml(alt) + '</span>';
    };
    md.renderer.rules.fence = function (tokens, idx) {
      var token = tokens[idx];
      var info = String(token.info || '').trim().split(/\s+/)[0].toLowerCase();
      var code = escapeHtml(token.content);
      if (info === 'mermaid') {
        return (
          '<pre class="studio-diagram" data-studio-diagram="pending">' +
          '<code class="language-mermaid">' + code + '</code></pre>'
        );
      }
      var language = info ? ' class="language-' + escapeHtml(info) + '"' : '';
      return '<pre><code' + language + '>' + code + '</code></pre>';
    };
  }

  function applyMath(md) {
    if (md.__studioMath || !window.texmath || !window.katex) return;
    md.use(window.texmath, {
      engine: window.katex,
      delimiters: ['dollars', 'brackets'],
      katexOptions: { throwOnError: false, strict: 'ignore', trust: false },
    });
    md.__studioMath = true;
  }

  /** Build (or reuse) the configured Markdown engine. */
  function createEngine() {
    if (engine) return engine;
    if (!window.markdownit) throw new Error('markdown engine missing');
    engine = window.markdownit({
      html: false,
      xhtmlOut: false,
      breaks: true,
      linkify: false,
      typographer: false,
    });
    applyLinkSafety(engine);
    applyMath(engine);
    return engine;
  }

  /** Render Markdown text to safe HTML (no DOM access). */
  function renderMarkdown(source) {
    var md = createEngine();
    applyMath(md);
    return md.render(String(source == null ? '' : source));
  }

  function hasMath(source) {
    if (/\$\$|\\\(|\\\[/.test(source)) return true;
    // A single-dollar inline formula; skip currency-like `$5 ... $6` pairs.
    return /(^|[^\\$])\$(?![\s$])[^$\n]*[^\s\\$]\$(?!\d)/.test(source);
  }

  function hasFence(source) {
    return /(^|\n)\s*```/.test(source);
  }

  function hasMermaid(source) {
    return /(^|\n)\s*```\s*mermaid\b/i.test(source);
  }

  function upgradeCode(codeBlock) {
    var code = codeBlock.querySelector('code');
    if (!code || !window.hljs) return;
    var language = String(code.getAttribute('data-language') || '').trim();
    if (!language || !window.hljs.getLanguage(language)) return;
    try {
      code.innerHTML = window.hljs.highlight(code.textContent, {
        language: language,
        ignoreIllegals: true,
      }).value;
      code.classList.add('hljs');
    } catch (error) {
      /* Keep the escaped source. */
    }
  }

  function prepareCode(wrapper) {
    Array.prototype.forEach.call(wrapper.querySelectorAll('pre > code'), function (code) {
      var pre = code.parentNode;
      var match = /(?:^|\s)language-([\w+#.-]+)/.exec(code.className || '');
      var language = match ? match[1] : '';
      code.setAttribute('data-language', language);
      if (pre.getAttribute('data-studio-diagram')) {
        return;
      }
      upgradeCode(pre);
    });
  }

  function wrapTables(wrapper) {
    Array.prototype.forEach.call(wrapper.querySelectorAll('table'), function (table) {
      var parent = table.parentNode;
      if (parent && parent.classList && parent.classList.contains('studio-table-scroll')) return;
      var scroller = document.createElement('div');
      scroller.className = 'studio-table-scroll';
      parent.insertBefore(scroller, table);
      scroller.appendChild(table);
    });
  }

  function hardenLinks(root) {
    Array.prototype.forEach.call(root.querySelectorAll('a[href]'), function (anchor) {
      var href = anchor.getAttribute('href');
      var target = href ? safeUrl(href) : null;
      if (href && target === null) {
        anchor.removeAttribute('href');
        anchor.setAttribute('data-blocked-link', '1');
        return;
      }
      anchor.setAttribute('rel', 'noopener noreferrer');
      anchor.setAttribute('target', '_blank');
    });
  }

  function viewBoxSize(svg) {
    var match = /viewBox="([^"]+)"/i.exec(String(svg || ''));
    if (!match) return null;
    var parts = match[1].trim().split(/[\s,]+/).map(Number);
    if (parts.length !== 4 || !parts[2] || !parts[3]) return null;
    return { width: parts[2], height: parts[3] };
  }

  function diagramFrame(svg) {
    var frame = document.createElement('iframe');
    frame.className = 'studio-diagram__frame';
    frame.setAttribute('sandbox', '');
    frame.setAttribute('referrerpolicy', 'no-referrer');
    frame.setAttribute('loading', 'lazy');
    frame.setAttribute('title', 'Mermaid 图示（沙箱）');
    var size = viewBoxSize(svg);
    frame.style.width = '100%';
    frame.style.border = '0';
    if (size) {
      frame.style.aspectRatio = size.width + ' / ' + size.height;
      frame.style.height = 'auto';
    } else {
      frame.style.height = '320px';
    }
    frame.srcdoc = sandboxDocument(svg);
    return frame;
  }

  function randomNonce() {
    var bytes = new Uint8Array(16);
    if (window.crypto && window.crypto.getRandomValues) {
      window.crypto.getRandomValues(bytes);
    } else {
      for (var i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    }
    var text = '';
    for (var j = 0; j < bytes.length; j += 1) text += (bytes[j] + 256).toString(16).slice(1);
    return text;
  }

  /** Encode a JS value for an inline script without allowing markup breaks. */
  function inlineJson(value) {
    return JSON.stringify(value)
      .replace(/</g, '\\u003c')
      .replace(/>/g, '\\u003e')
      .replace(/&/g, '\\u0026')
      .replace(/\u2028/g, '\\u2028')
      .replace(/\u2029/g, '\\u2029');
  }

  /** Drop script/event remnants from Mermaid output as defence in depth. */
  function sanitizeSvg(svg) {
    return String(svg || '')
      .replace(/<script\b[^>]*>[\s\S]*?<\/script\s*>/gi, '')
      .replace(/(<[^>]*?)\son[a-z]+\s*=\s*(?:"[^"]*"|'[^']*')/gi, '$1')
      .replace(/\s(?:xlink:href|href)\s*=\s*(["'])\s*javascript:[^"']*\1/gi, '');
  }

  /** The app origin, so the sandboxed renderer can target its replies. */
  function appOrigin() {
    var origin = window.location && window.location.origin;
    return typeof origin === 'string' && origin && origin !== 'null' ? origin : '*';
  }

  /**
   * The renderer document: Mermaid parses the untrusted source here, inside an
   * opaque-origin frame.  The trusted local bundle is inline because a
   * sandboxed document cannot load it from its own origin without allowing
   * network access; the policy therefore permits only inline script and the
   * eval Mermaid itself uses, and denies every fetch target.  Diagram jobs are
   * passed as JSON with ``<`` escaped, so the source can never close the
   * script element and is not parsed as markup; only the rendered SVG travels
   * back, through ``postMessage``.
   */
  function rendererDocument(bundle, jobs) {
    var text = String(bundle == null ? '' : bundle);
    /* A bundle containing a script end tag cannot be inlined safely. */
    if (/<\/script/i.test(text)) throw new Error('renderer bundle is not inline-safe');
    var payload = inlineJson(Array.isArray(jobs) ? jobs : []);
    return (
      '<!doctype html><html><head><meta charset="utf-8">' +
      '<meta http-equiv="Content-Security-Policy" content="' + RENDER_CSP + '">' +
      '<meta name="referrer" content="no-referrer">' +
      '</head><body><div id="stage"></div><script>' + text + '<\/script>' +
      '<script>(function () {' +
      'var CHANNEL = ' + JSON.stringify(RENDER_CHANNEL) + ';' +
      'var MAX = ' + MAX_DIAGRAM_CHARS + ';' +
      'var TIMEOUT = ' + MERMAID_TIMEOUT_MS + ';' +
      'var JOBS = ' + payload + ';' +
      'var TARGET = ' + JSON.stringify(appOrigin()) + ';' +
      'var started = false;' +
      'function reply(payload) {' +
      '  payload.channel = CHANNEL;' +
      '  try { parent.postMessage(payload, TARGET); } catch (error) {}' +
      '}' +
      'function ensureEngine() {' +
      '  var mermaid = window.mermaid;' +
      '  if (!mermaid) throw new Error("mermaid missing");' +
      '  if (!started) {' +
      '    started = true;' +
      '    mermaid.initialize({' +
      '      startOnLoad: false,' +
      '      securityLevel: "strict",' +
      '      htmlLabels: false,' +
      '      flowchart: { htmlLabels: false, useMaxWidth: true },' +
      '      maxTextSize: MAX,' +
      '      theme: "neutral",' +
      '      fontFamily: "inherit"' +
      '    });' +
      '  }' +
      '  return mermaid;' +
      '}' +
      'function renderOne(job, next) {' +
      '  var id = String(job.id == null ? "" : job.id);' +
      '  var nonce = String(job.nonce == null ? "" : job.nonce);' +
      '  var source = String(job.source == null ? "" : job.source);' +
      '  var settled = false;' +
      '  function done(ok, value) {' +
      '    if (settled) return;' +
      '    if (ok && !value) return;' +
      '    settled = true;' +
      '    if (timer) clearTimeout(timer);' +
      '    reply(ok ? { id: id, nonce: nonce, ok: true, svg: String(value) }' +
      '              : { id: id, nonce: nonce, ok: false, error: String(value && value.message || value || "render failed") });' +
      '    next();' +
      '  }' +
      '  if (!id || !nonce || !source || source.length > MAX) {' +
      '    reply({ id: id, nonce: nonce, ok: false, error: "invalid job" });' +
      '    next();' +
      '    return;' +
      '  }' +
      '  var timer = setTimeout(function () { done(false, "timeout"); }, TIMEOUT);' +
      '  try {' +
      '    var api = ensureEngine().mermaidAPI || window.mermaid;' +
      '    var stage = document.getElementById("stage");' +
      '    var result = api.render(String(id), source, function (svg) { done(true, svg); }, stage);' +
      '    if (result && typeof result.then === "function") {' +
      '      result.then(function (svg) { done(true, svg); }, function (error) { done(false, error); });' +
      '    }' +
      '  } catch (error) {' +
      '    done(false, error);' +
      '  }' +
      '}' +
      'var index = 0;' +
      'function next() {' +
      '  if (index >= JOBS.length) { reply({ type: "done" }); return; }' +
      '  var job = JOBS[index];' +
      '  index += 1;' +
      '  renderOne(job, next);' +
      '}' +
      'next();' +
      '})();<\/script></body></html>'
    );
  }

  function rendererFrame() {
    if (rendererFrameEl) return rendererFrameEl;
    var frame = document.createElement('iframe');
    frame.className = 'studio-diagram__renderer';
    /* allow-scripts keeps the frame in an opaque origin: without
     * allow-same-origin it cannot read the app document or storage. */
    frame.setAttribute('sandbox', 'allow-scripts');
    frame.setAttribute('aria-hidden', 'true');
    frame.setAttribute('tabindex', '-1');
    frame.setAttribute('referrerpolicy', 'no-referrer');
    frame.setAttribute('title', 'Mermaid 渲染器（沙箱）');
    frame.setAttribute('src', 'about:blank');
    /* Offscreen but laid out: Mermaid measures text with SVG geometry, which a
     * display-hidden frame would report as zero. */
    frame.style.cssText =
      'position:absolute;left:-10000px;top:0;width:600px;height:400px;border:0;pointer-events:none';
    rendererFrameEl = frame;
    return frame;
  }

  function attachRenderer() {
    var frame = rendererFrame();
    if (!frame.parentNode) {
      (document.body || document.documentElement).appendChild(frame);
    }
    return frame;
  }

  function detachRenderer() {
    if (rendererFrameEl && rendererFrameEl.parentNode) {
      rendererFrameEl.parentNode.removeChild(rendererFrameEl);
    }
    rendererFrameEl = null;
  }

  function listenForRenderer() {
    if (listenForRenderer.bound) return;
    listenForRenderer.bound = true;
    window.addEventListener('message', handleRendererMessage);
  }

  function handleRendererMessage(event) {
    var data = event && event.data;
    if (!data || data.channel !== RENDER_CHANNEL) return;
    var batch = rendererState;
    if (!batch || !batch.window || event.source !== batch.window) return;
    if (data.type === 'done') {
      if (batch.finish) batch.finish();
      return;
    }
    var record = pendingRenders[String(data.id || '')];
    if (!record) return;
    if (data.nonce !== record.nonce) return;
    delete pendingRenders[String(data.id)];
    if (data.ok && data.svg) record.resolve(String(data.svg));
    else record.reject(new Error(String(data.error || 'render failed')));
  }

  function loadRendererBundle() {
    if (rendererBundlePromise) return rendererBundlePromise;
    rendererBundlePromise = new Promise(function (resolve, reject) {
      if (typeof window.fetch !== 'function') {
        reject(new Error('fetch unavailable'));
        return;
      }
      window
        .fetch(ASSETS.mermaid, { credentials: 'same-origin' })
        .then(function (response) {
          if (!response.ok) throw new Error('failed to load ' + ASSETS.mermaid);
          return response.text();
        })
        .then(resolve, reject);
    });
    return rendererBundlePromise;
  }

  /**
   * Render a batch of diagram sources in one throwaway sandboxed frame.
   * The frame receives the job list as inert JSON at creation time and posts
   * each SVG back; it is discarded once the batch settles, so a parsing
   * failure or a hostile diagram can never affect the next message.
   */
  function renderBatch(sources, bundle) {
    var jobs = [];
    var nonce = rendererNonce || (rendererNonce = randomNonce());
    for (var i = 0; i < sources.length; i += 1) {
      jobs.push({
        id: 'studio-mermaid-' + Date.now().toString(36) + '-' + (diagramCounter += 1),
        nonce: nonce,
        source: String(sources[i]),
      });
    }
    return new Promise(function (resolve) {
      var results = Object.create(null);
      var settled = false;
      var frame = rendererFrame();
      /* The sandbox renders sequentially with one timeout per diagram, so the
       * batch deadline scales with the jobs it was handed. */
      var timer = setTimeout(finish, RENDER_READY_MS + jobs.length * MERMAID_TIMEOUT_MS);
      rendererState = { finish: finish, window: null };
      function finish() {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (rendererState && rendererState.finish === finish) rendererState.finish = null;
        detachRenderer();
        for (var index = 0; index < jobs.length; index += 1) {
          delete pendingRenders[jobs[index].id];
        }
        var output = [];
        for (var index = 0; index < jobs.length; index += 1) {
          output.push(results[jobs[index].id] || null);
        }
        resolve(output);
      }
      for (var index = 0; index < jobs.length; index += 1) {
        (function (job) {
          pendingRenders[job.id] = {
            nonce: nonce,
            resolve: function (svg) { results[job.id] = sanitizeSvg(svg); },
            reject: function () { results[job.id] = null; },
          };
        })(jobs[index]);
      }
      try {
        /* The renderer markup is only supplied once the state and the message
         * listener are in place, so no reply can be missed. */
        attachRenderer();
        listenForRenderer();
        rendererState.window = frame.contentWindow;
        frame.srcdoc = rendererDocument(bundle, jobs);
      } catch (error) {
        finish();
      }
    });
  }

  function renderDiagrams(wrapper, bundle) {
    var nodes = Array.prototype.slice.call(wrapper.querySelectorAll('pre.studio-diagram'));
    var slots = [];
    nodes.forEach(function (node) {
      if (node.getAttribute('data-studio-diagram') !== 'pending') return;
      var code = node.querySelector('code');
      var source = code ? code.textContent.trim() : '';
      if (!source || source.length > MAX_DIAGRAM_CHARS || slots.length >= MAX_DIAGRAMS) {
        // Diagrams beyond the per-message cap stay readable as source.
        node.setAttribute('data-studio-diagram', 'failed');
        return;
      }
      node.setAttribute('data-studio-diagram', 'rendering');
      slots.push({ node: node, source: source });
    });
    if (!slots.length) return;
    batchChain = batchChain
      .catch(function () {})
      .then(function () {
        return renderBatch(
          slots.map(function (slot) { return slot.source; }),
          bundle
        );
      })
      .then(function (svgs) {
        slots.forEach(function (slot, index) {
          var svg = svgs[index];
          if (!svg) {
            slot.node.setAttribute('data-studio-diagram', 'failed');
            return;
          }
          slot.node.innerHTML = '';
          slot.node.appendChild(diagramFrame(svg));
          slot.node.setAttribute('data-studio-diagram', 'rendered');
        });
      })
      .catch(function () {
        slots.forEach(function (slot) {
          slot.node.setAttribute('data-studio-diagram', 'failed');
        });
      });
  }

  function needsDiagramEngine(wrapper) {
    return !!wrapper.querySelector('pre.studio-diagram');
  }

  function finish(root, sourceNode, wrapper) {
    wrapper.className = 'studio-markdown__body';
    prepareCode(wrapper);
    wrapTables(wrapper);
    hardenLinks(wrapper);
    sourceNode.replaceWith(wrapper);
    root.setAttribute('data-enhanced', '1');
    root.removeAttribute('data-markdown-busy');
    if (needsDiagramEngine(wrapper)) {
      /* The bundle is fetched as text and exec'd only inside the sandboxed
       * renderer frame; it never joins the page's own script context. */
      loadRendererBundle()
        .then(function (bundle) { renderDiagrams(wrapper, bundle); })
        .catch(function () {
          Array.prototype.forEach.call(
            wrapper.querySelectorAll('pre.studio-diagram[data-studio-diagram="pending"]'),
            function (node) { node.setAttribute('data-studio-diagram', 'failed'); }
          );
        });
    }
  }

  function enhance(root) {
    if (!root || root.getAttribute('data-enhanced') === '1') return;
    if (root.getAttribute('data-markdown-busy') === '1') return;
    var sourceNode = root.querySelector('[data-markdown-source]');
    if (!sourceNode) return;
    var source = sourceNode.textContent || '';
    if (!source.trim()) return;
    root.setAttribute('data-markdown-busy', '1');

    var extra = [];
    if (hasMath(source)) {
      extra.push(loadStyle(ASSETS.katexCss).then(function () { return loadScript(ASSETS.katex); }));
      extra.push(loadScript(ASSETS.texmath));
    }
    if (hasFence(source)) {
      extra.push(loadStyle(ASSETS.highlightCss).then(function () { return loadScript(ASSETS.highlight); }));
    }
    var engineReady = engine ? Promise.resolve() : loadScript(ASSETS.markdown);

    Promise.all([engineReady].concat(extra))
      .then(function () {
        if (!window.markdownit) throw new Error('markdown engine missing');
        applyMath(createEngine());
        /* Keep the engine output off the live document until the fragments
         * we create ourselves are in place; attached nodes are still inert
         * because parsing `innerHTML` on a detached node never runs scripts. */
        var template = document.createElement('template');
        template.innerHTML = renderMarkdown(source);
        var wrapper = document.createElement('div');
        wrapper.appendChild(template.content);
        finish(root, sourceNode, wrapper);
      })
      .catch(function () {
        root.removeAttribute('data-markdown-busy');
        root.setAttribute('data-enhanced', 'failed');
        /* The inert source stays visible and readable. */
      });
  }

  function enhanceAll(scope) {
    if (!scope || !scope.querySelectorAll) return;
    Array.prototype.forEach.call(scope.querySelectorAll('[data-studio-markdown]'), enhance);
  }

  function boot() {
    enhanceAll(document);
  }

  var internals = {
    renderMarkdown: renderMarkdown,
    safeUrl: safeUrl,
    sandboxDocument: sandboxDocument,
    escapeHtml: escapeHtml,
    viewBoxSize: viewBoxSize,
    diagramFrame: diagramFrame,
    rendererDocument: rendererDocument,
    rendererFrame: rendererFrame,
    inlineJson: inlineJson,
    sanitizeSvg: sanitizeSvg,
    hasMath: hasMath,
    hasMermaid: hasMermaid,
  };

  window.StudioMarkdown = {
    enhance: enhanceAll,
    boot: boot,
    render: renderMarkdown,
    _internals: internals,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
  if (document.body && document.body.addEventListener) {
    document.body.addEventListener('htmx:afterSwap', function (event) {
      var target = event && event.detail && event.detail.target;
      enhanceAll(target || document);
    });
    document.body.addEventListener('htmx:afterSettle', function (event) {
      var target = event && event.detail && event.detail.target;
      enhanceAll(target || document);
    });
  }
})();
