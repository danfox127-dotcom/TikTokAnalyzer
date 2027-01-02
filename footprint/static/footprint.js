/* Footprint — live results for the search and brand pages.
   Everything arrives as Server-Sent Events; nothing here talks to a platform.
   Text from the outside world is only ever set with textContent. */
(function () {
  'use strict';

  var $ = function (sel, root) { return (root || document).querySelector(sel); };

  function el(tag, props, kids) {
    var node = document.createElement(tag);
    Object.keys(props || {}).forEach(function (k) {
      var v = props[k];
      if (v === null || v === undefined || v === false) return;
      if (k === 'text') node.textContent = v;
      else if (k === 'class') node.className = v;
      else node.setAttribute(k, v);
    });
    (kids || []).forEach(function (kid) {
      if (kid) node.appendChild(typeof kid === 'string' ? document.createTextNode(kid) : kid);
    });
    return node;
  }

  function safeHref(url) {
    return /^https?:\/\//i.test(url || '') ? url : null;
  }

  function ago(iso) {
    if (!iso) return '';
    var days = Math.round((Date.now() - new Date(iso).getTime()) / 86400000);
    if (isNaN(days)) return '';
    if (days < 1) return 'today';
    if (days < 60) return days + ' days ago';
    if (days < 730) return Math.round(days / 30) + ' months ago';
    return Math.round(days / 365) + ' years ago';
  }

  /* ------------------------------------------------------------ colour mode */
  function initMode() {
    var buttons = document.querySelectorAll('.mode button');
    var current = 'auto';
    try { current = localStorage.getItem('fp-mode') || 'auto'; } catch (e) {}
    function apply(mode) {
      if (mode === 'auto') document.documentElement.removeAttribute('data-theme');
      else document.documentElement.setAttribute('data-theme', mode);
      buttons.forEach(function (b) { b.setAttribute('aria-pressed', String(b.dataset.mode === mode)); });
      try { localStorage.setItem('fp-mode', mode); } catch (e) {}
    }
    buttons.forEach(function (b) { b.addEventListener('click', function () { apply(b.dataset.mode); }); });
    apply(current);
  }

  /* --------------------------------------------------- health chip, polled */
  function initHealthChip() {
    var chip = $('#health-chip');
    if (!chip || !chip.classList.contains('running')) return;
    var timer = setInterval(function () {
      fetch('/health/progress').then(function (r) { return r.json(); }).then(function (s) {
        var label = chip.lastChild;
        if (s.running) {
          label.textContent = ' Checking sites… ' + s.progress.done + '/' + s.progress.total;
        } else {
          chip.classList.remove('running');
          label.textContent = ' ' + s.working + ' sites working · ' + s.set_aside + ' set aside';
          clearInterval(timer);
        }
      }).catch(function () { clearInterval(timer); });
    }, 4000);
  }

  /* ------------------------------------------------------------ the 24h chart */
  function drawClock(bars, labels, hint) {
    bars.textContent = '';
    labels.textContent = '';
    var peak = Math.max.apply(null, hint.histogram) || 1;
    var q = hint.quiet_utc;
    hint.histogram.forEach(function (n, h) {
      var quiet = q && ((q[0] <= q[1] && h >= q[0] && h < q[1]) || (q[0] > q[1] && (h >= q[0] || h < q[1])));
      var bar = el('span', { class: quiet ? 'quiet' : '', title: (h < 10 ? '0' : '') + h + ':00 UTC · ' + n + ' posts' });
      bar.style.height = (100 * n / peak) + '%';
      bars.appendChild(bar);
      labels.appendChild(el('span', { text: h % 3 === 0 ? String(h) : '' }));
    });
  }

  var STATE_WORDS = {
    found: 'Found', not_found: 'Not found', unclear: 'Unclear', cant_exist: "Can't exist", skipped: 'Set aside'
  };
  var PLAIN = {
    confirmed: 'Looks like a real profile, and not like a "no such account" page.',
    likely: 'Only one sign to check here, but the site did say no to a made-up name.'
  };
  var BAND_WORDS = {
    confirmed: 'Confirmed the same',
    very_likely: 'Very likely the same', possibly: 'Possibly the same', no_evidence: 'No evidence'
  };

  /* What else the profile says, folded away; every line names its source. */
  function moreAbout(p) {
    var src = p.sources || {}, meta = p.schema_meta || {}, rows = [];
    function add(label, value, source) { if (value) rows.push([label, value, source]); }
    (p.verified_proofs || []).forEach(function (v) { add('Proven link', v.target, v.source); });
    (p.emails || []).forEach(function (e) { add('Email', e, src['email ' + e] || src.emails); });
    add('Works as', meta.job_title, src.job_title);
    add('Part of', (p.orgs || []).join(', '), src.orgs);
    add('Studied at', meta.alumni_of, src.alumni_of);
    add('Topics', (p.topics || []).join(', '), src.topics);
    add('Repositories', meta.repositories, src.repositories);
    if (!rows.length) return null;
    return el('details', { class: 'more-about' }, [el('summary', { text: 'More from this profile' }), el('dl', {},
      rows.map(function (row) {
        return el('div', {}, [el('dt', { text: row[0] }),
          el('dd', {}, [el('span', { text: row[1] }), row[2] ? el('span', { class: 'src', text: row[0] === 'Proven link' ? row[2] : 'from ' + row[2] }) : null])]);
      }))]);
  }

  /* A found account's public details, drawn into its .who slot. */
  function drawWho(who, p) {
    who.textContent = '';
    var pic = p.photo_thumb || safeHref(p.avatar_url);
    who.appendChild(pic ? el('img', { src: pic, alt: '', loading: 'lazy', referrerpolicy: 'no-referrer' }) : el('span', { class: 'ph' }));
    var facts = el('div', { class: 'facts' });
    if (p.hidden) facts.appendChild(el('span', { class: 'hidden-note', text: p.note }));
    if (p.location) facts.appendChild(el('span', { text: '📍 ' + p.location }));
    if (p.last_active) facts.appendChild(el('span', { text: 'active ' + ago(p.last_active) }));
    else if (p.created_at) facts.appendChild(el('span', { text: 'joined ' + ago(p.created_at) }));
    if (p.links && p.links.length) facts.appendChild(el('span', { text: p.links.length + (p.links.length === 1 ? ' link' : ' links') }));
    who.appendChild(el('div', {}, [
      p.display_name ? el('div', { class: 'dn', text: p.display_name }) : null,
      p.bio ? el('div', { class: 'bio', text: p.bio }) : null,
      facts,
      moreAbout(p)
    ]));
  }

  /* The "same person?" scores. Returns false when there's nothing to compare. */
  function drawMatch(a, searched, main, grid, brief) {
    var sites = Object.keys(a.profiles);
    if (sites.length < 2) return false;
    // The username is only worth showing when it isn't the one searched for.
    function label(key) {
      var p = a.profiles[key];
      if (!p) return key;
      return p.name + (p.username.toLowerCase() === (searched || '').toLowerCase() ? '' : ' @' + p.username);
    }
    main.textContent = a.main.length > 1
      ? (a.main.every(function (k) { return a.profiles[k].band === 'confirmed'; }) ? 'Confirmed' : 'Very likely')
        + ' the same person or brand: ' + a.main.map(label).join(' · ') + '.'
      : 'No two accounts here show strong evidence of being the same person.';
    grid.textContent = '';
    sites.sort(function (x, y) { return a.profiles[y].score - a.profiles[x].score; });
    if (brief) {
      var all = sites.length;
      sites = sites.filter(function (s) { return a.profiles[s].band !== 'no_evidence'; });
      if (all > sites.length) main.textContent += ' ' + count(all - sites.length, 'other account') + ' showed no evidence either way.';
    }
    sites.forEach(function (s) {
      var m = a.profiles[s];
      var bar = el('div', { class: 'scorebar' }, [el('span')]);
      bar.firstChild.style.width = m.score + '%';
      var reasons = el('ul');
      m.reasons.concat(m.notes || []).forEach(function (r) {
        reasons.appendChild(el('li', { class: / \(\u2212\d+\)$/.test(r) ? 'against' : / \(proof\)$/.test(r) ? 'proof' : null, text: r }));
      });
      if (!m.reasons.length && !(m.notes || []).length) reasons.appendChild(el('li', { text: 'Nothing on the profile links it to the others.' }));
      grid.appendChild(el('div', { class: 'match-card' }, [
        el('div', { class: 'head' }, [
          el('strong', { text: label(s) }),
          el('span', { class: 'band ' + m.band, text: BAND_WORDS[m.band] + ' · ' + m.score })
        ]),
        m['with'] ? el('div', { class: 'why', text: 'compared with ' + label(m['with']) }) : null,
        bar, reasons
      ]));
    });
    return true;
  }

  /* ------------------------------------------------- where their links lead */
  var PROOF = { keybase_proof: 1, rel_me_bidirectional: 1, external_id_match: 1, atproto_dns: 1 };

  var KIND = { direct_link: 'Link', hub_transitive: 'On their link page', photo_match: 'Same photo',
    keybase_proof: 'Signed proof', rel_me_bidirectional: 'Proven link', external_id_match: 'Same account number',
    atproto_dns: 'Proven link', contradiction: "Doesn't fit" };

  function count(n, one, many) { return n + ' ' + (n === 1 ? one : many || one + 's'); }

  function Pivots() {
    var box = $('#pivots'), tiles = {}, found = 0, checked = 0, planned = null;

    function list(id, rows) {
      var d = $(id);
      $('.n', d).textContent = rows.length;
      var ul = $('ul', d);
      ul.textContent = '';
      rows.forEach(function (r) { ul.appendChild(el('li', {}, [el('span', { class: 'k' }, [r[0]]), el('span', { class: 'v', text: r[1] })])); });
      d.hidden = !rows.length;
    }

    this.reset = function () {
      tiles = {}; found = 0; checked = 0; planned = null;
      box.hidden = true;
      $('#pv-tiles').textContent = ''; $('#pv-svg').textContent = ''; $('#pv-status').textContent = '';
      ['#pv-map', '#pv-why', '#pv-pages'].forEach(function (s) { $(s).hidden = true; });
    };

    this.start = function (s) {
      planned = s;
      box.hidden = false;
      $('#pv-status').textContent = 'Opening ' + count(s.pages.length, 'page') + ' and checking the accounts they name…';
    };

    this.result = function (r) {
      checked += 1;
      if (r.status === 'found') found += 1;
      var t = el('article', { class: 'tile just ' + r.status + ' ' + (r.confidence || '') }, [
        el('div', { class: 'site', text: r.name + ' @' + r.username }),
        el('div', { class: 'state' }, [STATE_WORDS[r.status] || r.status]),
        el('a', { href: safeHref(r.url), target: '_blank', rel: 'noopener', text: r.url.replace(/^https?:\/\/(www\.)?/, '') }),
        el('div', {}, [el('span', { class: 'badge via', title: r.discovered_via.via_url, text: 'via ' + r.discovered_via.from_site })]),
        r.status === 'found' ? el('div', { class: 'who' }) : el('div', { class: 'why', text: r.reason })
      ]);
      tiles[r.key] = t;
      $('#pv-tiles').appendChild(t);
    };

    this.details = function (p) {
      var who = tiles[p.key] && $('.who', tiles[p.key]);
      if (who) drawWho(who, p);
    };

    this.graph = function (g) {
      var nodes = {};
      g.nodes.forEach(function (n) { nodes[n.id] = n; });
      function name(id) { var n = nodes[id]; return n.label + (n.username ? ' @' + n.username : ''); }
      var edges = g.edges.filter(function (e) { return e.kind !== 'handle_reuse'; });
      if (planned) {
        $('#pv-status').textContent = checked ? count(found, 'more account') + ' found by following their links.'
          : 'Their links led to no account this search hadn\u2019t already checked.';
      }
      if (!edges.length) return;
      box.hidden = false;
      edges.sort(function (a, b) { return b.weight - a.weight; });
      edges.forEach(function (e) {
        var t = PROOF[e.kind] && (tiles[e.target] || tiles[e.source]);
        if (t && !$('.badge.proof', t)) $('.state', t).appendChild(el('span', { class: 'badge proof', title: e.reason, text: 'proven link' }));
      });
      var proven = {};
      edges.forEach(function (e) { if (PROOF[e.kind]) proven[e.source + '|' + e.target] = 1; });
      list('#pv-why', edges.filter(function (e) { return PROOF[e.kind] || !proven[e.source + '|' + e.target]; })
        .map(function (e) { return [KIND[e.kind] || 'Link', e.reason]; }));
      list('#pv-pages', g.nodes.filter(function (n) { return n.kind === 'page'; }).map(function (n) {
        return [el('a', { href: safeHref(n.url), target: '_blank', rel: 'noopener', text: n.url.replace(/^https?:\/\/(www\.)?/, '').replace(/\/$/, '') }),
          (n.title ? n.title + ' — ' : '') + n.note + (n.emails.length ? '. Email on the page: ' + n.emails.join(', ') : '')];
      }));
      drawMap($('#pv-svg'), nodes, edges, name);
      $('#pv-map').hidden = false;
    };
  }

  /* Three columns: the accounts searched, the pages they link to, what those led to. */
  function drawMap(slot, nodes, edges, name) {
    var W = 960, BOX = 230, ROW = 50, TOP = 26, best = {}, cols = [[], [], []], at = {};
    edges.forEach(function (e) {  // strongest first: one line per pair
      var k = [e.source, e.target].sort().join('|');
      if (!best[k]) best[k] = e;
    });
    var used = {};
    Object.keys(best).forEach(function (k) { used[best[k].source] = used[best[k].target] = 1; });
    Object.keys(used).forEach(function (id) {
      var n = nodes[id];
      cols[n.kind === 'page' ? 1 : n.hop ? 2 : 0].push(id);
    });
    cols = [[cols[0], 'This search'], [cols[1], 'Pages they link to'], [cols[2], 'Found through links']]
      .filter(function (c) { return c[0].length; });
    var tallest = Math.max.apply(null, cols.map(function (c) { return c[0].length; }));
    var H = TOP + tallest * ROW, NS = 'http://www.w3.org/2000/svg';
    function s(tag, props, kids) {
      var node = document.createElementNS(NS, tag);
      Object.keys(props).forEach(function (k) { if (k === 'text') node.textContent = props[k]; else node.setAttribute(k, props[k]); });
      (kids || []).forEach(function (kid) { node.appendChild(kid); });
      return node;
    }
    function cut(t, n) { return t.length > n ? t.slice(0, n - 1) + '…' : t; }
    var svg = s('svg', { viewBox: '0 0 ' + W + ' ' + H, role: 'img', 'aria-label': 'How the accounts connect. The list below says the same in words.' });
    var lines = s('g', {}), boxes = s('g', {});
    cols.forEach(function (c, i) {
      // A single column leaves room on the right for the curves within it.
      var x = cols.length === 1 ? 0 : i * (W - BOX) / (cols.length - 1);
      boxes.appendChild(s('text', { x: x, y: 12, 'class': 'head', text: c[1] }));
      var gap = (H - TOP) / c[0].length;
      c[0].forEach(function (id, j) { at[id] = { x: x, y: TOP + gap * (j + .5), col: i }; });
    });
    Object.keys(best).forEach(function (k) {
      var e = best[k], a = at[e.source], b = at[e.target], d;
      if (a.col === b.col) {
        var side = a.col === cols.length - 1 && cols.length > 1 ? -1 : 1;
        var x = side > 0 ? a.x + BOX : a.x, bend = x + side * (30 + Math.min(60, Math.abs(a.y - b.y) / 3));
        d = 'M' + x + ' ' + a.y + ' C' + bend + ' ' + a.y + ' ' + bend + ' ' + b.y + ' ' + x + ' ' + b.y;
      } else {
        if (a.col > b.col) { var t = a; a = b; b = t; }
        var mid = (a.x + BOX + b.x) / 2;
        d = 'M' + (a.x + BOX) + ' ' + a.y + ' C' + mid + ' ' + a.y + ' ' + mid + ' ' + b.y + ' ' + b.x + ' ' + b.y;
      }
      lines.appendChild(s('path', { d: d, 'class': 'edge ' + (PROOF[e.kind] ? 'proof' : e.kind === 'photo_match' ? 'photo' : e.kind === 'contradiction' ? 'conflict' : 'link') },
        [s('title', { text: e.reason })]));
    });
    Object.keys(at).forEach(function (id) {
      var n = nodes[id], p = at[id];
      var under = n.username ? '@' + n.username : n.link_page ? n.url.replace(/^https?:\/\/(www\.)?/, '') : n.title || '';
      boxes.appendChild(s('g', { 'class': 'node' + (n.hop ? ' new' : '') + (n.kind === 'account' && n.status !== 'found' || n.kind === 'page' && !n.theirs ? ' off' : '') }, [
        s('title', { text: name(id) + (n.note ? ' — ' + n.note : '') }),
        s('rect', { x: p.x + 1, y: p.y - 20, width: BOX - 2, height: 40, rx: 8 }),
        s('text', { x: p.x + 12, y: p.y - (under ? 3 : -4), 'class': 'a', text: cut(n.label, 28) }),
        s('text', { x: p.x + 12, y: p.y + 13, 'class': 'b', text: cut(under, 29) })
      ]));
    });
    svg.appendChild(lines); svg.appendChild(boxes);
    slot.textContent = '';
    slot.appendChild(svg);
  }

  /* Email addresses and phone numbers go to the Look up page. */
  function lookupKind(text) {
    var t = (text || '').trim();
    if (/^[A-Za-z0-9._%+'\-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}$/.test(t)) return 'email';
    var digits = t.replace(/\D/g, '');
    if (/^\+?[\d\s().\-]+$/.test(t) && digits.length >= 7 && digits.length <= 15) return 'phone';
    return null;
  }

  /* --------------------------------------------------------- saving results */
  function save(name, type, text) {
    var a = el('a', { href: URL.createObjectURL(new Blob([text], { type: type })), download: name });
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(a.href); }, 5000);
  }

  /* A bio can start with "=", which a spreadsheet would run as a formula. */
  function csv(rows) {
    return '\ufeff' + rows.map(function (row) {
      return row.map(function (v) {
        v = String(v === null || v === undefined ? '' : v);
        if (/^[=+\-@\t\r]/.test(v)) v = "'" + v;
        return '"' + v.replace(/"/g, '""') + '"';
      }).join(',');
    }).join('\r\n');
  }

  /* Ordinary links: nothing is sent to a picture search until one is clicked. */
  function photoSearch(url) {
    if (!safeHref(url)) return null;
    var u = encodeURIComponent(url);
    return el('div', { class: 'photo-search no-print' }, ['Find this photo: '].concat([
      ['Google', 'https://lens.google.com/uploadbyurl?url=' + u],
      ['Yandex', 'https://yandex.com/images/search?rpt=imageview&url=' + u],
      ['TinEye', 'https://tineye.com/search?url=' + u]
    ].map(function (s) { return el('a', { href: s[1], target: '_blank', rel: 'noopener noreferrer', text: s[0] }); })));
  }

  var BUCKETS = [
    ['fits', 'Fits what you know'],
    ['could', 'Same name — could be them'],
    ['linked', 'Connected to each other'],
    ['alone', 'Uses this username, nothing connects it'],
    ['other', 'Looks like somebody else'],
    ['bare', 'Name taken, nothing public']
  ];

  /* ---------------------------------------------------------------- search */
  function initSearch() {
    var form = $('#search-form');
    if (!form) return;
    var source = null, ticker = null, t0 = 0, searched = '';
    var pivots = new Pivots();
    var tiles = {}, counts = {};
    var total = 0, answered = 0;
    var profiles = {}, sorted = null, similar = null, podcasts = null, published = null;

    form.addEventListener('submit', function (e) { e.preventDefault(); start(); });
    if ($('#u').value.trim()) start();

    function tile(site, name, container) {
      var t = el('article', { class: 'tile waiting', 'data-site': site }, [
        el('div', { class: 'site', text: name }),
        el('div', { class: 'state' })
      ]);
      container.appendChild(t);
      tiles[site] = t;
      return t;
    }

    function reset(u) {
      $('#run').hidden = false;
      searched = u;
      pivots.reset();
      $('#hero-name').textContent = '@' + u;
      ['#big', '#more', '#same-grid'].forEach(function (s) { $(s).textContent = ''; });
      ['#p-summary', '#p-buckets', '#s-tiles', '#s-others', '#s-tried', '#t-rows', '#w-record', '#w-tiles', '#w-with'].forEach(function (s) { $(s).textContent = ''; });
      ['#people', '#similar', '#timeline', '#pods', '#o-names', '#s-maybe', '#s-names', '#works', '#w-people'].forEach(function (s) { $(s).hidden = true; });
      $('#live').hidden = false;
      profiles = {}; sorted = null; similar = null; podcasts = null; published = null;
      ['#more-wrap', '#same', '#tz'].forEach(function (s) { $(s).hidden = true; });
      ['unclear', 'not_found', 'cant_exist', 'skipped'].forEach(function (k) {
        var d = $('#d-' + k);
        $('.n', d).textContent = '0';
        var body = $('.body', d);
        var list = $('ul', body);
        (list || body).textContent = '';
      });
      tiles = {}; counts = {}; total = 0; answered = 0;
      $('#m-phase').textContent = 'Asking…';
      meter();
    }

    function meter() {
      $('#m-answered').textContent = answered;
      $('#m-total').textContent = total;
      $('#m-found').textContent = counts.found || 0;
      $('#m-unclear').textContent = counts.unclear || 0;
      $('#meter-fill').style.width = total ? (100 * answered / total) + '%' : '0';
    }

    function drawer(r) {
      var d = $('#d-' + r.status);
      if (!d) return;
      var n = $('.n', d);
      n.textContent = String(Number(n.textContent) + 1);
      var body = $('.body', d);
      var list = $('ul', body);
      if (list) {
        list.appendChild(el('li', {}, [el('span', { class: 'k', text: r.name }), el('span', { class: 'v', text: r.reason })]));
      } else {
        body.appendChild(el('a', { href: safeHref(r.url), target: '_blank', rel: 'noopener', title: r.reason, text: r.name }));
      }
    }

    function onResult(r) {
      answered += 1;
      counts[r.status] = (counts[r.status] || 0) + 1;
      meter();
      if (r.status !== 'found') drawer(r);
      var t = tiles[r.site];
      if (!t) {
        if (r.status !== 'found') return;
        $('#more-wrap').hidden = false;
        t = tile(r.site, r.name, $('#more'));
      }
      t.className = 'tile ' + r.status + (r.confidence ? ' ' + r.confidence : '') + ' just';
      $('.state', t).textContent = STATE_WORDS[r.status] || r.status;
      if (r.ms !== null && r.ms !== undefined && r.status !== 'skipped') {
        t.appendChild(el('span', { class: 'ms', text: (r.ms / 1000).toFixed(1) + 's' }));
      }
      if (r.status === 'found') {
        var state = $('.state', t);
        state.textContent = 'Found ';
        state.appendChild(el('span', { class: 'badge ' + r.confidence, text: r.confidence }));
        t.appendChild(el('a', { href: safeHref(r.url), target: '_blank', rel: 'noopener', text: r.url.replace(/^https?:\/\/(www\.)?/, '') }));
        // Plain words on the tile; the exact evidence is one hover away.
        t.appendChild(el('div', { class: 'why', title: r.reason, text: PLAIN[r.confidence] || r.reason }));
        t.appendChild(el('div', { class: 'who' }));
      } else if (r.status === 'unclear') {
        t.appendChild(el('div', { class: 'why', text: r.reason }));
      } else {
        t.title = r.reason;
      }
    }

    function onDetails(p) {
      profiles[p.key] = p;
      var t = tiles[p.site];
      var who = t && $('.who', t);
      if (who) drawWho(who, p);
    }

    /* The site said yes, but the page it points to isn't a profile. */
    function onDoubt(d) {
      var t = tiles[d.site];
      if (t) t.remove();
      counts.found -= 1;
      counts.unclear = (counts.unclear || 0) + 1;
      meter();
      drawer({ status: 'unclear', name: d.name, reason: d.reason });
    }

    function card(a) {
      var own = a.username.toLowerCase() === searched.toLowerCase() && tiles[a.site];
      if (own) $('.site', own).textContent = a.name;
      var t = own || el('article', { class: 'tile found' }, [
        el('div', { class: 'site', text: a.name + ' @' + a.username }),
        el('a', { href: safeHref(a.url), target: '_blank', rel: 'noopener', text: a.url.replace(/^https?:\/\/(www\.)?/, '') }),
        el('div', { class: 'who' })
      ]);
      t.classList.remove('just');
      var p = profiles[a.key];
      if (!own && p) drawWho($('.who', t), p);
      if (a.bucket !== 'bare' && a.bucket !== 'alone') {
        a.why.forEach(function (w) { t.appendChild(el('div', { class: 'why because', text: w })); });
      }
      if (p) { var s = photoSearch(p.avatar_url); if (s) t.appendChild(s); }
      return t;
    }

    function onPeople(d) {
      sorted = d;
      var c = d.counts, n = d.accounts.length;
      if (!n) return;
      var best = (c.fits || 0) + (c.linked || 0) + (c.could || 0);
      $('#people').hidden = false;
      $('#live').hidden = true;
      $('#p-title').textContent = c.fits ? count(c.fits, 'account') + (c.fits === 1 ? ' fits' : ' fit') + ' what you know'
        : c.linked ? count(c.linked, 'account') + ' connect to each other'
        : c.could ? count(c.could, 'account') + ' could be them'
        : 'Nothing connects these accounts';
      $('#p-sub').textContent = count(n, 'account') + ' found. A username is often used by many people'
        + (best < n ? ', so the rest may well be strangers.' : '.')
        + (d.clued ? '' : ' Add something you know about them above to narrow it down.');
      d.summary.forEach(function (s) {
        $('#p-summary').appendChild(el('li', {}, [el('span', { class: 'k', text: s.text }), el('span', { class: 'v', text: 'from ' + s.source })]));
      });
      BUCKETS.forEach(function (b) {
        var rows = d.accounts.filter(function (a) { return a.bucket === b[0]; });
        if (!rows.length) return;
        var grid;
        if (b[0] === 'bare') {
          grid = el('div', { class: 'chips' }, rows.map(function (a) {
            return el('a', { href: safeHref(a.url), target: '_blank', rel: 'noopener', title: a.why.join(' '), text: a.name });
          }));
        } else {
          grid = el('div', { class: 'tiles' }, rows.map(card));
        }
        var good = b[0] === 'fits' || b[0] === 'could' || b[0] === 'linked';
        $('#p-buckets').appendChild(good
          ? el('div', { class: 'bucket' }, [el('h2', { text: b[1] + ' · ' + rows.length }), grid])
          : el('details', { class: 'drawer bucket', open: b[0] === 'alone' && !best ? '' : null }, [
            el('summary', {}, [b[1] + ' ', el('span', { class: 'n', text: String(rows.length) })]),
            el('div', { class: 'body' }, [grid])]));
      });
      if (d.timeline.length) {
        $('#timeline').hidden = false;
        d.timeline.forEach(function (e) {
          $('#t-rows').appendChild(el('li', {}, [el('span', { class: 'k', text: e.at }), el('span', { class: 'v', text: e.what })]));
        });
      }
    }

    function onSimilar(s) {
      similar = s;
      var inUse = s.tried.filter(function (t) { return t.kind === 'known'; }).length;
      $('#s-status').textContent = !s.tried.length ? (s.note || 'There were no other names to try.')
        : 'Tried ' + count(s.tried.length, 'name') + ' on the big platforms'
          + (inUse ? ', ' + inUse + ' of them from accounts and pages that look like theirs, or from you' : '') + '. '
          + count(s.found, 'account') + ' exist' + (s.found === 1 ? 's' : '') + '; '
          + (s.accounts.length ? s.accounts.length + ' tied to this person:' : 'none could be tied to this person.');
      function put(box, rows, good) {
        rows.forEach(function (a) {
          box.appendChild(el('article', { class: 'tile' + (good ? ' found' : '') }, [
            el('div', { class: 'site', text: a.name + ' @' + a.username }),
            a.score >= 30 ? el('div', { class: 'state', text: (a.score >= 60 ? 'Very likely' : 'Possibly') + ' the same · ' + a.score }) : null,
            el('a', { href: safeHref(a.url), target: '_blank', rel: 'noopener', text: a.url.replace(/^https?:\/\/(www\.)?/, '') }),
            el('div', { class: 'why', text: 'Tried because: ' + a.from }),
            a.compared ? el('div', { class: 'why', text: 'Compared with ' + a.compared }) : null
          ].concat(a.why.map(function (w) { return el('div', { class: 'why because', text: w }); }))));
        });
      }
      put($('#s-tiles'), s.accounts, true);
      put($('#s-others'), s.maybe, false);
      $('#s-maybe').hidden = !s.maybe.length;
      $('#s-maybe .n').textContent = String(s.maybe.length);
      $('#s-names').hidden = !s.tried.length;
      $('#s-names .n').textContent = String(s.tried.length);
      s.tried.forEach(function (t) {
        $('#s-tried').appendChild(el('li', {}, [
          el('span', { class: 'k', text: '@' + t.name }),
          el('span', { class: 'v', text: t.why + ' · ' + (t.found ? count(t.found, 'account') + (t.found === 1 ? ' exists' : ' exist') : (t.kind === 'known' ? 'no more accounts found' : 'no accounts found'))
            + (t.tied ? ', ' + t.tied + ' tied to them' : '')
            + (t.unsure ? ' · no clear answer from ' + count(t.unsure, 'site') : '') })]));
      });
    }

    function onPodcasts(d) {
      podcasts = d;
      var near = d.shows.filter(function (s) { return s.role !== 'name'; });
      var others = d.shows.filter(function (s) { return s.role === 'name'; });
      $('#o-status').textContent = d.error ? d.error
        : 'Asked Apple Podcasts for ' + d.tried.map(function (t) { return '\u201c' + t + '\u201d'; }).join(', ') + ' and read '
          + count(d.looked_at, 'show') + '. ' + (near.length ? '' : 'None could be tied to this person.');
      function put(box, shows) {
        shows.forEach(function (s) {
          box.appendChild(el('article', { class: 'tile' + (s.role === 'name' ? '' : ' found') }, [
            el('div', { class: 'site', text: s.title }),
            el('div', { class: 'state', text: s.label + (s.latest ? ' \u00b7 newest episode ' + s.latest : '') }),
            el('a', { href: safeHref(s.url), target: '_blank', rel: 'noopener', text: 'Open in Apple Podcasts' })
          ].concat(s.why.map(function (w) { return el('div', { class: 'why because', text: w }); }),
            s.found_in.map(function (e) {
              var title = (e.at ? e.at + ' \u00b7 ' : '') + e.title;
              return safeHref(e.url) ? el('a', { class: 'why', href: safeHref(e.url), target: '_blank', rel: 'noopener', text: title })
                : el('div', { class: 'why', text: title });
            }))));
        });
      }
      put($('#o-tiles'), near);
      put($('#o-others'), others);
      $('#o-names').hidden = !others.length;
      $('#o-names .n').textContent = String(others.length);
    }

    function years(j) {
      return j.start || j.end ? (j.start || '?') + '\u2013' + (j.end || 'now') : '';
    }

    function onPublished(d) {
      published = d;
      $('#w-status').textContent = (d.asked.length ? 'Asked ' + d.asked.join(', ') + '. ' : '')
        + (d.work.length || d.record || !d.asked.length ? '' : 'Nothing there could be tied to this person. ')
        + d.notes.map(function (n) { return n + '.'; }).join(' ');
      var r = d.record;
      if (r) {
        var line = function (k, j) {
          return el('li', {}, [el('span', { class: 'k', text: k }),
            el('span', { class: 'v', text: [j.what, j.where, years(j)].filter(Boolean).join(' \u00b7 ') })]);
        };
        $('#w-record').appendChild(el('p', {}, [el('a', { href: safeHref(r.url), target: '_blank', rel: 'noopener',
          text: 'ORCID research record' + (r.name ? ': ' + r.name : '') })]));
        r.why.forEach(function (w) { $('#w-record').appendChild(el('p', { class: 'sub', text: w })); });
        $('#w-record').appendChild(el('ul', { class: 'reasons' }, r.jobs.map(line.bind(null, 'Work'))
          .concat(r.studies.map(line.bind(null, 'Studied')))));
        if (r.papers_total) {
          $('#w-record').appendChild(el('details', { class: 'drawer' }, [
            el('summary', {}, ['Papers and other works ', el('span', { class: 'n', text: String(r.papers_total) })]),
            el('div', { class: 'body' }, [el('ul', { class: 'reasons' }, r.papers.map(function (p) {
              return el('li', {}, [el('span', { class: 'k', text: p.year || '\u2014' }),
                p.url ? el('a', { class: 'v', href: safeHref(p.url), target: '_blank', rel: 'noopener', text: p.title })
                  : el('span', { class: 'v', text: p.title })]);
            })), r.papers_total > r.papers.length ? el('p', { class: 'sub', text: 'The newest ' + r.papers.length + ' are listed.' }) : null])]));
        }
      }
      d.work.forEach(function (w) {
        $('#w-tiles').appendChild(el('article', { class: 'tile found' }, [
          el('div', { class: 'site', text: w.title }),
          el('div', { class: 'state', text: w.label + (w.at ? ' \u00b7 updated ' + w.at : '') }),
          el('a', { href: safeHref(w.url), target: '_blank', rel: 'noopener', text: 'Open on ' + w.registry }),
          w.about ? el('div', { class: 'why', text: w.about }) : null
        ].concat(w.why.map(function (y) { return el('div', { class: 'why because', text: y }); }))));
      });
      d.people.forEach(function (p) {
        $('#w-with').appendChild(el('li', {}, [el('span', { class: 'k', text: p.name }),
          el('span', { class: 'v' }, [(p.sure ? '' : 'Probably ') + count(p.count, p.what.replace(/s$/, '')) + ' together, from ' + p.where + ': ']
            .concat(p.shared.map(function (s, i) {
              return el('span', {}, [i ? '; ' : '', el('a', { href: safeHref(s.url), target: '_blank', rel: 'noopener', text: s.title })]);
            })))]));
      });
      $('#w-people').hidden = !d.people.length;
      $('#w-people .n').textContent = String(d.people.length);
    }

    function filename(ext) {
      return 'footprint-' + searched.replace(/[^\w.-]+/g, '_') + '-' + new Date().toISOString().slice(0, 10) + '.' + ext;
    }
    $('#x-csv').addEventListener('click', function () {
      if (!sorted) return;
      var words = {};
      BUCKETS.forEach(function (b) { words[b[0]] = b[1]; });
      var rows = [['Group', 'Site', 'Username', 'Address', 'Display name', 'Bio', 'Location', 'Joined', 'Last post', 'Links', 'Why']];
      sorted.accounts.forEach(function (a) {
        var p = profiles[a.key] || {};
        rows.push([words[a.bucket], a.name, a.username, a.url, p.display_name, p.bio, p.location,
          (p.created_at || '').slice(0, 10), (p.last_active || '').slice(0, 10), (p.links || []).join(' '), a.why.join('; ')]);
      });
      ((similar || {}).accounts || []).forEach(function (a) {
        rows.push(['Other username', a.name, a.username, a.url, a.display_name, '', '', '', '', '', a.why.join('; ')]);
      });
      ((similar || {}).maybe || []).forEach(function (a) {
        rows.push(['Other username, less to go on', a.name, a.username, a.url, a.display_name, '', '', '', '', '', a.why.join('; ')]);
      });
      ((podcasts || {}).shows || []).forEach(function (s) {
        rows.push(['Podcast: ' + s.label, 'Apple Podcasts', '', s.url, s.title, '', '', '', s.latest || '', s.feed,
          s.why.concat(s.found_in.map(function (e) { return (e.at ? e.at + ' ' : '') + e.title; })).join('; ')]);
      });
      if (published) {
        var r = published.record;
        if (r) {
          rows.push(['Research record', 'ORCID', r.number, r.url, r.name, '', '', '', '', '', r.why.join('; ')]);
          r.jobs.concat(r.studies).forEach(function (j) {
            rows.push(['Research record: ' + (r.jobs.indexOf(j) < 0 ? 'studied' : 'work'), 'ORCID', '', r.url,
              [j.what, j.where, years(j)].filter(Boolean).join(', '), '', '', '', '', '', '']);
          });
          r.papers.forEach(function (p) { rows.push(['Paper', 'ORCID', '', p.url, p.title, '', '', '', p.year, '', '']); });
        }
        published.work.forEach(function (w) {
          rows.push(['Published: ' + w.label, w.registry, '', w.url, w.title, w.about, '', '', w.at || '', '', w.why.join('; ')]);
        });
        published.people.forEach(function (p) {
          rows.push([p.sure ? 'Publishes with them' : 'Probably publishes with them', p.where, '', p.shared[0].url, p.name, '', '', '', '', '',
            p.count + ' ' + p.what + ' together: ' + p.shared.map(function (s) { return s.title + ' ' + s.url; }).join('; ')]);
        });
      }
      save(filename('csv'), 'text/csv', csv(rows));
    });
    $('#x-json').addEventListener('click', function () {
      if (!sorted) return;
      save(filename('json'), 'application/json', JSON.stringify({ username: searched, made: new Date().toISOString(),
        accounts: sorted.accounts.map(function (a) { return Object.assign({}, a, { profile: profiles[a.key] || null }); }),
        summary: sorted.summary, timeline: sorted.timeline, similar: similar, podcasts: podcasts, published: published }, null, 2));
    });
    $('#x-pdf').addEventListener('click', function () { window.print(); });

    function onMatch(a) {
      if (drawMatch(a, searched, $('#same-main'), $('#same-grid'), true)) $('#same').hidden = false;
    }

    function onTimezone(h) {
      if (!h.posts) return;
      $('#tz').hidden = false;
      $('#tz-summary').textContent = h.summary;
      $('#tz-note').textContent = h.automation === 'organic' ? '' : h.automation_note;
      $('#tz-n').textContent = 'From public posts on ' + h.platforms.join(', ') + '.';
    }

    function stop(phase) {
      if (source) source.close();
      source = null;
      clearInterval(ticker);
      $('#go').disabled = false;
      if (phase) $('#m-phase').textContent = phase;
    }

    function start() {
      if (lookupKind($('#u').value)) {
        location.href = '/lookup?q=' + encodeURIComponent($('#u').value.trim());
        return;
      }
      var u = $('#u').value.trim().replace(/^@/, '');
      if (!u) return;
      var scope = form.querySelector('input[name=scope]:checked').value;
      var nsfw = form.querySelector('input[name=nsfw]').checked ? 1 : 0;
      try { history.replaceState(null, '', '/?u=' + encodeURIComponent(u)); } catch (e) {}
      stop();
      reset(u);
      $('#go').disabled = true;
      t0 = performance.now();
      ticker = setInterval(function () { $('#m-time').textContent = ((performance.now() - t0) / 1000).toFixed(1); }, 100);
      var ask = new URLSearchParams({ u: u, scope: scope, nsfw: nsfw,
        similar_names: form.querySelector('input[name=similar]').checked ? 1 : 0,
        podcast_search: form.querySelector('input[name=podcasts]').checked ? 1 : 0,
        published: form.querySelector('input[name=published]').checked ? 1 : 0,
        name: $('#c-name').value.trim(), place: $('#c-place').value.trim(), other: $('#c-other').value.trim() });
      source = new EventSource('/search/stream?' + ask);
      var on = function (name, fn) { source.addEventListener(name, function (e) { fn(JSON.parse(e.data)); }); };
      on('start', function (s) {
        total = s.total;
        s.big.forEach(function (b) { tile(b.site, b.name, $('#big')); });
        meter();
      });
      on('result', onResult);
      on('details', onDetails);
      on('searched', function (s) {
        clearInterval(ticker);
        $('#m-time').textContent = s.seconds.toFixed(1);
        $('#m-phase').textContent = (counts.found ? 'Reading the public profiles…' : 'Done.');
      });
      on('match', onMatch);
      on('timezone', onTimezone);
      on('pivot_start', function (s) { $('#m-phase').textContent = 'Following their links…'; pivots.start(s); });
      on('pivot_result', pivots.result);
      on('pivot_details', function (p) { profiles[p.key] = p; pivots.details(p); });
      on('graph', pivots.graph);
      on('doubt', onDoubt);
      on('people', onPeople);
      on('similar_progress', function (p) { $('#s-status').textContent = 'Trying other names… ' + p.done + ' of ' + p.of; });
      on('similar_start', function () {
        $('#similar').hidden = false;
        $('#people').hidden = false;
        $('#s-status').textContent = 'Trying other names…';
        $('#m-phase').textContent = 'Trying other names…';
      });
      on('similar', onSimilar);
      on('podcasts_start', function () {
        $('#pods').hidden = false;
        $('#people').hidden = false;
        $('#o-status').textContent = 'Looking for podcasts…';
        $('#m-phase').textContent = 'Looking for podcasts…';
      });
      on('podcasts', onPodcasts);
      on('published_start', function () {
        $('#works').hidden = false;
        $('#people').hidden = false;
        $('#w-status').textContent = 'Looking for published work\u2026';
        $('#m-phase').textContent = 'Looking for published work\u2026';
      });
      on('published', onPublished);
      on('done', function (d) { stop('Done — every site answered in ' + d.searched.toFixed(1) + ' s.'); });
      on('failed', function (f) { stop('Something went wrong: ' + f.message); });
      // The stream ends on its own after "done"; anything else is a dropped
      // connection. Don't let the browser silently start the search again.
      source.onerror = function () { if (source) stop('The connection dropped. Search again to retry.'); };
    }
  }

  /* ------------------------------------------------------------------ bulk */
  function initBulk() {
    var form = $('#bulk-form');
    if (!form) return;
    var source = null, rows = [], names = [];

    function status(text) { $('#k-status').textContent = text; }
    function finish(text) {
      if (source) source.close();
      source = null;
      $('#k-go').disabled = false;
      status(text);
    }

    form.addEventListener('submit', function (e) {
      e.preventDefault();
      names = $('#k-names').value.split(/[\s,;]+/).map(function (n) { return n.replace(/^@+/, ''); })
        .filter(function (n, i, all) { return n && all.indexOf(n) === i; });
      var limit = Number(form.dataset.limit);
      $('#k-out').hidden = false;
      if (!names.length || names.length > limit) { status('Give 1 to ' + limit + ' usernames. That was ' + names.length + '.'); return; }
      if (names.some(function (n) { return /[\/?#]/.test(n); })) { status("A username can't contain slashes, ? or #."); return; }
      if (source) source.close();
      rows = [];
      $('#k-rows').textContent = '';
      $('#k-csv').hidden = true;
      $('#k-go').disabled = true;
      status('Checking ' + count(names.length, 'username') + '…');
      source = new EventSource('/bulk/stream?u=' + encodeURIComponent(names.join(' ')));
      source.addEventListener('name', function (e) {
        var r = JSON.parse(e.data);
        rows.push(r);
        status(rows.length + ' of ' + names.length + ' checked…');
        $('#k-rows').appendChild(el('tr', {}, [
          el('td', {}, [el('a', { href: '/?u=' + encodeURIComponent(r.username), text: '@' + r.username })]),
          el('td', { text: String(r.found.length) }),
          el('td', {}, [el('div', { class: 'chips' }, r.found.map(function (f) {
            return el('a', { href: safeHref(f.url), target: '_blank', rel: 'noopener', text: f.name });
          }))]),
          el('td', { text: String(r.free) }),
          el('td', { text: String(r.unclear) })
        ]));
      });
      source.addEventListener('done', function () { $('#k-csv').hidden = false; finish('Done. Click a name for the full search.'); });
      source.addEventListener('failed', function (e) { finish('Something went wrong: ' + JSON.parse(e.data).message); });
      source.onerror = function () { if (source) finish('The connection dropped. Try again.'); };
    });

    $('#k-csv').addEventListener('click', function () {
      var out = [['Username', 'Site', 'Address', 'Certainty']];
      rows.forEach(function (r) {
        if (!r.found.length) out.push([r.username, 'none found', '', '']);
        r.found.forEach(function (f) { out.push([r.username, f.name, f.url, f.confidence]); });
      });
      save('footprint-bulk-' + new Date().toISOString().slice(0, 10) + '.csv', 'text/csv', csv(out));
    });
  }

  /* ----------------------------------------------------------------- brand */
  function initBrand() {
    var form = $('#brand-form');
    if (!form) return;
    var source = null, report = null, answered = 0, found = 0;
    var domain = new Domain();

    form.addEventListener('submit', function (e) { e.preventDefault(); start(); });

    function stop(phase) {
      if (source) source.close();
      source = null;
      $('#b-go').disabled = false;
      if (phase) $('#b-phase').textContent = phase;
    }

    function start() {
      var params = new URLSearchParams({
        name: $('#b-name').value.trim(), site: $('#b-site').value.trim(),
        handles: $('#b-handles').value.trim(),
        scope: form.querySelector('input[name=scope]:checked').value
      });
      stop();
      answered = 0; found = 0; report = null;
      $('#b-run').hidden = false;
      $('#b-report').hidden = true;
      $('#b-website').hidden = true;
      $('#b-changes').hidden = true;
      $('#b-answered').textContent = '0';
      $('#b-found').textContent = '0';
      $('#b-fill').style.width = '5%';
      $('#b-phase').textContent = 'Reading the website…';
      $('#b-go').disabled = true;
      source = new EventSource('/brand/stream?' + params.toString());
      var on = function (name, fn) { source.addEventListener(name, function (e) { fn(JSON.parse(e.data)); }); };
      on('website', onWebsite);
      on('domain', domain.show);
      on('result', function (r) {
        answered += 1;
        if (r.status === 'found') found += 1;
        $('#b-answered').textContent = answered;
        $('#b-found').textContent = found;
        $('#b-phase').textContent = 'Checking the handles…';
        $('#b-fill').style.width = Math.min(90, 10 + answered / 2) + '%';
      });
      on('mail', function () { $('#b-phase').textContent = 'Checking the handles…'; });
      on('details', function () { $('#b-phase').textContent = 'Reading the public profiles…'; });
      on('report', function (r) {
        $('#b-fill').style.width = '100%';
        $('#b-phase').textContent = 'Done.';
        $('#b-go').disabled = false;
        render(r);
        if (r.domain.dns && !r.domain.subdomains) domain.wait();
      });
      on('changes', changes);
      on('done', function () { stop(); });
      on('failed', function (f) { stop('Something went wrong: ' + f.message); });
      source.onerror = function () { if (source) stop(report ? 'Done.' : 'The connection dropped. Build the report again to retry.'); };
    }

    function finding(f) {
      return el('li', { class: f.level }, [el('div', { class: 't', text: f.title }), f.detail ? el('div', { class: 'd', text: f.detail }) : null]);
    }

    /* A brand on the Watchlist: what is different from last time. */
    function changes(c) {
      var list = $('#b-changes-list');
      $('#b-changes-title').textContent = c.since ? 'Changes since ' + c.since.slice(0, 10) : 'Changes';
      list.textContent = '';
      (c.changes.length ? c.changes : [c.error ? { level: 'warn', title: c.error } : { level: 'good', title: 'Nothing has changed.' }])
        .forEach(function (f) { list.appendChild(finding(f)); });
      $('#b-changes').hidden = false;
    }

    function tracked(yes) {
      var button = $('#b-track');
      button.disabled = yes;
      button.textContent = yes ? 'Tracking' : 'Track changes';
      if (yes) {
        var note = $('#b-track-note');
        note.textContent = 'Tracked on this computer. Check again, or stop, on your ';
        note.appendChild(el('a', { href: '/watchlist', text: 'Watchlist' }));
        note.appendChild(document.createTextNode('.'));
      }
    }

    $('#b-track').addEventListener('click', function () {
      var button = this;
      button.disabled = true;
      fetch('/watchlist/track/' + encodeURIComponent(report.id), { method: 'POST' }).then(function (r) {
        if (r.ok) { tracked(true); return null; }
        return r.json().then(function (e) { throw new Error(e.detail); });
      }).catch(function (e) {
        button.disabled = false;
        $('#b-track-note').textContent = "Couldn't start tracking: " + e.message;
      });
    });

    function onWebsite(w) {
      $('#b-website').hidden = false;
      domain.reset(w.domain);
      $('#b-site-title').textContent = 'Your website: ' + w.domain;
      var chips = $('#b-site-links');
      chips.textContent = '';
      if (w.error) {
        $('#b-site-sub').textContent = w.error;
        return;
      }
      $('#b-site-sub').textContent = w.profiles.length
        ? 'It links to ' + w.profiles.length + (w.profiles.length === 1 ? ' profile' : ' profiles') + ' — these count as confirmed yours.'
        : "It doesn't link to any profiles Footprint knows. Every account will be judged on its own evidence.";
      w.profiles.forEach(function (p) {
        chips.appendChild(el('a', { href: safeHref(p.url), target: '_blank', rel: 'noopener', text: p.site + ' @' + p.username + ' · ' + p.how }));
      });
    }

    var COUNT_WORDS = [['confirmed', 'Confirmed ours'], ['probably', 'Probably ours'], ['possibly', 'Possibly ours'],
      ['taken', 'Taken by others'], ['free', 'Free to claim'], ['dead_link', 'Dead links'], ['unknown', "Couldn't check"]];

    function render(r) {
      report = r;
      $('#b-report').hidden = false;
      var counts = $('#b-counts');
      counts.textContent = '';
      COUNT_WORDS.forEach(function (c) {
        if (!r.counts[c[0]]) return;
        counts.appendChild(el('div', { class: 'count ' + c[0] }, [el('b', { text: String(r.counts[c[0]]) }), el('span', { text: c[1] })]));
      });
      var findings = $('#b-findings');
      findings.textContent = '';
      (r.findings.length ? r.findings : [{ level: 'good', title: 'Nothing to fix that this report can see.' }]).forEach(function (f) {
        findings.appendChild(finding(f));
      });
      contact(r);
      var rows = $('#b-rows');
      rows.textContent = '';
      r.rows.forEach(function (row) {
        var p = row.profile || {};
        var pic = p.photo_thumb || safeHref(p.avatar_url);
        var why = row.evidence.length ? el('ul', { class: 'evidence' })
          : el('span', { class: 'why', text: row.reason, title: row.detail && row.detail !== row.reason ? row.detail : null });
        row.evidence.forEach(function (e) { why.appendChild(el('li', { text: e })); });
        var kept = row.archive && row.archive.archive_url ? el('a', { class: 'why', href: safeHref(row.archive.archive_url),
          target: '_blank', rel: 'noopener', text: 'Last saved copy, ' + row.archive.last_seen }) : null;
        rows.appendChild(el('tr', {}, [
          el('td', { text: row.name }),
          el('td', {}, [el('div', { class: 'who' }, [
            pic ? el('img', { src: pic, alt: '', referrerpolicy: 'no-referrer' }) : null,
            el('div', {}, [
              el('a', { href: safeHref(row.url), target: '_blank', rel: 'noopener', text: '@' + row.username }),
              p.display_name ? el('div', { class: 'bio', text: p.display_name }) : null,
              p.location ? el('div', { class: 'bio', text: '📍 ' + p.location }) : null,
              moreAbout(p)
            ])
          ])]),
          el('td', {}, [el('span', { class: 'pill ' + row.status, text: row.label }),
            row.impersonator_risk ? el('span', { class: 'badge risk', text: 'may be a fake' }) : null]),
          el('td', {}, [why, kept])
        ]));
      });
      shows(r);
      tracked(r.tracked);
      $('#b-tz-summary').textContent = r.posting.summary;
      var notes = $('#b-tz-notes');
      notes.textContent = '';
      [r.posting.rhythm_note, r.posting.automation_note].forEach(function (t) { if (t) notes.appendChild(el('li', { text: t })); });
      if (r.posting.posts >= 30) {
        $('#b-tz-chart').hidden = false;
        drawClock($('#b-tz-bars'), $('#b-tz-labels'), r.posting);
      } else {
        $('#b-tz-chart').hidden = true;
      }
      picks(r);
      $('#b-json').href = '/brand/report/' + encodeURIComponent(r.id) + '.json';
      $('#b-case').href = '/brand/report/' + encodeURIComponent(r.id) + '.md';
      $('#b-answer-out').hidden = true;
    }

    function shows(r) {
      var d = r.podcasts, rows = $('#b-pods-rows');
      $('#b-pods').hidden = !d;
      if (!d) return;
      rows.textContent = '';
      $('#b-pods-wrap').hidden = !d.shows.length;
      d.shows.forEach(function (s) {
        var why = el('ul', { class: 'evidence' });
        s.why.forEach(function (w) { why.appendChild(el('li', { text: w })); });
        rows.appendChild(el('tr', {}, [
          el('td', {}, [el('a', { href: safeHref(s.url), target: '_blank', rel: 'noopener', text: s.title }),
            el('div', { class: 'bio', text: s.author })]),
          el('td', { class: 'day', text: s.latest || 'Not given' }),
          el('td', {}, [el('span', { class: 'pill ' + ({ ours: 'confirmed', likely: 'probably', name: 'possibly' }[s.role] || 'unknown'), text: s.label })]),
          el('td', {}, [why])
        ]));
      });
      $('#b-pods-note').textContent = d.error || ((d.shows.length ? '' : 'No podcast with this name, or linking to '
        + r.brand.domain + ', on Apple Podcasts. ') + "From Apple Podcasts (United States) and each show's public feed."
        + (d.more ? ' There may be more: Apple returns 50 at most.' : ''));
    }

    function contact(r) {
      var m = r.mail, phones = r.phones || [], br = r.breaches;
      var showMail = m && ['protected', 'partly', 'watching', 'open', 'no_domain'].indexOf(m.verdict) >= 0;
      $('#b-contact').hidden = !showMail && !phones.length && !br;
      var bbox = $('#b-breaches');
      bbox.textContent = '';
      bbox.hidden = !br;
      if (br) {
        bbox.appendChild(el('p', { class: 'title', text: 'Has ' + br.domain + ' had a data breach?' }));
        if (!br.checked) {
          bbox.appendChild(el('p', { class: 'sub', text: br.error || "Couldn't check." }));
        } else if (!br.breaches.length) {
          bbox.appendChild(el('p', {}, [el('span', { class: 'verdict protected', text: 'None known' })]));
          bbox.appendChild(el('p', { class: 'sub', text: 'No breach of this website is in the public catalogue.' }));
        } else {
          bbox.appendChild(el('p', {}, [el('span', { class: 'verdict open',
            text: br.breaches.length + ' known breach' + (br.breaches.length === 1 ? '' : 'es') })]));
          var bl = el('ul', { class: 'evidence' });
          br.breaches.forEach(function (b) { bl.appendChild(el('li', { text: b.summary })); });
          bbox.appendChild(bl);
          bbox.appendChild(el('p', { class: 'sub', text: "This is what people find when they search your brand's name with \u201cbreach\u201d. A short page on what happened and what changed helps." }));
        }
        bbox.appendChild(el('p', { class: 'why' }, [el('a', { href: br.credit_url, target: '_blank', rel: 'noopener', text: br.credit })]));
      }
      var mail = $('#b-mail');
      mail.textContent = '';
      mail.hidden = !showMail;
      if (showMail) {
        mail.appendChild(el('p', { class: 'title', text: 'Can email from @' + m.domain + ' be faked?' }));
        mail.appendChild(el('p', {}, [el('span', { class: 'verdict ' + m.verdict, text: VERDICT_WORDS[m.verdict] })]));
        mail.appendChild(el('p', { class: 'sub', text: m.summary }));
        if (m.advice) mail.appendChild(el('p', { class: 'advice', text: 'Fix: ' + m.advice }));
        if (m.provider) mail.appendChild(el('p', { class: 'why', text: 'Mail run by ' + m.provider }));
      }
      var box = $('#b-phones');
      box.textContent = '';
      box.hidden = !phones.length;
      if (phones.length) {
        box.appendChild(el('p', { class: 'title', text: 'Phone numbers on your website' }));
        var ul = el('ul', { class: 'evidence' });
        phones.forEach(function (f) {
          ul.appendChild(el('li', { text: (f.international || f.input) + ' — ' + f.summary }));
        });
        box.appendChild(ul);
      }
    }

    function picks(r) {
      var box = $('#b-picks');
      box.textContent = '';
      r.rows.forEach(function (row) {
        if (['confirmed', 'probably', 'possibly'].indexOf(row.status) < 0) return;
        var input = el('input', { type: 'checkbox', value: row.url });
        input.checked = row.status !== 'possibly' && !row.named_only;
        input.addEventListener('change', update);
        box.appendChild(el('label', {}, [input, row.name + ' — ' + row.url + ' (' + row.label.toLowerCase() + ')']));
      });
      update();
    }

    function update() {
      var chosen = Array.prototype.map.call(document.querySelectorAll('#b-picks input:checked'), function (i) { return i.value; });
      var block = { '@context': 'https://schema.org', '@type': 'Organization' };
      if (report.brand.name) block.name = report.brand.name;
      block.url = report.brand.website;
      block.sameAs = chosen;
      $('#b-jsonld').textContent = '<script type="application/ld+json">\n' + JSON.stringify(block, null, 2)
        .replace(/</g, '\\u003c').replace(/>/g, '\\u003e').replace(/&/g, '\\u0026') + '\n</' + 'script>';
      var q = new URLSearchParams({ download: '1' });
      chosen.forEach(function (u) { q.append('same_as', u); });
      if (!chosen.length) q.append('same_as', '');
      $('#b-download').href = '/brand/report/' + encodeURIComponent(report.id) + '?' + q.toString();
    }

    $('#b-copy').addEventListener('click', function () {
      var text = $('#b-jsonld').textContent;
      var btn = this;
      (navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject()).then(function () {
        btn.textContent = 'Copied';
        setTimeout(function () { btn.textContent = 'Copy'; }, 1500);
      }).catch(function () {
        var range = document.createRange();
        range.selectNodeContents($('#b-jsonld'));
        var sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      });
    });

    $('#b-case-copy').addEventListener('click', function () {
      var btn = this;
      function say(text) { btn.textContent = text; setTimeout(function () { btn.textContent = 'Copy it instead'; }, 2000); }
      fetch($('#b-case').href).then(function (res) {
        if (!res.ok) throw new Error();
        return res.text();
      }).then(function (text) { return navigator.clipboard.writeText(text); })
        .then(function () { say('Copied'); }, function () { say("Couldn't copy: download it"); });
    });

    $('#b-answer-form').addEventListener('submit', function (e) {
      e.preventDefault();
      var text = $('#b-answer').value.trim(), go = $('#b-answer-go'), list = $('#b-answer-list');
      if (!text || !report) return;
      go.disabled = true;
      fetch('/brand/report/' + encodeURIComponent(report.id) + '/check', { method: 'POST', body: text,
        headers: { 'Content-Type': 'text/plain' } }).then(function (res) {
        return res.json().then(function (d) { if (!res.ok) throw new Error(d.detail); return d; });
      }).then(function (d) {
        $('#b-answer-title').textContent = d.problems.length ? count(d.problems.length, 'thing') + ' to look at'
          : d.claims ? 'Every citation checks out' : 'No citations found';
        $('#b-answer-sub').textContent = count(d.claims, 'claim') + ' found, using ' + d.cited + ' of the ' + d.facts
          + ' numbered entries.' + (d.labelled ? '' : " The AI didn't label its claims as fact, inference or guess.");
        list.textContent = '';
        d.problems.forEach(function (p) { list.appendChild(finding({ level: 'warn', title: p.says, detail: p.text })); });
      }).catch(function (err) {
        $('#b-answer-title').textContent = "Couldn't check it";
        $('#b-answer-sub').textContent = err.message;
        list.textContent = '';
      }).then(function () { go.disabled = false; $('#b-answer-out').hidden = false; });
    });

    if (form.hasAttribute('data-start')) start();  // "Check now" on the Watchlist
  }

  /* What the public records say about a domain, a card per registry. */
  function Domain() {
    function card(part, title, kids) {
      var c = $('#dm-' + part);
      c.textContent = '';
      c.appendChild(el('p', { class: 'title', text: title }));
      kids.forEach(function (k) { if (k) c.appendChild(k); });
      c.hidden = false;
    }
    function facts(rows) {
      var dl = el('dl', { class: 'factlist' });
      rows.forEach(function (r) {
        if (!r[1]) return;
        dl.appendChild(el('dt', { text: r[0] }));
        dl.appendChild(el('dd', {}, [r[1]]));
      });
      return dl;
    }
    function items(list) {
      var ul = el('ul', { class: 'evidence' });
      list.forEach(function (t) { ul.appendChild(el('li', { text: t })); });
      return ul;
    }
    function sub(text) { return el('p', { class: 'sub', text: text }); }
    function out(url, text) { return el('a', { href: safeHref(url), target: '_blank', rel: 'noopener', text: text }); }
    function age(days) {
      if (days === null || days === undefined) return '';
      return days < 60 ? count(days, 'day') : days < 730 ? count(Math.floor(days / 30.44), 'month') : count(Math.floor(days / 365.25), 'year');
    }

    var TITLES = { registration: 'Registration', dns: 'What it vouches for', technology: 'Built with',
      archive: 'In the web archive', subdomains: 'Subdomains on public record' };
    var draw = {
      registration: function (f) {
        return [facts([['Registered', f.registered_at], ['Age', age(f.age_days)], ['With', f.registrar],
          ['Runs to', f.expires_at], ['Read for', f.domain === $('#dm-name').textContent ? '' : f.domain]])].concat((f.warnings || []).map(function (w) {
          return el('p', { class: 'advice', text: w.title + '. ' + w.detail });
        }));
      },
      dns: function (f) {
        var b = f.bluesky, kids = [];
        if (b && b.handle) {
          kids.push(el('p', {}, ['Bluesky: ', out(b.url, '@' + b.handle), ' ',
            b.proven ? el('span', { class: 'badge proof', title: b.source, text: 'proven link' }) : null]));
        }
        if (f.services.length) {
          kids.push(sub("Services its owner has proven the domain to. Some may be left over."));
          kids.push(items(f.services.map(function (s) { return s.name; })));
        } else if (!kids.length) { kids.push(sub('Its records name no services or accounts.')); }
        return kids;
      },
      technology: function (f) {
        return f.technologies.length ? [items(f.technologies.map(function (t) {
          return t.name + (t.version ? ' ' + t.version : '') + ' — ' + t.evidence;
        }))] : [sub('Nothing recognisable in the home page.')];
      },
      archive: function (f) {
        return f.archive_url ? [facts([['First saved', f.first_seen], ['Last saved', out(f.archive_url, f.last_seen)],
          ['Months saved', String(f.months)]])] : [sub('The home page has no saved copy.')];
      },
      subdomains: function (f) {
        if (!f.total) return [sub('None in the public certificate log.')];
        return [sub(count(f.total, 'subdomain') + (f.total > f.names.length ? ', the newest ' + f.names.length + ' shown' : '')
          + '. Anyone can read this list.' + (f.saved_at ? " From " + f.saved_at + ": the log didn't answer today." : '')),
          el('details', {}, [el('summary', { text: 'Show them' }), items(f.names.map(function (n) { return n.name; }))])];
      }
    };

    this.reset = function (name) {
      $('#dm').hidden = true;
      $('#dm-name').textContent = name || 'this domain';
      Object.keys(TITLES).forEach(function (p) { $('#dm-' + p).hidden = true; });
    };
    this.show = function (f) {
      if (!draw[f.part]) return;
      $('#dm').hidden = false;
      card(f.part, TITLES[f.part], (f.checked ? draw[f.part](f) : [sub(f.error || "It didn't answer just now.")])
        .concat(f.source && f.checked ? [el('p', { class: 'why', text: f.source })] : []));
    };
    this.wait = function () { this.show({ part: 'subdomains', error: 'Still waiting for the certificate log. It can take half a minute.' }); };
  }

  /* ---------------------------------------------------------------- lookup */
  var VERDICT_WORDS = {
    protected: 'Protected', partly: 'Partly protected', watching: 'Watching only',
    open: 'Open to fakes', webmail: 'Personal webmail', no_domain: 'No such domain', unknown: "Couldn't check"
  };

  function initLookup() {
    var form = $('#lookup-form');
    if (!form) return;
    var source = null, tiles = {}, linkedCount = 0;
    var pivots = new Pivots(), domain = new Domain();

    form.addEventListener('submit', function (e) { e.preventDefault(); start(); });
    if ($('#q').value.trim()) start();

    function card(id, title, kids) {
      var c = $(id);
      c.textContent = '';
      c.appendChild(el('p', { class: 'title', text: title }));
      kids.forEach(function (k) { if (k) c.appendChild(k); });
      c.hidden = false;
      return c;
    }

    function facts(rows) {
      var dl = el('dl', { class: 'factlist' });
      rows.forEach(function (r) {
        if (r[1] === null || r[1] === undefined || r[1] === '') return;
        dl.appendChild(el('dt', { text: r[0] }));
        dl.appendChild(el('dd', { text: String(r[1]) }));
      });
      return dl;
    }

    function link(url, text) {
      return el('a', { href: safeHref(url), target: '_blank', rel: 'noopener', text: text || url });
    }

    function onKind(k) {
      var title = $('#l-title');
      title.textContent = '';
      var hero = el('span', { class: 'accent', id: 'l-hero', text: k.query });
      if (k.kind === 'phone') { title.append('What does ', hero, ' say about itself?'); }
      else { title.append('What is ', hero, ' linked to?'); }
      $('#l-email').hidden = k.kind !== 'email';
      $('#l-phone-wrap').hidden = k.kind !== 'phone';
      $('#l-phase').textContent = k.kind === 'email' ? 'Asking Gravatar, GitHub and the domain…'
        : k.kind === 'phone' ? 'Reading the number…' : "That isn't an email address or a phone number.";
    }

    function onMail(m) {
      var verdict = el('span', { class: 'verdict ' + m.verdict, text: VERDICT_WORDS[m.verdict] || m.verdict });
      var rows = [['Domain', m.domain], ['Mail run by', m.provider]];
      if (m.receives_mail !== undefined && m.receives_mail !== null) rows.push(['Receives email', m.receives_mail ? 'Yes' : 'No']);
      if (m.verdict !== 'webmail' && m.verdict !== 'no_domain' && m.verdict !== 'unknown') {
        rows.push(['Allowed senders (SPF)', m.spf ? 'Listed' : 'Not listed']);
        rows.push(['Fake-mail policy (DMARC)', m.policy ? m.policy + (m.pct < 100 ? ' for ' + m.pct + '%' : '')
          + (m.dmarc_from && m.dmarc_from !== m.domain ? ' (set on ' + m.dmarc_from + ')' : '') : 'None']);
      }
      var notes = el('ul', { class: 'evidence' });
      (m.notes || []).forEach(function (n) { notes.appendChild(el('li', { text: n })); });
      card('#l-mail', 'Can email from this domain be faked?', [
        el('p', {}, [verdict]), el('p', { class: 'sub', text: m.summary }),
        m.advice ? el('p', { class: 'advice', text: 'Fix: ' + m.advice }) : null,
        facts(rows), (m.notes || []).length ? notes : null
      ]);
    }

    function onGravatar(g) {
      if (g.found) {
        var accts = el('ul', { class: 'evidence' });
        g.accounts.forEach(function (a) { accts.appendChild(el('li', {}, [a.label + ': ', link(a.url)])); });
        card('#l-gravatar', 'Gravatar', [
          el('p', { class: 'sub', text: 'A public profile the owner attached to this address.' }),
          facts([['Name', g.display_name], ['Work', [g.job_title, g.company].filter(Boolean).join(', ')],
                 ['Location', g.location], ['Pronouns', g.pronouns]]),
          g.description ? el('p', { class: 'bio-quote', text: g.description }) : null,
          g.accounts.length ? el('p', { class: 'why', text: 'Accounts they verified:' }) : null,
          g.accounts.length ? accts : null,
          el('p', {}, [link(g.profile_url, 'Open the profile')])
        ]);
      } else {
        card('#l-gravatar', 'Gravatar', [el('p', { class: 'sub', text: g.error || 'No public Gravatar profile for this address.' })]);
      }
    }

    function years(first, last) {
      if (!first) return '';
      var a = first.slice(0, 4), b = (last || first).slice(0, 4);
      return ', ' + (a === b ? 'in ' + a : a + '–' + b);
    }

    function onGithub(gh) {
      if (gh.error) { card('#l-github', 'GitHub', [el('p', { class: 'sub', text: gh.error })]); return; }
      if (!gh.total) { card('#l-github', 'GitHub', [el('p', { class: 'sub', text: 'No public commits made with this address.' })]); return; }
      var kids = [el('p', { class: 'sub', text: gh.total + ' public commit' + (gh.total === 1 ? '' : 's') + ' made with this address'
        + years(gh.first_seen, gh.last_seen) + '.' })];
      if (gh.accounts.length) {
        var ul = el('ul', { class: 'evidence' });
        gh.accounts.forEach(function (a) {
          ul.appendChild(el('li', {}, [link(a.url, '@' + a.login), ' — GitHub ties ' + a.commits + ' of them to this account']));
        });
        kids.push(ul);
      } else {
        kids.push(el('p', { class: 'why', text: "GitHub hasn't tied them to an account"
          + (gh.likely_owner ? ', but most are in @' + gh.likely_owner.login + "'s projects." : '.') }));
      }
      kids.push(facts([['Name on the commits', gh.names.join(', ')], ['Projects', gh.repos.slice(0, 5).join(', ')]]));
      card('#l-github', 'GitHub', kids);
    }

    function onFediverse(f) {
      if (!f.found) return;
      card('#l-fediverse', 'Fediverse', [
        el('p', { class: 'sub', text: "The address's own domain says this profile is theirs." }),
        el('p', {}, [link(f.profile_url)])
      ]);
    }

    function onLinked(l) {
      linkedCount = l.accounts.length;
      var grid = $('#l-linked');
      grid.textContent = '';
      $('#l-linked-wrap').hidden = false;
      $('#l-linked-empty').hidden = linkedCount > 0;
      l.accounts.forEach(function (a) {
        var why = el('ul', { class: 'evidence' });
        a.sources.forEach(function (s) { why.appendChild(el('li', { text: s })); });
        var badge = a.strength === 'verified' ? 'confirmed' : 'likely';
        var t = el('article', { class: 'tile found just ' + badge }, [
          el('div', { class: 'site', text: a.name }),
          el('div', { class: 'state' }, [el('span', { class: 'badge ' + badge, text: a.strength })]),
          link(a.url, a.url.replace(/^https?:\/\/(www\.)?/, '')),
          why, el('div', { class: 'who' })
        ]);
        grid.appendChild(t);
        tiles[a.url] = t;
      });
      $('#l-phase').textContent = linkedCount ? 'Reading the linked profiles…' : 'Done.';
    }

    function onDetails(p) {
      var t = tiles[p.url];
      var who = t && $('.who', t);
      if (who) drawWho(who, p);
    }

    function onHandles(h) {
      var box = $('#l-handles');
      box.textContent = '';
      h.handles.forEach(function (x) {
        box.appendChild(el('a', { class: 'handle', href: '/?u=' + encodeURIComponent(x.handle) }, [
          el('strong', { text: 'Search @' + x.handle + ' everywhere' }), el('span', { text: x.why })
        ]));
      });
      $('#l-handles-wrap').hidden = !h.handles.length;
    }

    function onPhone(f) {
      var rows = [['Written as', f.international], ['Line', f.type], ['Area', f.area], ['Country', f.country],
                  ['First issued by', f.carrier], ['Time zone', (f.time_zones || []).join(', ')]];
      card('#l-phone', f.valid ? 'What the number says about itself' : 'Not a valid number', [
        el('p', { class: 'sub', text: f.summary }),
        f.valid ? facts(rows) : null,
        f.valid && f.assumed_region ? el('p', { class: 'why', text: 'Read as a ' + f.assumed_region
          + ' number because it has no +country code.' }) : null,
        f.valid ? el('p', {}, [el('a', { href: f.tel, text: 'Call it' })]) : null
      ]);
    }

    function stop(phase) {
      if (source) source.close();
      source = null;
      $('#l-go').disabled = false;
      if (phase) $('#l-phase').textContent = phase;
    }

    function start() {
      var q = $('#q').value.trim();
      if (!q) return;
      if (!lookupKind(q)) {
        location.href = '/?u=' + encodeURIComponent(q.replace(/^@/, ''));
        return;
      }
      try { history.replaceState(null, '', '/lookup?q=' + encodeURIComponent(q)); } catch (e) {}
      stop();
      tiles = {}; linkedCount = 0;
      pivots.reset();
      domain.reset(q.split('@').pop());
      $('#l-run').hidden = false;
      ['#l-mail', '#l-gravatar', '#l-github', '#l-fediverse', '#l-phone', '#l-linked-wrap', '#l-same',
       '#l-handles-wrap', '#l-linked-empty'].forEach(function (s) { $(s).hidden = true; });
      $('#l-go').disabled = true;
      source = new EventSource('/lookup/stream?q=' + encodeURIComponent(q));
      var on = function (name, fn) { source.addEventListener(name, function (e) { fn(JSON.parse(e.data)); }); };
      on('kind', onKind);
      on('mail', onMail);
      on('domain', domain.show);
      on('gravatar', onGravatar);
      on('github', onGithub);
      on('fediverse', onFediverse);
      on('linked', onLinked);
      on('details', onDetails);
      on('match', function (a) { if (drawMatch(a, '', $('#l-same-main'), $('#l-same-grid'))) $('#l-same').hidden = false; });
      on('pivot_start', function (s) { $('#l-phase').textContent = 'Following their links…'; pivots.start(s); });
      on('pivot_result', pivots.result);
      on('pivot_details', pivots.details);
      on('graph', pivots.graph);
      on('handles', function (h) { onHandles(h); $('#l-phase').textContent = 'Waiting for the last public records…'; });
      on('phone', onPhone);
      on('done', function () { stop('Done.'); });
      on('failed', function (f) { stop('Something went wrong: ' + f.message); });
      source.onerror = function () { if (source) stop('The connection dropped. Look it up again to retry.'); };
    }
  }

  document.addEventListener('DOMContentLoaded', function () {
    initMode();
    initHealthChip();
    initSearch();
    initBulk();
    initBrand();
    initLookup();
  });
})();
