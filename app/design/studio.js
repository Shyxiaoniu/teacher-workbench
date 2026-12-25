/* 班级工作台 · H5 网页设计 · 学生设计器（studio.js）
   ------------------------------------------------------------
   一句话：左边写 HTML/CSS，右边实时预览，点一次「提交作品」=
   截图 + 存档 + 归档到「资料」+ 进教师端大屏。

   几个关键决定（改之前先读）：
   1. 预览用 iframe srcdoc + sandbox="allow-same-origin"（**不给 allow-scripts**）。
      学生的 <script> 不执行 —— 既能防住「一句 alert 把课堂卡住」，
      又让我们能读 contentDocument 做截图。本功能只教 HTML/CSS。
   2. 截图不走第三方库：把预览文档序列化成 SVG <foreignObject>，
      再画到 canvas 导出 PNG。样式全部内联在文档里（<style> 标签），
      所以不需要逐个元素算 computedStyle，渲染结果和预览一致。
   3. 外链图片会在导出前尝试内联成 dataURL；跨域失败就换成占位块。
      不这么做 canvas 会被污染，toDataURL 直接抛 SecurityError。
   4. 提交是一次请求带两个文件：PNG（大屏展示用）+ HTML（老师回看/二次改）。
   ------------------------------------------------------------ */
(function () {
  'use strict';

  var $ = function (s) { return document.querySelector(s); };
  var $$ = function (s) { return Array.prototype.slice.call(document.querySelectorAll(s)); };

  var MAX_H = 3600;          // 预览/截图最大高度（再长就不是网页作业了）
  var MAX_PNG = 8 * 1024 * 1024;

  var S = {
    me: null, role: null, cfg: { enabled: false, allow_add: true, allow_submit: true,
                                 course: '网页设计', window: '网页设计作品', intro: '',
                                 max_submit: 1 },
    draft: null, last: null,
    used: 0,        // 已交几版（2.0.53：老师可设每人最多交几次）
    tab: 'html', width: 900, height: 900, scale: 1, contentHeight: 900,
    split: 0.5,   /* 左右分栏比例（代码区占多少），可拖分隔条调整 */
    /* mode（2.0.40）：代码区显示方式，hl=关键词高亮 / plain=普通文本 */
    mode: 'plain', practice: false,
    dirty: false, saving: false, submitting: false, demo: false,
    lastSavedAt: 0,
    /* 图片素材（2.0.41）：老师从「资料」下发的图片，列表缓存 + 分类过滤 */
    assets: null, assetCat: 'all', assetQ: '', assetView: 'grid',
    autoTimer: null,
    /* 测验网页题（2026-12-18）：从测验「去网页完成」进来时带 pub/qid，
       配置 / 素材 / 提交次数 / 归档位置全部同步测验，提交走 quiz/web-submit。 */
    quiz: null, quizTask: null
  };

  var pv = $('#pv'), stage = $('#stage'), holder = $('#holder'), canvas = $('#canvas');
  var edHtml = $('#edHtml'), edCss = $('#edCss');

  /* 测验网页题专用外观（2026-12-18）：从测验进来只保留「做题」需要的功能。
     · 隐藏：模板下拉、知识库、设备切换（桌面/平板/手机）、保存草稿
     · 图片 → 素材；提交作品 → 完成题目
     学生写完点「完成题目」后再决定返回答卷还是继续编辑。 */
  function applyQuizUi() {
    [['#tplSel', 'select'], ['#btnKb', null], ['#devSeg', null], ['#btnSave', null]]
      .forEach(function (it) {
        var el = $(it[0]);
        if (el) el.style.display = 'none';
      });
    var img = $('#btnImg');
    if (img) {
      img.title = '本题上传的模板 / 素材（图片、音视频可插入代码，网页文件可超链接跳转）';
    }
    var bt = $('#btnSubmit');
    if (bt) {
      bt.textContent = (S.quiz && S.quiz.view) ? '只读查看' : '完成题目';
      bt.title = (S.quiz && S.quiz.view) ? '已提交的作品只能查看，不能修改'
        : '完成编辑后提交网页作品，再返回答卷页提交答卷';
    }
    var intro = $('#intro');
    if (intro) {
      /* 2026-12-21：题目内容卡片 = 标题栏（可点折叠）+ 文本区（可滚动、吸顶）。
         测验模式由 bootQuiz 填入题目全文；默认展开，折叠状态记到 localStorage。 */
      if (!$('#introText')) {
        intro.innerHTML = '<div class="ds-intro-bar" id="introBar">'
          + '<span class="ds-intro-label">题目内容</span>'
          + '<button type="button" class="ds-intro-fold" id="introFold">收起 ▴</button>'
          + '</div><div class="ds-intro-text" id="introText"></div>';
        var foldBtn = $('#introFold');
        if (foldBtn) foldBtn.onclick = function (e) {
          e.stopPropagation();
          var f = intro.classList.toggle('folded');
          foldBtn.textContent = f ? '展开 ▾' : '收起 ▴';
          try { localStorage.setItem('wb_intro_fold', f ? '1' : '0'); } catch (er) {}
        };
        var bar = $('#introBar');
        if (bar) bar.onclick = function () { if ($('#introFold')) $('#introFold').click(); };
        try {
          if (localStorage.getItem('wb_intro_fold') === '1') {
            intro.classList.add('folded');
            if (foldBtn) foldBtn.textContent = '展开 ▾';
          }
        } catch (er) {}
      }
      var it = $('#introText');
      if (it) it.textContent = (S.quiz && S.quiz.view)
        ? '提交后查看：这是你已提交的网页作品，可点右侧素材查看页面，不能修改。'
        : '网页设计题：完成代码后点右侧「完成题目」，按本测验的次数限制提交。';
    }
    /* 提交后查看模式：代码框只读，「完成题目」按钮隐藏 */
    if (S.quiz && S.quiz.view) {
      edHtml.readOnly = true;
      edCss.readOnly = true;
      var st = $('#stSaved');
      if (st) { st.textContent = '只读查看（已提交）'; st.style.color = ''; }
    }
    /* HTML 页签右侧显示当前编辑的网页文件名（截图箭头位置） */
    var tabs = document.querySelector('.ds-tabs');
    if (tabs && !$('#edFileName')) {
      var fn = document.createElement('span');
      fn.id = 'edFileName'; fn.className = 'ed-file-name';
      fn.textContent = '网页作品.html';
      fn.title = '当前编辑的网页文件（提交后归档为 网页作品.html）';
      var hb = tabs.querySelector('button[data-tab="html"]');
      if (hb && hb.parentNode) hb.parentNode.insertBefore(fn, hb.nextSibling);
      else tabs.appendChild(fn);
    }
    /* 素材面板改为独立第三列（2026-12-18）：不再覆盖预览、不会被挤变形；
       素材逐行显示、面板自身可单独滚动。用注入样式只改本文件，避免动全局 CSS。 */
    var body = document.querySelector('.ds-body');
    if (body) {
      body.classList.add('ds-quiz-mode');
      if (S.quiz && S.quiz.view) body.classList.add('ds-quiz-view');
    }
    /* 2026-12-21：测验网页题整页可滚动；题目内容只在顶部一处显示。 */
    document.documentElement.classList.add('ds-quiz-page');
    if (!$('#wbQuizCss')) {
      var st = document.createElement('style');
      st.id = 'wbQuizCss';
      st.textContent = [
        '.ds-body.ds-quiz-mode .ds-imgpanel{position:relative;right:auto;top:auto;bottom:auto;',
        'z-index:1;flex:0 0 246px;width:246px;box-shadow:none;transition:none;',
        'border-left:1px solid var(--line)}',
        '.ds-body.ds-quiz-mode .ds-imgpanel:not(.open){display:none}',
        '.ds-body.ds-quiz-mode .ds-imgpanel .kb-search{display:none}',
        '.ds-body.ds-quiz-mode .ds-imgpanel .kb-list{overflow:auto;flex:1;min-height:0}',
        '.ds-body.ds-quiz-mode .ds-imgpanel .img-grid{',
        'display:flex;flex-direction:column;gap:8px;padding:8px 10px 14px}',
        '.ds-body.ds-quiz-mode .qm-item{display:flex;align-items:center;gap:9px;width:100%;',
        'padding:7px;border:1px solid var(--line);border-radius:11px;background:var(--card);',
        'cursor:pointer;text-align:left;color:var(--ink);font:inherit}',
        '.ds-body.ds-quiz-mode .qm-item:hover{border-color:var(--brand);background:var(--card-2)}',
        '.ds-body.ds-quiz-mode .qm-thumb{flex:0 0 40px;width:40px;height:40px;border-radius:8px;',
        'overflow:hidden;background:var(--card-2);display:flex;align-items:center;justify-content:center}',
        '.ds-body.ds-quiz-mode .qm-thumb img{width:100%;height:100%;object-fit:cover;display:block}',
        /* 2026-12-19：网页/文本素材的预览图标缩小，避免列表被大图标撑得很高 */
        '.ds-body.ds-quiz-mode .qm-ic{font-size:11px;font-weight:700;letter-spacing:.2px;line-height:1}',
        '.ds-body.ds-quiz-mode .qm-meta{flex:1;min-width:0;display:flex;flex-direction:column;gap:3px}',
        '.ds-body.ds-quiz-mode .qm-meta b{font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}',
        '.ds-body.ds-quiz-mode .qm-meta small{font-size:11px;color:var(--ink3)}',
        /* 多类型素材：每项带「引用 / 预览」快捷按钮 */
        '.ds-body.ds-quiz-mode .qm-acts{display:flex;gap:4px;flex:0 0 auto}',
        '.ds-body.ds-quiz-mode .qm-mini-act{border:1px solid var(--line);background:var(--card-2);',
        'color:var(--ink2);border-radius:6px;padding:3px 6px;font-size:10.5px;cursor:pointer}',
        '.ds-body.ds-quiz-mode .qm-mini-act:hover{border-color:var(--brand);color:var(--brand)}',
        /* 素材预览浮层：图片 / 网页 / PDF / 音视频 / 文本统一查看 */
        '.qm-preview-mask{position:fixed;inset:0;z-index:3000;background:rgba(20,24,22,.55);',
        'display:flex;align-items:center;justify-content:center;padding:24px}',
        '.qm-preview-box{width:min(920px,94vw);max-height:88vh;display:flex;flex-direction:column;',
        'background:var(--card,#fff);border-radius:14px;box-shadow:0 18px 60px rgba(0,0,0,.3);overflow:hidden}',
        '.qm-preview-head{display:flex;align-items:center;gap:10px;padding:10px 14px;',
        'border-bottom:1px solid var(--line);font-size:13px}',
        '.qm-preview-head b{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}',
        '.qm-preview-head a,.qm-preview-head button{font-size:11.5px;color:var(--brand);',
        'background:transparent;border:1px solid var(--line);border-radius:7px;padding:4px 9px;cursor:pointer;',
        'text-decoration:none}',
        '.qm-preview-body{flex:1;min-height:180px;overflow:auto;background:var(--card-2,#faf8f6);',
        'display:flex;align-items:center;justify-content:center;padding:14px}',
        '.qm-preview-body img,.qm-preview-body video{max-width:100%;max-height:70vh}',
        '.qm-preview-body iframe{width:100%;height:66vh;border:0;background:#fff}',
        '.qm-preview-body pre{width:100%;max-height:70vh;overflow:auto;white-space:pre-wrap;',
        'word-break:break-word;font-size:12.5px;line-height:1.6;text-align:left}',
        '.qm-preview-note{color:var(--ink3);font-size:13px;text-align:center;line-height:1.8}',
        /* HTML 页签右侧：当前编辑的网页文件名（完整显示，不截断） */
        '.ds-quiz-mode .ds-tabs .ed-file-name{display:inline-flex;align-items:center;gap:4px;',
        'margin-left:8px;padding:2px 9px;border-radius:20px;background:var(--brand-soft,#f0e7e4);',
        'color:var(--brand,#b23c2e);font-size:11.5px;white-space:nowrap;max-width:none;',
        'overflow:visible;text-overflow:clip}',
        '.ds-quiz-mode .ds-tabs .ed-file-name::before{content:"📄";font-size:12px}',
        /* 2026-12-19：测验模式隐藏「整个网页的代码…」提示文字，文件名旁不再堆字 */
        '.ds-quiz-mode .ds-tabs #tabHint{display:none!important}',
        /* 2026-12-19：预览标题改造成「浏览器地址栏」——从实时预览右侧移到其下方独立一行 */
        '.ds-quiz-mode .ds-pv-head #pvTitle,.ds-quiz-mode .ds-pv-head .pv-title,',
        '.ds-quiz-mode .ds-pv-head #pvAddr,.ds-quiz-mode .ds-pv-head .pv-addr{display:none!important}',
        '.ds-quiz-mode .ds-pv-addrbar{display:flex;align-items:center;gap:8px;padding:5px 12px 7px;',
        'border-bottom:1px solid var(--line);background:var(--card-2,#faf8f6);min-width:0}',
        '.ds-quiz-mode .ds-pv-addrbar .pv-url{display:flex;align-items:center;gap:6px;flex:1;min-width:0;',
        'padding:4px 10px;border:1px solid var(--line);border-radius:16px;background:var(--card,#fff);',
        'font-size:11.5px;color:var(--ink2);cursor:pointer}',
        '.ds-quiz-mode .ds-pv-addrbar .pv-url .pv-lock{color:var(--ok,#2f9e44);font-size:11px;flex:0 0 auto}',
        '.ds-quiz-mode .ds-pv-addrbar .pv-url .pv-url-txt{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}',
        '.ds-quiz-mode .ds-pv-addrbar .pv-url.hl{border-color:var(--brand);background:var(--brand-soft,#f0e7e4)}',
        /* 提交后只读查看：不显示提交按钮 / 显示方式开关 */
        '.ds-body.ds-quiz-view #btnSubmit,.ds-body.ds-quiz-view .mode-sw{display:none!important}',
        '.ds-body.ds-quiz-view .ds-editor{background:var(--card-2,#faf8f6)}',
        /* 预览头部：当前打开的网页素材文件名 + 返回主页面按钮 */
        '.ds-pv-head .pv-cur-file{display:none;align-items:center;gap:4px;',
        'max-width:210px;padding:2px 8px;border-radius:20px;background:var(--brand-soft,#f0e7e4);',
        'color:var(--brand,#b23c2e);font-size:11.5px;white-space:nowrap;overflow:hidden;',
        'text-overflow:ellipsis}',
        '.ds-pv-head .pv-cur-file.on{display:inline-flex}',
        '.ds-pv-head #pvBack{display:none}',
        '.ds-pv-head #pvBack.on{display:inline-flex}',
        '@media(max-width:860px){.ds-body.ds-quiz-mode .ds-imgpanel{position:absolute;',
        'right:0;top:0;bottom:0;width:min(86vw,280px);z-index:20;box-shadow:var(--shadow-lg)}}',
        /* 题目窗口：吸顶 + 可折叠 + 内部滚动（2026-12-21）。
           放在 .ds-app 直接子元素 #intro 上，页面滚动时粘在顶部，
           学生往下编辑代码 / 看预览时随时能对照题目要求。 */
        /* 2026-12-21：编辑区 / 预览区各自独立滚动，整页不再跟着滚。
           body 与 .ds-app 锁成视口高度，滚动条只出现在 textarea 与 .ds-stage；
           鼠标停在左侧就滚代码，停在右侧就滚预览，滚到底也不串到另一边。 */
        'html.ds-quiz-page,html.ds-quiz-page body{height:100%;min-height:0;overflow:hidden}',
        'html.ds-quiz-page .ds-app{height:100%;min-height:0;overflow:hidden}',
        'html.ds-quiz-page .ds-body{flex:1;min-height:0;overflow:hidden}',
        'html.ds-quiz-page .ds-code,html.ds-quiz-page .ds-preview{',
        'min-height:0;overflow:hidden}',
        /* 标题行常驻：HTML / 文件名 / 普通文本这一行，以及右侧实时预览标题和地址栏，
           都不随代码或预览内容滚动。 */
        'html.ds-quiz-page .ds-tabs,html.ds-quiz-page .ds-pv-head,',
        'html.ds-quiz-page .ds-pv-addrbar{position:sticky;top:0;z-index:30;',
        'flex:none;background:var(--card,#fffcF4)}',
        'html.ds-quiz-page .ds-editor,html.ds-quiz-page .code-pane{',
        'flex:1;min-height:0;overflow:hidden}',
        'html.ds-quiz-page .code-pane textarea{overflow-y:auto;overscroll-behavior:contain}',
        'html.ds-quiz-page .code-hl{overscroll-behavior:contain}',
        'html.ds-quiz-page .ds-stage{min-height:0;overflow:auto;overscroll-behavior:contain}',
        'html.ds-quiz-page iframe#pv{overscroll-behavior:contain}',
        'html.ds-quiz-page .ds-intro{display:block!important;position:sticky;top:0;z-index:60;',
        'margin:0;padding:0;border-radius:0;border:none;border-bottom:1px solid rgba(180,87,15,.22);',
        'background:var(--warn-soft);color:var(--warn);box-shadow:0 2px 10px rgba(0,0,0,.05)}',
        'html.ds-quiz-page .ds-intro-bar{display:flex;align-items:center;gap:8px;',
        'padding:6px 14px;cursor:pointer;user-select:none}',
        'html.ds-quiz-page .ds-intro-label{font-weight:700;font-size:12.5px;letter-spacing:.2px}',
        'html.ds-quiz-page .ds-intro-fold{margin-left:auto;border:1px solid rgba(180,87,15,.35);',
        'background:var(--card,#fff);color:var(--warn);border-radius:8px;padding:2px 10px;font-size:11.5px}',
        'html.ds-quiz-page .ds-intro-text{white-space:pre-wrap;line-height:1.6;font-size:13px;',
        'padding:0 14px 10px;max-height:38vh;overflow-y:auto;overscroll-behavior:contain;',
        'transition:max-height .18s ease}',
        'html.ds-quiz-page .ds-intro.folded .ds-intro-text{max-height:66px}'
      ].join('\n');
      document.head.appendChild(st);
    }
    initPvHead();
  }

  /* 预览头部标签与地址栏：测验模式、普通模式都要初始化，多网页跳转后可返回主页面 */
  function initPvHead() {
    // 在预览头部插入「当前文件」标签与返回按钮（只插一次）
    var head = document.querySelector('.ds-pv-head');
    if (head && !$('#pvCurFile')) {
      var cf = document.createElement('span');
      cf.className = 'pv-cur-file'; cf.id = 'pvCurFile';
      cf.title = '当前预览打开的网页素材文件';
      var back = document.createElement('button');
      back.type = 'button'; back.className = 'btn ghost sm'; back.id = 'pvBack';
      back.title = '返回自己编辑的主页面';
      back.textContent = '← 返回主页面';
      var title = $('#pvTitle');
      if (title && title.parentNode) {
        title.parentNode.insertBefore(cf, title.nextSibling);
        title.parentNode.insertBefore(back, cf.nextSibling);
      } else {
        head.appendChild(cf); head.appendChild(back);
      }
      /* 2026-12-19：把标题/地址从「实时预览」右侧搬到下方独立的浏览器地址栏。
         原 #pvTitle / #pvAddr 继续由 renderPreview 更新，这里只搬家并加高亮样式。 */
      var sec = document.querySelector('.ds-preview');
      if (sec && !$('#pvAddrBar')) {
        var bar = document.createElement('div');
        bar.className = 'ds-pv-addrbar'; bar.id = 'pvAddrBar';
        bar.innerHTML = '<span class="pv-url" id="pvUrl" title="点击定位到代码里的 title 标签">'
          + '<span class="pv-lock">🔒</span><span class="pv-url-txt" id="pvUrlTxt">本地预览</span></span>';
        if (head && head.parentNode) head.parentNode.insertBefore(bar, head.nextSibling);
        else sec.insertBefore(bar, sec.firstChild);
        var url = $('#pvUrl');
        if (url) url.onclick = function () {
          var i = edHtml.value.search(/<title[^>]*>/i);
          if (i < 0) { toast('代码里还没有 <title> 标签', 'err'); return; }
          edHtml.focus();
          edHtml.selectionStart = edHtml.selectionEnd = i + '<title>'.length;
          paintHL(); locateTagInPreview(edHtml);
        };
      }
      back.onclick = function () {
        /* 2026-12-19：编辑器代码从未被素材替换，返回只需重渲染学生自己的作品 */
        S.pvFile = null;
        S.quizMain = null;
        if (cf) { cf.className = 'pv-cur-file'; cf.textContent = ''; }
        back.className = 'btn ghost sm';
        renderPreview();
      };
    }
  }

  /* 2026-12-21：学生端素材 URL 必须显式带 role=student。
     浏览器加载 <img>/<iframe>/<video> 子资源时不会带 X-WB-Role 头，
     服务端只能靠 URL 查询里的 role=student 识别学生端、读 wb_ssid 并注入账号 FEK。
     教师端练习/配置不走这里（S.quiz 为空），外部链接也不追加。 */
  function quizMatUrl(u) {
    var s = String(u || '').trim();
    if (!s || !S.quiz) return s;
    if (/^(?:data:|blob:|https?:|\/\/)/i.test(s)) return s;
    if (/[?&]role=student(?:&|$)/i.test(s)) return s;
    return s + (s.indexOf('?') >= 0 ? '&' : '?') + 'role=student';
  }
  function quizNormMats(list) {
    return (list || []).map(function (m) {
      if (!m || typeof m !== 'object') return m;
      var o = Object.assign({}, m);
      if (o.url) o.url = quizMatUrl(o.url);
      return o;
    });
  }
  /* 当前可用的全部素材：测验题走题目素材表，普通网页设计走「资料」素材库。
     两处引用映射、链接跳转共用这一个入口，保证多网页链接跳转行为一致。 */
  function quizAllMats() {
    var base = S.quiz ? (S.quizMaterials || []).concat(S.quizMats || []) : [];
    if (!S.quiz && S.assets && S.assets.length) {
      base = base.concat(S.assets.map(function (a) {
        return { name: a.title, title: a.title, url: a.url, path: a.title, kind: a.kind };
      }));
    }
    return base;
  }

  /* 测验网页题：学生在代码里写素材文件名 / 相对路径（如 <img src="./01.png">、
     <video src="素材.mp4">、url('images/bg.jpg')），预览时自动换成该题素材的真实 URL。
     srcdoc 没有基地址，必须替换；同时按「完整路径优先、文件名兜底」匹配，
     支持子文件夹、同名文件和中文文件名。2026-12-19 扩展为多类型素材。 */
  function quizResolveMaterialRefs(doc) {
    var mats = quizAllMats();
    if (!S.quiz && !mats.length) return doc;
    /* 预览完整显示：图片/视频等比，宽表格与宽块不把右边内容裁掉。 */
    var FIX = '<style>img,video,canvas{max-width:100%;height:auto}'
      + 'html,body{max-width:100%;overflow-x:hidden}'
      + 'audio{display:block;max-width:100%}'
      + 'iframe{max-width:100%}'
      + 'table{max-width:100%;border-collapse:collapse}'
      + 'td,th{word-break:break-word;overflow-wrap:anywhere}'
      + 'div,section,article,ul,ol{box-sizing:border-box;max-width:100%}</style>';
    if (/<head[^>]*>/i.test(String(doc))) {
      doc = String(doc).replace(/(<head[^>]*>)/i, '$1' + FIX);
    } else if (/<html[^>]*>/i.test(String(doc))) {
      doc = String(doc).replace(/(<html[^>]*>)/i, '$1<head>' + FIX + '</head>');
    } else {
      doc = FIX + String(doc);
    }
    var exact = {}, base = {};
    function dec(v) { try { return decodeURIComponent(String(v)); } catch (e) { return String(v); } }
    function norm(v) {
      return dec(v || '').trim().replace(/\\/g, '/').replace(/^\.?\//, '')
        .split(/[?#]/)[0].replace(/\/+$/, '');
    }
    function addKey(raw, url) {
      var v = norm(raw);
      if (!v) return;
      var full = v.toLowerCase();
      var last = v.split('/').pop().toLowerCase();
      if (full && !exact[full]) exact[full] = url;
      if (last && !base[last]) base[last] = url;
    }
    mats.forEach(function (m) {
      if (!m || !m.url) return;
      var rel = String(m.path || '').replace(/^web\//, '');
      addKey(m.name || m.title, m.url);               // 上传时的完整相对路径
      addKey(rel, m.url);                            // web/<卷>__<题>/<field>/<name>
      addKey(rel.replace(/^[^/]+\/[^/]+\//, ''), m.url); // 去掉卷/题与 field 前缀
      addKey(rel.split('/').pop(), m.url);           // 纯文件名兜底
    });
    if (!Object.keys(exact).length && !Object.keys(base).length) return doc;
    function resolve(raw) {
      var s = String(raw || '').trim();
      if (!s || /^(?:data:|https?:|\/\/|#|javascript:|mailto:|about:)/i.test(s)) return '';
      var v = norm(s);
      if (!v) return '';
      var suffix = String(s).match(/([?#].*)$/);
      var u = exact[v.toLowerCase()] || base[v.split('/').pop().toLowerCase()];
      return u ? (u + (suffix ? suffix[1] : '')) : '';
    }
    function repl(all, attr, q, val) {
      var u = resolve(val);
      return u ? (attr + '=' + q + u + q) : all;
    }
    return String(doc)
      .replace(/(src|href)\s*=\s*(["'])([^"']*)\2/gi, repl)
      .replace(/url\(\s*(["']?)([^)"']+)\1\s*\)/gi, function (all, q, val) {
        var u = resolve(val);
        return u ? ('url(' + q + u + q + ')') : all;
      });
  }

  /* 字体自动匹配（2026-12-21）：学生代码里写 font face / font-family 用的是
     常见中文字体别名（宋体、微软雅黑、黑体…）。不同操作系统装的名字不一样
     （Windows 有 SimSun / Microsoft YaHei，macOS 是 Songti SC / PingFang SC），
     直接写死一个别名在当前机器上可能找不到而回退成默认字体。这里注入一段 CSS，
     把每个别名展开成「跨平台字体栈」，浏览器会按当前系统自动挑第一个能用的，
     既保持学生原本的字体意图，又在不同系统都能正确渲染。 */
  var QUIZ_FONT_STACKS = {
    '宋体': '"宋体","SimSun","Songti SC","STSong","Noto Serif CJK SC","Source Han Serif SC",serif',
    'simsun': '"宋体","SimSun","Songti SC","STSong",serif',
    '微软雅黑': '"微软雅黑","Microsoft YaHei","PingFang SC","Hiragino Sans GB","Microsoft YaHei UI","Noto Sans CJK SC",sans-serif',
    'microsoft yahei': '"微软雅黑","Microsoft YaHei","PingFang SC","Hiragino Sans GB",sans-serif',
    '黑体': '"黑体","SimHei","Heiti SC","STHeiti","PingFang SC","Noto Sans CJK SC",sans-serif',
    'simhei': '"黑体","SimHei","Heiti SC","STHeiti",sans-serif',
    '楷体': '"楷体","KaiTi","Kaiti SC","STKaiti","Noto Serif CJK SC",serif',
    'kaiti': '"楷体","KaiTi","Kaiti SC","STKaiti",serif',
    '仿宋': '"仿宋","FangSong","FangSong SC","STFangsong",serif',
    'fangsong': '"仿宋","FangSong","FangSong SC",serif',
    '隶书': '"隶书","LiSu","STKaiti",serif',
    '华文宋体': '"华文宋体","STSong","Songti SC","宋体",serif',
    '华文中宋': '"华文中宋","STZhongsong","Songti SC","宋体",serif',
    '幼圆': '"幼圆","YouYuan","PingFang SC",sans-serif',
    '新宋体': '"新宋体","NSimSun","宋体","SimSun",serif'
  };
  /* 素材图片内联（2026-12-21）：预览 iframe 是 sandbox="allow-same-origin" 的 srcdoc，
     里面 <img src="/api/...&role=student"> 这类子资源请求在部分浏览器里带不上学生
     登录态 → 401 → 裂图（右侧素材缩略图在父页面能显示，证明 URL/鉴权本身没问题）。
     根治：在父页面用带学生头的 fetch 把素材取回、转成 blob URL，再写进 srcdoc。
     iframe 加载同源 blob 不需要任何鉴权，图片必定显示。带缓存避免重复请求。 */
  var matBlobCache = {};
  function inlineQuizImages(doc) {
    if (!S.quiz) return Promise.resolve(doc);
    doc = String(doc || '');
    /* 只内联 <img src> / <video src> / <audio src> 这类媒体资源；
       <a href> 超链接保持原 web-material URL，否则点击素材页跳转会失效。 */
    var re = /<[^>]*\bsrc\s*=\s*(["'])(\/api\/v2\/quiz\/web-material\?[^"']+)\1[^>]*>/gi;
    var reCss = /url\(\s*(["']?)(\/api\/v2\/quiz\/web-material\?[^)"']+)\1\s*\)/gi;
    var urls = [], m;
    while ((m = re.exec(doc))) {
      var u = m[2];
      if (urls.indexOf(u) < 0) urls.push(u);
    }
    while ((m = reCss.exec(doc))) {
      var cu = m[2];
      if (urls.indexOf(cu) < 0) urls.push(cu);
    }
    if (!urls.length) return Promise.resolve(doc);
    return Promise.all(urls.map(function (u) {
      if (matBlobCache[u] !== undefined) return Promise.resolve(matBlobCache[u] ? [u, matBlobCache[u]] : null);
      return fetch(u, { credentials: 'same-origin', headers: { 'X-WB-Role': 'student' } })
        .then(function (r) {
          if (!r.ok) throw new Error('HTTP ' + r.status);
          var ct = r.headers.get('content-type') || '';
          if (/application\/json/.test(ct)) throw new Error('素材不存在');
          return r.blob();
        })
        .then(function (blob) {
          var bu = URL.createObjectURL(blob);
          matBlobCache[u] = bu;
          return [u, bu];
        })
        .catch(function () { matBlobCache[u] = null; return null; });
    })).then(function (pairs) {
      pairs.forEach(function (p) { if (p) doc = doc.split(p[0]).join(p[1]); });
      return doc;
    });
  }

  /* 字号兼容（2026-12-22 重写）：学生教材写法是 <font size="8"> 大标题、
     <font size="5"> 正文，也有 <font size="16"> / 36 / 40 这类像素写法。
     旧版只把 >=8 改写成 font-size:8px，而 1-7 仍交给浏览器按相对字号渲染
     （size=5 约 18px），结果「size=8」反而比「size=5」小；再加上各电脑默认
     字号 / 最小字号 / <font size> clamp 策略不同，就出现「8 大 5 小」和
     「5 比 8 大」两种相反结果。
     试题原文明确要求「一级标题字号为 8 像素、段落字号为 5 像素」，因此这套
     教材里 <font size=N> 的数字一律代表像素。现在统一把 1..999 全部映射成
     font-size:Npx：size=8 → 8px、size=5 → 5px、size=16 → 16px。
     这样 8 恒大于 5，且跨电脑不受浏览器默认字号 / 最小字号 / clamp 影响。
     只改预览用的 srcdoc，绝不改学生落盘的源 HTML（判分仍读原属性）。 */
  function quizFontFixSize(doc) {
    if (!S.quiz) return doc;
    doc = String(doc || '');
    return doc.replace(/<font\b([^>]*)>/gi, function (tag, attrs) {
      var m = /\bsize\s*=\s*(["']?)([^"'\s>]*)\1/i.exec(attrs);
      if (!m) return tag;
      var raw = String(m[2] || '').trim();
      var pm = /^(\d+(?:\.\d+)?)\s*(?:px|像素)?$/i.exec(raw);
      if (!pm) return tag;                       // ***** / 空 / 乱写的值：不动
      var size = parseFloat(pm[1]);
      if (!(size >= 1 && size <= 999)) return tag;
      var fs = 'font-size:' + (Math.round(size * 100) / 100) + 'px;';
      var sm = /\bstyle\s*=\s*(["'])([\s\S]*?)\1/i.exec(attrs);
      if (sm) {
        if (/\bfont-size\s*:/i.test(sm[2])) return tag;   // 已有字号设置，尊重学生原意
        attrs = attrs.replace(sm[0], 'style="' + sm[2] + fs + '"');
        return '<font' + attrs + '>';
      }
      return '<font' + attrs + ' style="' + fs + '">';
    });
  }

  function quizFontAutoMatch(doc) {
    if (!S.quiz) return doc;                 // 只有测验网页题才做，普通设计器保持原样
    doc = String(doc || '');
    doc = quizFontFixSize(doc);              // 先修正 <font size=N> 的像素字号（教材写法）
    /* 1) 收集代码里真正用到的字体名：<font face="...">、font-family: ... */
    var used = {};
    Object.keys(QUIZ_FONT_STACKS).forEach(function (key) {
      var re = new RegExp('(face\\s*=\\s*["\']?' + key.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\$&')
        + '["\']?)|(font-family\\s*:\\s*[^;}"\']*' + key.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\$&') + ')', 'i');
      if (re.test(doc)) used[key] = 1;
    });
    var keys = Object.keys(used);
    if (!keys.length) return doc;
    /* 2) 生成覆盖规则。用 !important 保证盖过 <font face> 这个表现属性，
       同时选择器限定到具体字体名，不影响学生其它字体设置。 */
    var rules = keys.map(function (key) {
      var stack = QUIZ_FONT_STACKS[key];
      var kw = key.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\$&');
      return 'font[face="' + kw + '" i]{font-family:' + stack + '!important}'
        + '\n*[style*="font-family:' + kw + '" i]{font-family:' + stack + '!important}';
    });
    var tag = '<style data-wb-fontmatch="1">' + rules.join('\n') + '</style>';
    if (/<head[^>]*>/i.test(doc)) return doc.replace(/(<head[^>]*>)/i, '$1' + tag);
    if (/<html[^>]*>/i.test(doc)) return doc.replace(/(<html[^>]*>)/i, '$1' + tag);
    return tag + doc;
  }

  /* ---------------- 基础工具 ---------------- */
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  var toastTimer = null;
  function toast(msg, tone) {
    /* 2.0.55：全站统一轻提示（工作台 WBUI），样式与居中策略由 design.css 覆盖，
       与打字 / 像素画一致；组件没加载时退回原来的底部吐司，保证提示不丢。 */
    if (window.WBUI && WBUI.toast) {
      WBUI.toast(msg, tone === 'ok' ? 'ok' : tone === 'err' ? 'err' : (tone || 'info'));
      return;
    }
    var t = $('#toast');
    if (!t) return;
    t.textContent = msg;
    t.className = 'ds-toast on' + (tone ? ' ' + tone : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.className = 'ds-toast'; }, 2600);
  }
  function api(url, opt) {
    /* 2026-11-29：学生网页设计页在 iframe 内，请求带 X-WB-Role: student，
       服务端据此读写独立 wb_ssid cookie，不与教师端 wb_sid 互相覆盖。 */
    var _opt = Object.assign({
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' }
    }, opt || {});
    _opt.headers = Object.assign({}, _opt.headers || {}, { 'X-WB-Role': 'student' });
    return fetch(url, _opt).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        j._status = r.status;
        return j;
      });
    });
  }

  /* ---------------- 主题跟随外层工作台 ----------------
     同源 iframe 能读父窗口的 CSS 变量：老师/学生切换主题后，
     设计器不用重载也是同一套配色。读不到（单独打开本页）就用默认暖色。 */
  var THEME_VARS = ['--brand', '--brand-2', '--brand-soft', '--accent', '--accent-soft',
                    '--bg', '--card', '--card-2', '--line', '--line-2',
                    '--ink', '--ink2', '--ink3', '--ok', '--warn', '--err',
                    '--warn-soft', '--err-soft', '--ok-soft', '--radius', '--radius-lg',
                    '--shadow', '--shadow-lg'];
  function syncTheme() {
    try {
      var p = window.parent;
      if (!p || p === window || !p.document) return;
      var pr = p.document.documentElement;
      var cs = p.getComputedStyle(pr);
      var pairs = [
        ['--brand', '--brand-primary'], ['--brand-2', '--brand-hover'],
        ['--brand-soft', '--brand-soft'], ['--bg', '--bg-page'],
        ['--card', '--bg-surface'], ['--card-2', '--bg-page'],
        ['--ink', '--text-primary'], ['--ink2', '--text-secondary'],
        ['--line', '--border'], ['--line-2', '--border']
      ];
      pairs.forEach(function (it) {
        var v = cs.getPropertyValue(it[1]);
        if (v && String(v).trim()) document.documentElement.style.setProperty(it[0], String(v).trim());
      });
      var mode = pr.getAttribute('data-mode') ||
        (p.document.body && p.document.body.getAttribute('data-mode')) || '';
      if (mode === 'dark') document.documentElement.setAttribute('data-mode', 'dark');
      else if (mode === 'light') document.documentElement.setAttribute('data-mode', 'light');
      else {
        var isDark = pr.getAttribute('data-theme') &&
          /dark/.test(pr.getAttribute('data-theme') || '');
        document.documentElement.setAttribute('data-mode', isDark ? 'dark' : 'light');
      }
      // 主题变量被覆盖后，重新量一次预览（圆角/字号可能变）
      fit();
    } catch (e) { /* 单独打开 / 跨域：保持默认 */ }
  }
  function watchTheme() {
    try {
      var p = window.parent;
      if (!p || p === window || !p.document) return;
      var mo = new MutationObserver(function () { syncTheme(); });
      mo.observe(p.document.documentElement, { attributes: true,
        attributeFilter: ['data-theme', 'data-mode', 'class', 'style'] });
      if (p.document.body) {
        mo.observe(p.document.body, { attributes: true, attributeFilter: ['class', 'style'] });
      }
    } catch (e) {}
  }

  /* ---------------- 模板 ---------------- */
  var BASE_CSS =
    'html,body{margin:0;padding:0}\n' +
    'body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;' +
    'color:#3b322a;background:#fff;line-height:1.7}\n' +
    'img{max-width:100%}\n';

  var TPL = {
    /* 默认模板（2.0.41）：内容用「测试内容」—— 一眼能看出是示例，
       学生照着改文字就行，不会被当成某个真人已经写好的作业。
       第一行注释在预览里不显示，只在代码区提示「这是示例」。 */
    card: {
      name: '我的名片（示例）',
      html: '<!-- 这是示例内容，把姓名 / 班级 / 爱好改成你自己的 -->\n' +
        '<div class="wrap">\n' +
        '    <div class="card">\n' +
        '        <div class="avatar">🎨</div>\n' +
        '        <h1>张三</h1>\n' +
        '        <p class="sub">示例中学 · 七年级（1）班</p>\n' +
        '        <p class="desc">这里写一句自我介绍：爱好、特长、正在学什么。<br>把这句话换成你自己的话。</p>\n' +
        '        <div class="tags">\n' +
        '            <span>标签一</span><span>标签二</span><span>标签三</span>\n' +
        '        </div>\n' +
        '        <button class="btn">给我留言</button>\n' +
        '    </div>\n' +
        '</div>',
      css: 'body {\n' +
        '    background: linear-gradient(135deg, #fdf3e7, #f3ece0);\n' +
        '    padding: 48px 16px;\n' +
        '}\n' +
        '.wrap {\n' +
        '    display: flex;\n' +
        '    justify-content: center;\n' +
        '}\n' +
        '.card {\n' +
        '    width: 320px;\n' +
        '    background: #fff;\n' +
        '    border-radius: 20px;\n' +
        '    padding: 32px 26px;\n' +
        '    text-align: center;\n' +
        '    box-shadow: 0 16px 36px rgba(122, 82, 50, .14);\n' +
        '}\n' +
        '.avatar {\n' +
        '    width: 84px;\n' +
        '    height: 84px;\n' +
        '    margin: 0 auto 14px;\n' +
        '    border-radius: 50%;\n' +
        '    background: linear-gradient(135deg, #f6b26b, #b45b33);\n' +
        '    font-size: 42px;\n' +
        '    line-height: 84px;\n' +
        '}\n' +
        'h1 {\n' +
        '    margin: 0;\n' +
        '    font-size: 24px;\n' +
        '    letter-spacing: 1px;\n' +
        '}\n' +
        '.sub {\n' +
        '    margin: 4px 0 16px;\n' +
        '    font-size: 13px;\n' +
        '    color: #9a8b7f;\n' +
        '}\n' +
        '.desc {\n' +
        '    margin: 0 0 18px;\n' +
        '    font-size: 14px;\n' +
        '    color: #6b5d52;\n' +
        '}\n' +
        '.tags {\n' +
        '    display: flex;\n' +
        '    justify-content: center;\n' +
        '    gap: 8px;\n' +
        '    margin-bottom: 22px;\n' +
        '}\n' +
        '.tags span {\n' +
        '    font-size: 12px;\n' +
        '    padding: 4px 12px;\n' +
        '    border-radius: 999px;\n' +
        '    background: #f6e7d6;\n' +
        '    color: #b45b33;\n' +
        '}\n' +
        '.btn {\n' +
        '    width: 100%;\n' +
        '    height: 42px;\n' +
        '    border: none;\n' +
        '    border-radius: 12px;\n' +
        '    background: linear-gradient(135deg, #b45b33, #c9713f);\n' +
        '    color: #fff;\n' +
        '    font-size: 15px;\n' +
        '    cursor: pointer;\n' +
        '    transition: transform .2s, box-shadow .2s;\n' +
        '}\n' +
        '.btn:hover {\n' +
        '    transform: translateY(-2px);\n' +
        '    box-shadow: 0 10px 20px rgba(180, 91, 51, .3);\n' +
        '}'
    },

    home: {
      name: '个人主页（示例）',
      html: '<!-- 这是示例内容，改成你自己的名字和介绍 -->\n' +
        '<header class="top">\n' +
        '    <b>🌟 张三的网页</b>\n' +
        '    <nav><a href="#">首页</a><a href="#">作品</a><a href="#">关于</a></nav>\n' +
        '</header>\n' +
        '<section class="hero">\n' +
        '    <h1>你好，我是张三</h1>\n' +
        '    <p>一句话介绍自己：喜欢什么、正在学什么。</p>\n' +
        '</section>\n' +
        '<main class="grid">\n' +
        '    <div class="box"><div class="ic">🎨</div><h3>我的爱好</h3><p>写一项爱好。</p></div>\n' +
        '    <div class="box"><div class="ic">🤖</div><h3>我的社团</h3><p>写一项社团活动。</p></div>\n' +
        '    <div class="box"><div class="ic">🏀</div><h3>我的运动</h3><p>写一项运动。</p></div>\n' +
        '</main>\n' +
        '<footer>© 2026 示例中学 · 信息科技</footer>',
      css: 'body {\n' +
        '    background: #faf7f0;\n' +
        '}\n' +
        '.top {\n' +
        '    display: flex;\n' +
        '    align-items: center;\n' +
        '    gap: 20px;\n' +
        '    padding: 14px 28px;\n' +
        '    background: #fff;\n' +
        '    box-shadow: 0 2px 10px rgba(0, 0, 0, .05);\n' +
        '}\n' +
        '.top b {\n' +
        '    font-size: 16px;\n' +
        '}\n' +
        '.top nav {\n' +
        '    margin-left: auto;\n' +
        '    display: flex;\n' +
        '    gap: 18px;\n' +
        '}\n' +
        '.top a {\n' +
        '    color: #84756a;\n' +
        '    text-decoration: none;\n' +
        '    font-size: 14px;\n' +
        '}\n' +
        '.top a:hover {\n' +
        '    color: #b45b33;\n' +
        '}\n' +
        '.hero {\n' +
        '    padding: 64px 28px 54px;\n' +
        '    text-align: center;\n' +
        '    background: linear-gradient(135deg, #fdf0e3, #eef3ea);\n' +
        '}\n' +
        '.hero h1 {\n' +
        '    margin: 0 0 10px;\n' +
        '    font-size: 34px;\n' +
        '    letter-spacing: 2px;\n' +
        '}\n' +
        '.hero p {\n' +
        '    margin: 0;\n' +
        '    color: #84756a;\n' +
        '}\n' +
        '.grid {\n' +
        '    display: grid;\n' +
        '    grid-template-columns: repeat(3, 1fr);\n' +
        '    gap: 18px;\n' +
        '    max-width: 900px;\n' +
        '    margin: 34px auto;\n' +
        '    padding: 0 28px;\n' +
        '}\n' +
        '.box {\n' +
        '    background: #fff;\n' +
        '    border-radius: 16px;\n' +
        '    padding: 22px 18px;\n' +
        '    box-shadow: 0 6px 18px rgba(60, 30, 10, .07);\n' +
        '    transition: transform .2s;\n' +
        '}\n' +
        '.box:hover {\n' +
        '    transform: translateY(-4px);\n' +
        '}\n' +
        '.box .ic {\n' +
        '    font-size: 30px;\n' +
        '}\n' +
        '.box h3 {\n' +
        '    margin: 10px 0 6px;\n' +
        '    font-size: 17px;\n' +
        '}\n' +
        '.box p {\n' +
        '    margin: 0;\n' +
        '    font-size: 13.5px;\n' +
        '    color: #84756a;\n' +
        '}\n' +
        'footer {\n' +
        '    text-align: center;\n' +
        '    padding: 26px;\n' +
        '    font-size: 12.5px;\n' +
        '    color: #9a8b7f;\n' +
        '}'
    },

    gallery: {
      name: '图片画廊',
      html: '<h1 class="title">我的摄影小展</h1>\n' +
        '<p class="sub">把喜欢的三张照片排成一面墙（这里用色块代替照片）</p>\n' +
        '<div class="wall">\n' +
        '    <figure><div class="ph p1">🌅</div><figcaption>清晨的操场</figcaption></figure>\n' +
        '    <figure><div class="ph p2">🏫</div><figcaption>放学后的走廊</figcaption></figure>\n' +
        '    <figure><div class="ph p3">🌿</div><figcaption>窗台上的绿萝</figcaption></figure>\n' +
        '</div>',
      css: 'body {\n' +
        '    background: #f6f2ea;\n' +
        '    padding: 40px 28px;\n' +
        '}\n' +
        '.title {\n' +
        '    margin: 0;\n' +
        '    font-size: 28px;\n' +
        '    text-align: center;\n' +
        '    letter-spacing: 3px;\n' +
        '}\n' +
        '.sub {\n' +
        '    margin: 6px 0 28px;\n' +
        '    text-align: center;\n' +
        '    font-size: 13px;\n' +
        '    color: #9a8b7f;\n' +
        '}\n' +
        '.wall {\n' +
        '    display: grid;\n' +
        '    grid-template-columns: repeat(3, 1fr);\n' +
        '    gap: 16px;\n' +
        '    max-width: 900px;\n' +
        '    margin: 0 auto;\n' +
        '}\n' +
        'figure {\n' +
        '    margin: 0;\n' +
        '    background: #fff;\n' +
        '    border-radius: 12px;\n' +
        '    overflow: hidden;\n' +
        '    box-shadow: 0 8px 20px rgba(60, 30, 10, .12);\n' +
        '}\n' +
        '.ph {\n' +
        '    height: 170px;\n' +
        '    display: flex;\n' +
        '    align-items: center;\n' +
        '    justify-content: center;\n' +
        '    font-size: 46px;\n' +
        '    transition: transform .3s;\n' +
        '}\n' +
        '.p1 { background: linear-gradient(135deg, #ffd9a8, #f4a261); }\n' +
        '.p2 { background: linear-gradient(135deg, #cfe3f7, #8fb8d9); }\n' +
        '.p3 { background: linear-gradient(135deg, #d8ecd4, #9cc39a); }\n' +
        'figure:hover .ph {\n' +
        '    transform: scale(1.06);\n' +
        '}\n' +
        'figcaption {\n' +
        '    padding: 10px 12px;\n' +
        '    font-size: 12.5px;\n' +
        '    color: #6b5d52;\n' +
        '    text-align: center;\n' +
        '}'
    },

    /* 空白页（2.0.41）：真的什么都不给 —— HTML 与 CSS 两个框都是空的，
       预览是一片白。raw:true 让 applyTemplate 跳过「补文档骨架」，
       否则学生会看到一个只有 <!DOCTYPE> 的壳，反而不知道从哪下手。 */
    blank: {
      name: '空白页',
      html: '<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n    <meta charset="UTF-8">\n    <title>我的第一个网页</title>\n    <style>\n        h1 {\n            color: #b45b33;\n        }\n    </style>\n</head>\n<body>\n    <h1>我的第一个网页</h1>\n</body>\n</html>',
      css: ''
    }
  };

  /* ---------------- 预览 ---------------- */
  function buildDoc(html, css) {
    return '<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="UTF-8">' +
      '<style>' + BASE_CSS + '</style>\n<style>' + (css || '') + '</style>\n' +
      '</head><body>\n' + (html || '') + '\n</body></html>';
  }

  var renderSeq = 0;
  /** CSS 页签顶部附一段「平台已经加上的基础样式」清单（写成注释）。
      学生因此能看到这个页面实际用到的全部标签规则，又不会跟自己的样式打架。
      重复调用不会叠加：已经带过就原样返回。 */
  function cssWithHint(css) {
    css = String(css || '');
    if (css.indexOf('平台已自动给这个页面') >= 0) return css;
    var lines = BASE_CSS.replace(/\s+$/, '').split('\n').map(function (l) { return '    ' + l; });
    return '/* 平台已自动给这个页面加上下面这些基础样式（不用重复写）：\n'
      + lines.join('\n')
      + '\n   下面是这个页面自己的规则。 */\n' + css;
  }
  /** 把「片段」补成完整网页文档；本来就是完整文档的原样返回（2.0.41）。
      CSS 直接写进 <style> 段 —— 不再有单独的 CSS 窗口，学生在一个框里看到整页。 */
  function docOf(html, css) {
    var h = String(html || '');
    if (/<!DOCTYPE|<html[\s>]/i.test(h)) return h;
    var style = (BASE_CSS + '\n' + String(css || '')).replace(/\s+$/, '');
    var ind = function (t, n) {
      var pad = new Array(n + 1).join(' ');
      return String(t || '').split('\n').map(function (l) { return l ? pad + l : l; }).join('\n');
    };
    return '<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n'
      + '    <meta charset="UTF-8">\n'
      + '    <meta name="viewport" content="width=device-width, initial-scale=1">\n'
      + '    <title>我的网页</title>\n'
      + '    <style>\n' + ind(style, 4) + '\n    </style>\n'
      + '</head>\n<body>\n'
      + ind(h, 4) + '\n</body>\n</html>';
  }
  /** 预览用的最终文档（2.0.41）：一个代码区、一份文档，直接用 edHtml；
      样式就在它自己的 <style> 段里，不再从别处拼。只有老草稿是纯 body 片段时，
      才退回 buildDoc 把片段补成整页。 */
  function composeDoc() {
    var h = String(edHtml.value || '');
    if (/<!DOCTYPE|<html[\s>]/i.test(h)) return h;
    return buildDoc(h, edCss.value);
  }
  async function renderPreview() {
    var seq = ++renderSeq;
    var doc = quizFontAutoMatch(quizResolveMaterialRefs(composeDoc()));
    /* 测验模式：先把素材图片在父页面取回转 blob，iframe 里加载 blob 免鉴权，
       彻底避免 sandbox 子资源带不上学生态导致的裂图。图片失败也不阻断预览。 */
    if (S.quiz) {
      try {
        doc = await inlineQuizImages(doc);
        if (seq !== renderSeq) return;   // 期间又有新渲染，丢弃这次结果
      } catch (e) {}
    }
    /* 测验模式：正常重渲染的是学生自己的主页面，清掉「当前打开素材」标签。
       注意 quizOpenMaterialPage 自己写 srcdoc、不走这里，所以不会误清。 */
    if (S.quiz) {
      S.pvFile = null;
      var _cf = $('#pvCurFile');
      if (_cf) { _cf.className = 'pv-cur-file'; _cf.textContent = ''; }
      var _bk = $('#pvBack');
      if (_bk) _bk.className = 'btn ghost sm';
    }
    /* 浏览器标签式显示 <title>：srcdoc 的标题不会出现在 iframe 页面里，
       学生写了 title 却看不到效果，这里同步读出来贴到预览区顶部（2026-11-28）。 */
    var titleEl = document.getElementById('pvTitle');
    if (titleEl) {
      var m = /<title[^>]*>([\s\S]*?)<\/title>/i.exec(doc);
      var t = m ? m[1].replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').trim() : '';
      titleEl.textContent = t || '未设置页面标题';
      titleEl.title = t ? ('页面标题：' + t + '（点击定位到代码里的 title 标签）') : '代码里还没有 <title> 标签';
      if (titleEl.classList) titleEl.classList.toggle('empty', !t);
    }
    /* 地址栏按真实网页效果显示：🔒 本地预览 · <title>，和 title 标签同步。 */
    var addrEl = document.getElementById('pvAddr');
    var tm = /<title[^>]*>([\s\S]*?)<\/title>/i.exec(doc);
    var tt = tm ? tm[1].replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').trim() : '';
    if (addrEl) {
      addrEl.textContent = '🔒 本地预览 · ' + (tt || (S.pvFile || '我的网页.html'));
      addrEl.title = '页面标题：' + (tt || '（未设置）') + '（点击定位到代码里的 title 标签）';
      addrEl.style.cursor = 'pointer';
      if (!addrEl._wbTitleBound) {
        addrEl._wbTitleBound = true;
        addrEl.onclick = function () {
          var i = edHtml.value.search(/<title[^>]*>/i);
          if (i < 0) { toast('代码里还没有 <title> 标签', 'err'); return; }
          edHtml.focus();
          edHtml.selectionStart = edHtml.selectionEnd = i + '<title>'.length;
          paintHL(); locateTagInPreview(edHtml);
        };
      }
    }
    /* 2026-12-19：下方独立的浏览器地址栏，显示 title 内容 + 当前文件名 */
    var urlTxt = document.getElementById('pvUrlTxt');
    if (urlTxt) {
      var shown = tt || (S.pvFile ? String(S.pvFile).split('/').pop() : '我的网页.html');
      urlTxt.textContent = '本地预览 · ' + shown;
      var urlBox = document.getElementById('pvUrl');
      if (urlBox) urlBox.title = '页面标题：' + (tt || '（未设置）') + '（点击定位到代码里的 title 标签）';
    }
    return new Promise(function (resolve) {
      var done = false;
      function fin() {
        if (done || seq !== renderSeq) return;
        done = true;
        pv.removeEventListener('load', fin);
        try { hookPreview(); } catch (e) {}
        measure();
        resolve();
      }
      pv.addEventListener('load', fin);
      pv.srcdoc = doc;
      setTimeout(fin, 1800);   // 兜底：个别情况下 load 不触发也不能卡死提交
    });
  }

  /* 预览里点链接不要跳走：学生自己测 hover 是需要的，但跳转会把预览搞成
     404 / 外站，看起来像「网页坏了」。同源才能挂这个监听，挂不上就算了。
     2026-12-18：测验网页题例外——代码里的素材文件名已映射成 web-material 真实
     URL（接口返回 text/html），允许在预览窗内跳转渲染，学生能点开「网站主页.html」
     等网页素材查看效果；表单依旧拦截。 */
  /* 测验网页题：找到某个 href 对应的本题素材（网页文件）。
     href 可能是被映射后的 /api/v2/quiz/web-material?f=...（子页面里的链接），
     也可能是学生手写的原文件名（主页面代码里的链接）。返回 {url,name} 或 null。 */
  function quizLinkTarget(href) {
    if (!href) return null;
    var mats = quizAllMats();
    // 1) 已经是素材真实 URL
    var murl = String(href);
    if (/\/api\/v2\/quiz\/web-material/.test(murl)) {
      var name = '';
      try {
        var u = new URL(murl, location.href);
        var f = u.searchParams.get('f') || '';
        name = decodeURIComponent(f).split('/').pop();
      } catch (e) {}
      return { url: murl, name: name || '网页素材' };
    }
    // 1b) 普通素材库链接 /cw/<文件id>：多网页链接直接在预览窗内打开
    if (/^\/cw\//i.test(murl)) {
      var baseUrl = murl.split('?')[0];
      var nm2 = baseUrl.replace(/^\/cw\//, '').split('/').pop();
      try { nm2 = decodeURIComponent(nm2); } catch (e) {}
      for (var k = 0; k < mats.length; k++) {
        if (mats[k] && String(mats[k].url || '').split('?')[0] === baseUrl) {
          return { url: murl, name: String(mats[k].name || mats[k].title || nm2).split('/').pop() };
        }
      }
      return { url: murl, name: nm2 };
    }
    // 2) 学生手写的相对文件名，匹配本题素材
    var base = murl.replace(/^\.?\//, '').split(/[?#]/)[0];
    try { base = decodeURIComponent(base); } catch (e) {}
    base = base.toLowerCase();
    for (var i = 0; i < mats.length; i++) {
      var m = mats[i];
      if (!m || !m.url) continue;
      var nm = String(m.name || '').split('/').pop().toLowerCase();
      var ext = nm.split('.').pop();
      // 网页素材（html/htm）；图片等不作为跳转目标
      if (ext !== 'html' && ext !== 'htm') continue;
      if (nm === base || nm.replace(/\.(html?)$/i, '') === base.replace(/\.(html?)$/i, '')) {
        return { url: m.url, name: String(m.name || '').split('/').pop() };
      }
    }
    return null;
  }

  /* 在预览 iframe 里打开本题的某个网页素材：父页 fetch 内容 → 换 srcdoc →
     重新 hook，这样素材页内部的相对链接/图片也走同一套映射，能继续一层层点开。
     同时把当前文件名显示在预览头部（#pvCurFile）。 */
  function quizOpenMaterialPage(target) {
    /* 2026-12-18：统一走 quizOpenFile —— 预览跳转时左边代码同步换成该网页文件，
       保证「代码」和右边渲染图内容一致；只读模式保持不可编辑。 */
    quizOpenFile(target, !!(S.quiz && S.quiz.view));
  }

  function hookPreview() {
    var d = pv.contentDocument;
    if (!d || d.__wbHooked) return;
    d.__wbHooked = true;
    d.addEventListener('click', function (e) {
      var a = e.target && e.target.closest ? e.target.closest('a') : null;
      if (!a) return;
      var href = a.getAttribute('href') || '';
      if (S.quiz) {
        /* 2026-12-19：在线网址（http/https）直接在浏览器新标签打开 */
        if (/^https?:\/\//i.test(href)) {
          e.preventDefault();
          window.open(href, '_blank', 'noopener');
          return;
        }
        /* 锚点 / js / mailto 等不当作文件，交给浏览器默认行为 */
        if (/^(#|javascript:|mailto:|tel:|data:)/i.test(href)) return;
        /* 本地相对文件（含 ./xxx.html、xxx.html）走本题素材映射 */
        e.preventDefault();
        var target = quizLinkTarget(href);
        if (target) { quizOpenMaterialPage(target); return; }
        toast('没有找到素材文件：' + (href || '（空链接）') + '（本题素材里没有这个网页文件）');
        return;
      }
      e.preventDefault();
      var _target = quizLinkTarget(href);
      if (_target) { quizOpenFile(_target, false); return; }
      toast('预览里点链接不会跳转，交上去以后由老师查看');
    }, true);
    d.addEventListener('submit', function (e) { e.preventDefault(); }, true);
  }

  function measure() {
    var d = pv.contentDocument;
    if (!d) return;
    var content = Math.max(d.documentElement.scrollHeight || 0,
                           d.body ? d.body.scrollHeight : 0);
    content = Math.max(360, Math.min(MAX_H, content + 2));
    /* 内容真实高度：导出 PNG 时按这个裁，不会把「撑满用的白底」也导进去 */
    S.contentHeight = content;

    /* 预览画布至少撑满内容区：短页面（比如一张名片）下面不再是大片点阵，
       白色画布与左边代码区一样高，两个面板看起来才是「一样大」。 */
    var availW = Math.max(240, stage.clientWidth - 32);
    /* 2026-12-19：测验模式预览宽度自适应容器 —— 学生写的内容按实际可视宽度排版，
       不再固定 900px 再缩放导致「页面小、右边一大片空白」。所见即所得，导出也按此宽度。 */
    if (S.quiz && S.quiz.pub && Math.abs(availW - S.width) > 2) S.width = Math.round(availW);
    var k = Math.min(1, availW / S.width);
    var availH = Math.max(240, stage.clientHeight - 32);
    var h = content;
    /* 2026-12-19：测验模式内容少时按真实高度显示，不强行撑满、不产生滚动条，
       减少学生「内容明明很少还要滚页面」的多余操作。普通设计页保持原行为。 */
    if (!(S.quiz && S.quiz.pub)) {
      if (k > 0) h = Math.max(h, Math.round(availH / k));
    }
    h = Math.min(MAX_H, h);
    S.height = h;

    pv.style.width = S.width + 'px';
    pv.style.height = h + 'px';
    canvas.style.width = S.width + 'px';
    canvas.style.height = h + 'px';
    fit();
  }

  /* 预览不是 1:1 铺满：按可视宽度等比缩放，导出时仍以设计宽度渲染，
     这样「看到什么」和「交上去的图」永远一致。 */
  function fit() {
    var avail = Math.max(240, stage.clientWidth - 32);
    /* 测验网页题：按真实网页字号渲染，不做 CSS 整体缩放。
       学生改 font-size / font-family / color 时看到的就是正常页面效果；
       导出 PNG 另按 PC 宽度重排（见 snapshot）。 */
    if (S.quiz && S.quiz.pub) {
      S.scale = 1;
      canvas.style.transform = 'none';
      holder.style.width = Math.round(S.width) + 'px';
      holder.style.height = Math.round(S.height) + 'px';
      var qsz = $('#pvSize');
      if (qsz) qsz.textContent = S.width + ' × ' + (S.contentHeight || S.height);
      return;
    }
    var k = Math.min(1, avail / S.width);
    S.scale = k;
    canvas.style.transform = 'scale(' + k + ')';
    holder.style.width = Math.round(S.width * k) + 'px';
    holder.style.height = Math.round(S.height * k) + 'px';
    var sz = $('#pvSize');
    if (sz) {
      /* 显示「导出尺寸」，不是撑满后的画布高度：短页面撑满只是为了视觉对齐，
         真正交上去 / 导出的图还是内容那一段（900 × 501 这种）。 */
      sz.textContent = S.width + ' × ' + (S.contentHeight || S.height) +
        (k < 0.999 ? '（' + Math.round(k * 100) + '%）' : '');
    }
  }

  /* ---------------- 代码显示模式（2.0.40） ----------------
     两种模式，切换即时生效、随草稿一起保存：
       hl    = 关键词高亮：<pre> 层负责上色，<textarea> 透明叠在上面负责输入；
       plain = 普通文本：直接显示 textarea 原生文字，复制粘贴最省心。
     切换只改 class，不重建 textarea —— 光标、滚动位置、撤销栈都保住。 */
  var HL = { html: $('#hlHtml'), css: $('#hlCss') };

  function escHtml(s) {
    return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }

  /** 一个标签 token → 带色 HTML（标签名绿、属性名橙、属性值蓝、尖括号灰） */
  function hlTagToken(tok) {
    var m = /^<(\/?)([a-zA-Z][\w:-]*)([\s\S]*?)(\/?)>$/.exec(tok);
    if (!m) return escHtml(tok);
    var out = '<span class="tk-pun">&lt;' + m[1] + '</span>' +
      '<span class="tk-tag">' + escHtml(m[2]) + '</span>';
    var attrs = m[3] || '';
    var are = /([^\s=\/>]+)(\s*=\s*)("[^"]*"|'[^']*'|[^\s>]+)?/g;
    var a, idx = 0;
    while ((a = are.exec(attrs))) {
      if (a.index > idx) out += escHtml(attrs.slice(idx, a.index));
      out += '<span class="tk-attr">' + escHtml(a[1]) + '</span>';
      if (a[2]) out += escHtml(a[2]);
      if (a[3]) out += '<span class="tk-val">' + escHtml(a[3]) + '</span>';
      idx = a.index + a[0].length;
    }
    if (idx < attrs.length) out += escHtml(attrs.slice(idx));
    out += '<span class="tk-pun">' + (m[4] ? '/' : '') + '&gt;</span>';
    return out;
  }

  function hlHtmlSrc(src) {
    src = String(src || '');
    var out = '', i = 0;
    var re = /<!--[\s\S]*?-->|<\/?[a-zA-Z][^>]*>/g;
    var m;
    while ((m = re.exec(src))) {
      if (m.index > i) out += escHtml(src.slice(i, m.index));
      if (m[0].slice(0, 4) === '<!--') out += '<span class="tk-com">' + escHtml(m[0]) + '</span>';
      else out += hlTagToken(m[0]);
      i = m.index + m[0].length;
    }
    out += escHtml(src.slice(i));
    return out;
  }

  /** CSS：注释 / @规则 / 选择器 / 属性名 / 属性值 分开上色（够初中用，不追完整语法） */
  function hlCssSrc(src) {
    src = String(src || '');
    var out = '', i = 0, depth = 0, guard = 0;
    function pun(s) { return '<span class="tk-pun">' + s + '</span>'; }
    while (i < src.length) {
      /* 兜底闸：任何未预见的边界都不该让整页卡死（写错一个字符就白屏，代价太大） */
      if (++guard > 200000) break;
      if (src.substr(i, 2) === '/*') {
        var e = src.indexOf('*/', i + 2);
        var end = e < 0 ? src.length : e + 2;
        out += '<span class="tk-com">' + escHtml(src.slice(i, end)) + '</span>';
        i = end;
        continue;
      }
      var ch = src[i];
      if (ch === '{') { depth++; out += pun('{'); i++; continue; }
      if (ch === '}') { depth = Math.max(0, depth - 1); out += pun('}'); i++; continue; }
      var j = i;
      if (depth === 0) {
        while (j < src.length && src[j] !== '{' && src[j] !== '}' && src[j] !== ';') {
          if (src.substr(j, 2) === '/*') break;
          j++;
        }
        var seg = src.slice(i, j);
        if (/^\s*@/.test(seg)) out += '<span class="tk-at">' + escHtml(seg) + '</span>';
        else if (seg.trim()) out += '<span class="tk-sel">' + escHtml(seg) + '</span>';
        else out += escHtml(seg);
      } else {
        while (j < src.length && src[j] !== ';' && src[j] !== '}'
               && src.substr(j, 2) !== '/*') j++;
        var dec = src.slice(i, j);
        var dm = /^(\s*)([-\w]+)(\s*:\s*)([\s\S]*)$/.exec(dec);
        if (dm) {
          out += escHtml(dm[1]) +
            '<span class="tk-attr">' + escHtml(dm[2]) + '</span>' +
            escHtml(dm[3]) +
            '<span class="tk-val">' + escHtml(dm[4]) + '</span>';
        } else {
          out += escHtml(dec);
        }
      }
      i = j;
      /* 分号必须在这里吃掉：否则 j 停在原地、i 不前进，高亮会卡成死循环
         （2.0.40 实测：设计器一打开整页无响应，就是因为这一行）。 */
      if (i < src.length && src[i] === ';') { out += pun(';'); i++; }
    }
    return out;
  }

  /* ---------------- 标签折叠（2026-12-23 / 2026-12-24） ----------------
     折叠只是「阅读视图」：折叠后只留下开始标签那一行，被折叠的子行和闭合标签
     全部隐藏（VSCode 风格），原文完整保存在 FOLD.full；
     一旦点进代码开始输入（beforeinput / keydown / focus），立刻还原全文再编辑，
     保证草稿、预览、提交拿到的永远是完整代码，绝不把隐藏行弄丢。 */
  var FOLD = {
    active: false, full: '', display: '', blocks: [], ranges: [],
    map: [], blockByDisp: {}
  };
  var FOLD_TAGS = /^(html|head|body|style|script|div|section|article|header|footer|nav|main|aside|table|thead|tbody|tr|ul|ol|li|form|p|h[1-6]|figure|figcaption|details|summary|fieldset)\b/i;
  var VOID_TAGS = /^(meta|link|img|br|hr|input|source|area|base|col|embed|param|track|wbr)\b/i;

  function foldBlocks(src) {
    var lines = String(src || '').split('\n'), stack = [], out = [];
    for (var i = 0; i < lines.length; i++) {
      var re = /<(\/?)([a-zA-Z][\w:-]*)([^>]*)>/g, m;
      while ((m = re.exec(lines[i]))) {
        var closing = m[1] === '/', tag = m[2].toLowerCase(), attrs = m[3];
        if (VOID_TAGS.test(tag) || attrs.slice(-1) === '/') continue;
        if (!closing) {
          stack.push({ tag: tag, line: i, label: '<' + tag + '>' });
        } else {
          for (var k = stack.length - 1; k >= 0; k--) {
            if (stack[k].tag === tag) {
              var op = stack[k];
              stack.length = k;
              if (i - op.line >= 2 && FOLD_TAGS.test(tag)) {
                out.push({ start: op.line, end: i, tag: tag,
                  label: op.label.length > 32 ? op.label.slice(0, 32) + '…' : op.label,
                  idx: out.length });
              }
              break;
            }
          }
        }
      }
    }
    return out;
  }

  function renderFoldGutter() {
    var g = $('#foldGutter'); if (!g) return;
    if (!FOLD.active) FOLD.blocks = foldBlocks(edHtml.value);
    var disp = String(edHtml.value || '').split('\n');
    var startByIdx = {};
    FOLD.blocks.forEach(function (b, idx) { startByIdx[b.start] = idx; });
    var html = '';
    for (var d = 0; d < disp.length; d++) {
      var bi = FOLD.active
        ? (FOLD.blockByDisp[d] != null ? FOLD.blockByDisp[d] : startByIdx[FOLD.map[d]])
        : startByIdx[d];
      var closed = FOLD.active && FOLD.ranges.indexOf(bi) >= 0;
      html += '<div class="fl' + (bi != null ? ' foldable' : '') + (closed ? ' folded' : '') + '"'
        + (bi != null ? ' data-fb="' + bi + '" title="' + (closed ? '展开此标签' : '折叠此标签') + '"' : '')
        + '>' + (d + 1) + '</div>';
    }
    g.innerHTML = html;
    g.scrollTop = edHtml.scrollTop;
    renderFoldMarks(disp, startByIdx);
  }

  /* 2026-12-24：折叠箭头贴在对应开始标签的 > 之后（不占行首缩进），点击即可折叠/展开 */
  function renderFoldMarks(disp, startByIdx) {
    var box = $('#foldMarksIn'); if (!box) return;
    var html = '', lineH = 23.625, padTop = 14, codeLeft = 68, chW = 8.1;
    FOLD.blocks.forEach(function (b, idx) {
      var d = -1;
      if (FOLD.active) {
        for (var k = 0; k < FOLD.map.length; k++) {
          if (FOLD.map[k] === b.start) { d = k; break; }
        }
        if (d < 0 && FOLD.blockByDisp) {
          Object.keys(FOLD.blockByDisp).forEach(function (dk) {
            if (Number(FOLD.blockByDisp[dk]) === idx) d = Number(dk);
          });
        }
      } else d = b.start;
      if (d < 0 || d >= disp.length) return;
      var line = disp[d] || '';
      var gt = line.indexOf('>');
      var col = gt < 0 ? 0 : gt + 1;
      var left = codeLeft + col * chW + 3;
      var closed = FOLD.active && FOLD.ranges.indexOf(idx) >= 0;
      html += '<button type="button" class="ds-fold-caret' + (closed ? ' closed' : '') + '"'
        + ' data-fb="' + idx + '" style="left:' + Math.round(left) + 'px;top:'
        + Math.round(padTop + d * lineH) + 'px"'
        + ' title="' + (closed ? '展开 ' : '折叠 ') + b.label + '">' + (closed ? '▶' : '▾') + '</button>';
    });
    box.innerHTML = html;
    box.style.height = Math.max(disp.length * lineH + padTop * 2, 40) + 'px';
    box.style.transform = 'translate(' + (-edHtml.scrollLeft) + 'px,' + (-edHtml.scrollTop) + 'px)';
  }

  function renderFoldView() {
    var lines = String(FOLD.full || '').split('\n'), hide = {};
    FOLD.ranges.forEach(function (idx) {
      var b = FOLD.blocks[idx]; if (!b) return;
      for (var l = b.start + 1; l <= b.end; l++) hide[l] = b;
    });
    var disp = [], map = [];
    for (var i = 0; i < lines.length; i++) {
      if (hide[i]) continue;
      disp.push(lines[i]); map.push(i);
    }
    FOLD.display = disp.join('\n');
    FOLD.map = map; FOLD.blockByDisp = {};
    edHtml.value = FOLD.display;
    paintHL();
    renderFoldGutter();
  }

  function expandFolds() {
    if (!FOLD.active) return;
    var st = edHtml.selectionStart, en = edHtml.selectionEnd;
    var disp = String(edHtml.value || '').split('\n');
    var fullLines = String(FOLD.full || '').split('\n');
    function origPos(pos) {
      var before = disp.join('\n').slice(0, pos).split('\n').length - 1;
      var origLine = Math.min(before, FOLD.map.length - 1);
      origLine = FOLD.map[Math.max(0, origLine)] || 0;
      var lineStart = disp.slice(0, before).join('\n').length + (before ? 1 : 0);
      var col = Math.max(0, pos - lineStart);
      var off = 0;
      for (var k = 0; k < origLine; k++) off += fullLines[k].length + 1;
      return Math.min(String(FOLD.full || '').length, off + col);
    }
    var ns = origPos(st), ne = origPos(en);
    FOLD.active = false; FOLD.ranges = []; FOLD.display = '';
    FOLD.map = []; FOLD.blockByDisp = {};
    edHtml.value = FOLD.full || '';
    try { edHtml.setSelectionRange(ns, Math.max(ns, ne)); } catch (e) {}
    FOLD.full = ''; FOLD.blocks = [];
    paintHL();
    renderFoldGutter();
  }

  function foldInit() {
    if (!FOLD.active) {
      FOLD.full = edHtml.value;
      FOLD.blocks = foldBlocks(FOLD.full);
      FOLD.active = true;
      FOLD.ranges = [];
    }
  }

  function toggleFold(idx) {
    foldInit();
    var p = FOLD.ranges.indexOf(idx);
    if (p >= 0) FOLD.ranges.splice(p, 1);
    else {
      var b = FOLD.blocks[idx]; if (!b) return;
      FOLD.ranges = FOLD.ranges.filter(function (o) {
        var ob = FOLD.blocks[o];
        return !(ob.start <= b.end && ob.end >= b.start);
      });
      FOLD.ranges.push(idx);
    }
    renderFoldView();
  }

  function foldAll() {
    foldInit();
    var chosen = [];
    FOLD.blocks.forEach(function (b, idx) {
      if (b.tag === 'html' || b.end - b.start < 2) return;
      if (chosen.some(function (o) {
        var ob = FOLD.blocks[o]; return ob.start <= b.end && ob.end >= b.start;
      })) return;
      chosen.push(idx);
    });
    FOLD.ranges = chosen;
    renderFoldView();
  }

  var foldGutterEl = $('#foldGutter');
  if (foldGutterEl) {
    foldGutterEl.addEventListener('click', function (e) {
      var el = e.target && e.target.closest ? e.target.closest('.fl.foldable') : null;
      if (!el) return;
      e.preventDefault(); e.stopPropagation();
      toggleFold(Number(el.getAttribute('data-fb')));
    });
  }
  var foldMarksEl = $('#foldMarks');
  if (foldMarksEl) {
    foldMarksEl.addEventListener('mousedown', function (e) {
      var el = e.target && e.target.closest ? e.target.closest('.ds-fold-caret') : null;
      if (!el) return;
      e.preventDefault(); e.stopPropagation();
      toggleFold(Number(el.getAttribute('data-fb')));
    });
  }
  edHtml.addEventListener('scroll', function () {
    var g = $('#foldGutter'); if (g) g.scrollTop = edHtml.scrollTop;
    var box = $('#foldMarksIn');
    if (box) box.style.transform = 'translate(' + (-edHtml.scrollLeft) + 'px,' + (-edHtml.scrollTop) + 'px)';
  });
  ['beforeinput', 'keydown', 'focus'].forEach(function (ev) {
    edHtml.addEventListener(ev, expandFolds);
  });
  var btnFold = $('#btnFold'), btnUnfold = $('#btnUnfold');
  if (btnFold) btnFold.onclick = foldAll;
  if (btnUnfold) btnUnfold.onclick = expandFolds;

  function paintHL() {
    /* 换模板 / 载入草稿等外部赋值会让折叠视图失效，自动还原状态 */
    if (FOLD.active && FOLD.display !== edHtml.value) {
      FOLD.active = false; FOLD.ranges = []; FOLD.full = '';
      FOLD.display = ''; FOLD.map = []; FOLD.blockByDisp = {};
      renderFoldGutter();
    }
    /* CSS 页签的对照区：HTML 用 HTML 语法上色，放在 CSS 上方做对照（2.0.41）。
       这一段放在模式判断之前 —— 普通文本模式下也要有内容，否则对照区是空白。 */
    var cmp = $('#cmpHtml');
    if (cmp) cmp.innerHTML = hlHtmlSrc(edHtml.value);
    renderFoldGutter();
    if (S.mode !== 'hl') return;
    var panes = [[edHtml, HL.html], [edCss, HL.css]];
    panes.forEach(function (p) {
      var ta = p[0], pre = p[1];
      if (!ta || !pre) return;
      var top = ta.scrollTop, left = ta.scrollLeft;
      pre.innerHTML = (ta === edHtml) ? hlHtmlSrc(ta.value) : hlCssSrc(ta.value);
      pre.scrollTop = top;
      pre.scrollLeft = left;
    });
  }

  function applyMode(mode, markDirty) {
    S.mode = (String(mode) === 'plain') ? 'plain' : 'hl';
    var code = document.querySelector('.ds-code');
    if (code) code.classList.toggle('plain', S.mode === 'plain');
    var btn = $('#btnMode');
    if (btn) {
      btn.setAttribute('aria-pressed', S.mode === 'hl' ? 'true' : 'false');
      btn.title = S.mode === 'hl'
        ? '当前：关键词高亮（点一下切成普通文本）'
        : '当前：普通文本（点一下切成关键词高亮）';
    }
    var tx = $('#modeTxt');
    if (tx) tx.textContent = S.mode === 'hl' ? '关键词高亮' : '普通文本';
    paintHL();
    if (markDirty) setDirty(true);
  }

  function bindScrollSync(ta, pre) {
    if (!ta || !pre) return;
    ta.addEventListener('scroll', function () {
      pre.scrollTop = ta.scrollTop;
      pre.scrollLeft = ta.scrollLeft;
    });
  }

  /* ---------------- 左右分栏（2.0.40） ----------------
     拖动 .ds-split 实时分配代码区 / 预览区宽度：
       · 用 flex-grow 比例（--gl / --gr），不是写死 px —— 分隔条那 9px 自动扣掉，
         窗口 resize 后比例保持不变（拖动结果不会因为换窗口尺寸而跑掉）；
       · 每侧最小 280px，容器太窄时锁各半、不允许拖；拖到极限就停住；
       · 拖动中 rAF 节流调 measure()，预览缩放和画布高度实时跟着新宽度走；
       · 松手写 localStorage，下次打开还是这个比例；双击恢复各半，方向键微调。 */
  var SPLIT_KEY = 'wb-design-split';
  var SPLIT_MIN = 280;                    // 每侧最小可用宽度
  var SP = { on: false, w: 0, x0: 0, r0: 0.5, raf: 0 };

  function splitBody() { return document.querySelector('.ds-body'); }

  /** 把比例夹在「两边都不小于 SPLIT_MIN」的范围内；容器太窄就锁 0.5。
      注意要扣掉分隔条自己那 9px，否则两栏实际宽度会比 280 少 3~4px。 */
  function clampRatio(r, w) {
    if (!w) return 0.5;
    var inner = Math.max(1, w - 9);
    var minR = SPLIT_MIN / inner;
    if (minR > 0.5) return 0.5;
    return Math.max(minR, Math.min(1 - minR, r));
  }

  function setSplitRatio(r, live) {
    var body = splitBody();
    if (!body) return;
    r = Math.max(0.15, Math.min(0.85, r));
    S.split = r;
    body.style.setProperty('--gl', String(r));
    body.style.setProperty('--gr', String(1 - r));
    if (!live) return;
    if (SP.raf) return;
    SP.raf = requestAnimationFrame(function () {
      SP.raf = 0;
      measure();          // 预览缩放 / 画布高度跟着新宽度重算
    });
  }

  function saveSplit() {
    try { localStorage.setItem(SPLIT_KEY, String(Math.round(S.split * 1000) / 1000)); } catch (e) {}
  }

  function loadSplit() {
    var r = 0.5;
    try {
      var v = parseFloat(localStorage.getItem(SPLIT_KEY) || '');
      if (isFinite(v) && v >= 0.15 && v <= 0.85) r = v;
    } catch (e) {}
    setSplitRatio(r, false);
  }

  function bindSplit() {
    var sp = $('#split');
    var body = splitBody();
    if (!sp || !body) return;

    sp.addEventListener('pointerdown', function (e) {
      if (window.innerWidth <= 760) return;               // 窄屏是上下排，不拖
      var rect = body.getBoundingClientRect();
      if (rect.width < SPLIT_MIN * 2 + 9) return;         // 放不下两侧最小宽度
      SP.on = true;
      SP.w = rect.width;
      SP.x0 = e.clientX;
      SP.r0 = S.split;
      try { sp.setPointerCapture(e.pointerId); } catch (err) {}
      sp.classList.add('dragging');
      document.body.classList.add('ds-resizing');
      e.preventDefault();
    });

    sp.addEventListener('pointermove', function (e) {
      if (!SP.on) return;
      var r = SP.r0 + (e.clientX - SP.x0) / SP.w;
      setSplitRatio(clampRatio(r, SP.w), true);
    });

    function endDrag(e) {
      if (!SP.on) return;
      SP.on = false;
      sp.classList.remove('dragging');
      document.body.classList.remove('ds-resizing');
      try { sp.releasePointerCapture(e.pointerId); } catch (err) {}
      saveSplit();
      measure();
    }
    sp.addEventListener('pointerup', endDrag);
    sp.addEventListener('pointercancel', endDrag);

    sp.addEventListener('dblclick', function () {
      var rect = body.getBoundingClientRect();
      setSplitRatio(clampRatio(0.5, rect.width), true);
      saveSplit();
    });

    /* 键盘也能调：左右方向键 2%，Home 回到各半（拖拽条可聚焦） */
    sp.addEventListener('keydown', function (e) {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight' && e.key !== 'Home') return;
      e.preventDefault();
      var rect = body.getBoundingClientRect();
      var r = S.split;
      if (e.key === 'ArrowLeft') r -= 0.02;
      else if (e.key === 'ArrowRight') r += 0.02;
      else r = 0.5;
      setSplitRatio(clampRatio(r, rect.width), true);
      saveSplit();
    });
  }

  /* ---------------- 滚动同步（2.0.40） ----------------
     代码区 ↔ 预览区双向跟随。两个窗口的滚动来源必须分开，否则 A→B→A 会打架：

       · 用户触发 —— 滚轮 / 拖滚动条 / 键盘翻页，产生真实 scroll 事件；
       · 程序触发 —— syncCodeToPreview 给 stage 赋 scrollTop、
                     syncPreviewToCode 给 textarea 赋 scrollTop，
                     以及高亮层 pre 跟随 textarea（bindScrollSync）。
     区分办法：赋值前记下「时间 + 目标值」；事件到达时若「刚刚（150ms 内）
     且当前位置正是当时设的值」，就判定是自己的回声，跳过。

     位置映射：不按像素一一对应 —— 一行 HTML 可能渲染出几百像素高，
     硬对必然错位。这里把两边各自的「可滚动范围」归一化到 0~1 再换算，
     保证滚到顶 / 滚到底严格对齐、中间平滑跟随，也天然消化了两端
     行高（17.5px 一行的代码）与渲染高度（页面上百像素的区块）的差异。 */
  var SS = {
    /* 程序最后一次给某个容器设的目标值：{v, at}。
       用户一有真实操作（滚轮 / 按滚动条 / 键盘）就立刻清空，
       所以「是不是自己的回声」不靠猜时间窗，而是「值还是不是我刚设的那个」。 */
    prog: { code: { v: 0, at: 0 }, prev: { v: 0, at: 0 } },
    raf: { code: 0, prev: 0 }
  };
  var SS_ECHO_MS = 1500;         // 兜底：程序赋值超过这个时间就不再当回声

  function scrollMax(el) {
    return Math.max(0, (el.scrollHeight || 0) - (el.clientHeight || 0));
  }
  function ratioTo(srcTop, srcMax, dstMax) {
    if (srcMax <= 0 || dstMax <= 0) return 0;
    var r = Math.max(0, Math.min(1, srcTop / srcMax));
    return Math.round(r * dstMax);
  }
  function activeTa() { return S.tab === 'css' ? edCss : edHtml; }

  /* 程序触发：赋值并记下目标值（赋完读一次，拿到浏览器 clamp 后的真实值） */
  function markProg(key, el, v) {
    el.scrollTop = v;
    SS.prog[key] = { v: el.scrollTop, at: Date.now() };
  }
  /* 用户操作：清掉回声标记，之后的 scroll 一定是真实交互 */
  function clearProg(key) {
    SS.prog[key] = { v: 0, at: 0 };
  }
  function isEcho(key, cur) {
    var p = SS.prog[key];
    return !!p.at && (Date.now() - p.at) < SS_ECHO_MS && Math.abs(cur - p.v) <= 2;
  }

  /* 程序触发：代码 → 预览 */
  function syncCodeToPreview() {
    var ta = activeTa();
    var a = scrollMax(ta), b = scrollMax(stage);
    if (!a || !b) return;
    var y = ratioTo(ta.scrollTop, a, b);
    if (Math.abs(stage.scrollTop - y) < 1) return;
    markProg('prev', stage, y);
  }

  /* 程序触发：预览 → 代码（高亮层随后由 bindScrollSync 自己跟上） */
  function syncPreviewToCode() {
    var ta = activeTa();
    var a = scrollMax(ta), b = scrollMax(stage);
    if (!a || !b) return;
    var y = ratioTo(stage.scrollTop, b, a);
    if (Math.abs(ta.scrollTop - y) < 1) return;
    markProg('code', ta, y);
  }

  /* ---------------- 点代码标签 → 预览定位高亮（2026-12-18） ----------------
     需求：预览独立滚动后，学生点左边某个 HTML 标签，右边短暂高亮它的渲染位置，
     方便对照「这段代码画的是哪块」。做法：
       · textarea 点击取光标偏移 edHtml.selectionStart，向前找到最近的 '<tag'；
       · 数出这是源码里第几个同名标签（忽略注释/闭合标签）；
       · 预览 iframe 里 querySelectorAll(tag) 取对应序号的元素，加临时 class 高亮；
       · 把预览 stage 滚到该元素（只动预览，不动代码），1.6s 后自动去掉高亮。
     不依赖 allow-scripts：高亮由父页写 iframe 的 DOM，sandbox 只给 same-origin。 */
  function tagAtCursor(src, pos) {
    src = String(src || '');
    var re = /<!--[\s\S]*?-->|<\/?([a-zA-Z][\w-]*)[^>]*>/g, m, last = null;
    while ((m = re.exec(src))) {
      if (m.index > pos) break;
      if (String(m[0]).slice(0, 4) === '<!--') continue;   // 注释不算
      if (String(m[0]).charAt(1) === '/') continue;        // 闭合标签不算
      last = { tag: (m[1] || '').toLowerCase(), index: m.index };
    }
    if (!last) return null;
    // 这是源码里第几个同名开标签（决定取预览 DOM 里的第几个）
    var nth = 0, re2 = new RegExp('<' + last.tag + '(?=[\\s>/])', 'gi'), mm;
    while ((mm = re2.exec(src.slice(0, last.index)))) nth++;
    return { tag: last.tag, nth: nth };
  }
  function ensureHlStyle(d) {
    if (!d || d.getElementById('__wbLocateStyle')) return;
    var st = d.createElement('style');
    st.id = '__wbLocateStyle';
    st.textContent = '.wb-locate{outline:3px solid #e5484d !important;'
      + 'outline-offset:2px;box-shadow:0 0 0 9999px rgba(20,20,20,.06) !important;'
      + 'border-radius:4px;transition:outline-color .25s,box-shadow .25s}';
    (d.head || d.documentElement).appendChild(st);
  }
  function locateTagInPreview(ta) {
    if (ta !== edHtml) return;                 // CSS 区不定位（标签都在 HTML 里）
    var src = String(edHtml.value || '');
    var pos = (typeof edHtml.selectionStart === 'number') ? edHtml.selectionStart : 0;
    var info = tagAtCursor(src, pos);
    if (!info || !info.tag) return;
    /* 2026-12-18：点 <title> 标签 → 高亮预览顶部的标题 / 地址栏（对应渲染区域） */
    if (info.tag === 'title') {
      ['pvTitle', 'pvAddr', 'pvUrl'].forEach(function (id) {
        var el = document.getElementById(id);
        if (!el) return;
        el.classList.add('hl');
        setTimeout(function () { el.classList.remove('hl'); }, 1600);
      });
      return;
    }
    /* 文档骨架标签高亮没意义，跳过 */
    if (/^(html|head|body|meta|style|link|script|br|hr|img|input)$/.test(info.tag)) return;
    var d = pv.contentDocument;
    if (!d) return;
    var nodes = d.querySelectorAll(info.tag);
    if (!nodes.length) return;
    var el = nodes[Math.min(info.nth, nodes.length - 1)];
    if (!el) return;
    ensureHlStyle(d);
    var cleared = d.querySelectorAll('.wb-locate');
    Array.prototype.forEach.call(cleared, function (x) { x.classList.remove('wb-locate'); });
    el.classList.add('wb-locate');
    /* 只把预览滚到元素中心，不动左侧代码（预览本就独立滚动） */
    try {
      var top = el.getBoundingClientRect().top + (d.defaultView ? d.defaultView.pageYOffset : 0);
      var k = S.scale || 1;
      var target = Math.max(0, top * k - stage.clientHeight / 2 + el.offsetHeight * k / 2);
      stage.scrollTop = target;
    } catch (e) {}
    setTimeout(function () {
      try { el.classList.remove('wb-locate'); } catch (e) {}
    }, 1600);
  }

  function bindPreviewSync() {
    [edHtml, edCss].forEach(function (ta) {
      /* 用户操作：滚轮 / 拖滚动条 / 键盘翻页 —— 先清标记，避免被当成回声 */
      ta.addEventListener('wheel', function () { clearProg('code'); }, { passive: true });
      ta.addEventListener('pointerdown', function () { clearProg('code'); }, { passive: true });
      ta.addEventListener('keydown', function () { clearProg('code'); }, { passive: true });
      ta.addEventListener('scroll', function () {
        if (SS.raf.code) return;
        SS.raf.code = requestAnimationFrame(function () {
          SS.raf.code = 0;
          if (ta !== activeTa()) return;                 // 隐藏的那个页签不参与
          if (isEcho('code', ta.scrollTop)) return;      // 程序触发的回声
          /* 2026-12-18：预览改为独立滚动，代码上下滚不再带动预览，
             避免「代码滑到底、预览也跟着滚到空白」。需要定位时点代码标签。 */
        });
      });
    });

    /* 2026-12-18：点 HTML 代码标签 → 预览定位高亮 */
    edHtml.addEventListener('click', function () { locateTagInPreview(edHtml); });
    /* 键盘移动光标到标签时也定位（方向键 / 点击后光标变化），节流由 rAF 兜底 */
    edHtml.addEventListener('keyup', function (e) {
      if (/^(Arrow|Home|End|Page)/.test(e.key)) locateTagInPreview(edHtml);
    });
    /* 2026-12-18：点标题 / 地址栏 → 光标定位到代码里的 <title>，反向对照 */
    function gotoTitleTag() {
      var i = edHtml.value.search(/<title[^>]*>/i);
      if (i < 0) { toast('代码里还没有 <title> 标签', 'err'); return; }
      edHtml.focus();
      edHtml.selectionStart = edHtml.selectionEnd = i + '<title>'.length;
      paintHL(); locateTagInPreview(edHtml);
    }
    ['#pvTitle', '#pvAddr'].forEach(function (sel) {
      var el = $(sel); if (el) el.onclick = gotoTitleTag;
    });

    stage.addEventListener('wheel', function () { clearProg('prev'); }, { passive: true });
    stage.addEventListener('pointerdown', function () { clearProg('prev'); }, { passive: true });
    stage.addEventListener('keydown', function () { clearProg('prev'); }, { passive: true });
    stage.addEventListener('scroll', function () {
      if (SS.raf.prev) return;
      SS.raf.prev = requestAnimationFrame(function () {
        SS.raf.prev = 0;
        if (isEcho('prev', stage.scrollTop)) return;
        /* 2026-12-18：预览独立滚动，不再反向带动代码。 */
      });
    });
  }

  /* ---------------- 编辑器 ---------------- */
  function paintCount() {
    var n = (edHtml.value.length + edCss.value.length);
    var el = $('#stChars');
    if (el) el.textContent = '· ' + n + ' 字';
  }
  function setDirty(v) {
    S.dirty = !!v;
    var el = $('#stSaved');
    if (!el) return;
    if (S.dirty) { el.textContent = '有改动未保存'; el.style.color = 'var(--warn)'; }
    else {
      el.textContent = S.lastSavedAt ? ('已保存 ' + fmtTime(S.lastSavedAt)) : '未保存';
      el.style.color = '';
    }
  }
  function fmtTime(ts) {
    var d = new Date((Number(ts) || 0) * 1000);
    if (!ts) return '';
    return ('0' + (d.getMonth() + 1)).slice(-2) + '-' + ('0' + d.getDate()).slice(-2) +
      ' ' + ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
  }

  var previewTimer = null;
  function schedulePreview() {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(function () { renderPreview(); }, 320);
  }

  function bindEditors() {
    [edHtml, edCss].forEach(function (ta) {
      ta.addEventListener('input', function () {
        setDirty(true);
        paintCount();
        paintHL();
        schedulePreview();
      });
      /* Tab 键插入四个空格（标准 4 字符缩进），而不是把焦点移走 */
      ta.addEventListener('keydown', function (e) {
        if (e.key === 'Tab') {
          e.preventDefault();
          var st = ta.selectionStart, en = ta.selectionEnd;
          var v = ta.value;
          ta.value = v.slice(0, st) + '    ' + v.slice(en);
          ta.selectionStart = ta.selectionEnd = st + 4;
          setDirty(true); paintCount(); paintHL(); schedulePreview();
        }
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
          e.preventDefault(); saveDraft(true);
        }
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
          e.preventDefault();
          (S.practice ? exportPng() : submitWork());
        }
      });
    });
    bindScrollSync(edHtml, HL.html);
    bindScrollSync(edCss, HL.css);

    $$('.ds-tabs button[data-tab]').forEach(function (b) {
      b.onclick = function () {
        S.tab = b.getAttribute('data-tab');
        $$('.ds-tabs button[data-tab]').forEach(function (x) {
          x.classList.toggle('on', x === b);
        });
        /* HTML / CSS 仍是两个页签，切换时切 pane 显隐（原布局不变） */
        $$('.code-pane').forEach(function (p) {
          p.hidden = p.getAttribute('data-pane') !== S.tab;
        });
        var HINT = { html: '整个网页的代码（样式只有占位，规则写在 CSS 页签）',
                     css: '这里只写样式规则，页面用到的标签见顶部注释' };
        $('#tabHint').textContent = HINT[S.tab] || '';
        (S.tab === 'html' ? edHtml : edCss).focus();
        paintHL();
        /* 换页签后预览也跟到这一份代码的阅读位置（用户点页签 = 用户触发） */
        syncCodeToPreview();
      };
    });

    var mb = $('#btnMode');
    if (mb) {
      mb.onclick = function () {
        applyMode(S.mode === 'hl' ? 'plain' : 'hl', true);
        toast(S.mode === 'hl' ? '已切换：关键词高亮' : '已切换：普通文本显示');
      };
    }

    $$('#devSeg button').forEach(function (b) {
      b.onclick = function () {
        S.width = Number(b.getAttribute('data-w')) || 900;
        paintDevSeg();
        measure();
        setDirty(true);
      };
    });

    $('#btnRefresh').onclick = function () { renderPreview().then(function () { toast('已刷新预览'); }); };
  }

  /** 设备宽度按钮的高亮状态：从草稿恢复宽度时也要对得上 */
  function paintDevSeg() {
    $$('#devSeg button').forEach(function (x) {
      x.classList.toggle('on', Number(x.getAttribute('data-w')) === S.width);
    });
  }

  /* ---------------- 模板 ---------------- */
  function applyTemplate(k) {
    if (!TPL[k]) return;
    edHtml.value = TPL[k].raw ? '' : docOf(TPL[k].html, TPL[k].css);
    edCss.value = '';   // 样式已经写进 HTML 的 <style> 里，隐藏框不参与
    edCss.value = TPL[k].css;
    edHtml.scrollTop = 0; edCss.scrollTop = 0;
    setDirty(true);
    paintCount();
    /* 2.0.41 修复：高亮模式下可见的是 <pre> 层（textarea 文字透明），
       填完值不重绘高亮层，学生看到的就是「模板选了但左边没变」。
       这一步以前漏了，现在补上。 */
    paintHL();
    renderPreview();
    toast('已载入模板：' + TPL[k].name, 'ok');
  }
  function fillTemplates() {
    var sel = $('#tplSel');
    sel.innerHTML = '<option value="">选择模板…</option>' +
      Object.keys(TPL).map(function (k) {
        return '<option value="' + k + '">' + esc(TPL[k].name) + '</option>';
      }).join('');
    sel.onchange = function () {
      var k = sel.value;
      sel.value = '';
      if (!k || !TPL[k]) return;
      var has = (edHtml.value.trim() || edCss.value.trim());
      if (!has) { applyTemplate(k); return; }
      /* 会覆盖现有代码 → 走工作台统一样式的确认弹窗（不再用浏览器原生 confirm） */
      var msg = '换成「' + TPL[k].name + '」会覆盖左边现在的代码。\n建议先点「保存草稿」，再换模板。';
      if (window.WBUI && WBUI.confirm) {
        WBUI.confirm({ title: '换模板会覆盖当前代码', message: msg, tone: 'warn',
                       confirmText: '换模板', cancelText: '再想想' })
          .then(function (ok) { if (ok) applyTemplate(k); });
      } else if (window.confirm(msg)) {
        applyTemplate(k);
      }
    };
  }

  /* ---------------- 知识库 ---------------- */
  var kbState = { cat: 'all', q: '' };
  function kbRender() {
    var kb = window.DESIGN_KB || { cats: [], items: [] };
    var cats = $('#kbCats');
    if (cats && !cats.childElementCount) {
      cats.innerHTML = kb.cats.map(function (c) {
        return '<button type="button" data-cat="' + c[0] + '"' +
          (c[0] === 'all' ? ' class="on"' : '') + '>' + esc(c[1]) + '</button>';
      }).join('');
      cats.onclick = function (e) {
        var b = e.target.closest('button[data-cat]');
        if (!b) return;
        kbState.cat = b.getAttribute('data-cat');
        $$('#kbCats button').forEach(function (x) { x.classList.toggle('on', x === b); });
        paintKbList();
      };
    }
    paintKbList();
  }
  function paintKbList() {
    var kb = window.DESIGN_KB || { items: [] };
    var q = kbState.q.trim().toLowerCase();
    var list = kb.items.filter(function (it) {
      if (kbState.cat !== 'all' && it.cat !== kbState.cat) return false;
      if (!q) return true;
      return (it.t + ' ' + it.d + ' ' + it.code).toLowerCase().indexOf(q) >= 0;
    });
    var box = $('#kbList');
    if (!list.length) {
      box.innerHTML = '<div class="kb-empty">没有找到「' + esc(kbState.q) + '」，换个关键词试试<br>（比如 flex、圆角、渐变、表格）</div>';
      return;
    }
    box.innerHTML = list.map(function (it, i) {
      return '<details class="kb-item">' +
        '<summary><b>' + esc(it.t) + '</b><span class="lg">' + esc(it.lang) + '</span></summary>' +
        '<div class="desc">' + esc(it.d) + '</div>' +
        '<pre>' + esc(it.code) + '</pre>' +
        '<div class="row"><button class="btn sm primary" data-ins="' + i + '">↳ 插入到代码</button></div>' +
        '</details>';
    }).join('');
    box.onclick = function (e) {
      var b = e.target.closest('button[data-ins]');
      if (!b) return;
      var it = list[Number(b.getAttribute('data-ins'))];
      if (it) insertCode(it);
    };
  }
  function insertCode(it) {
    var isCss = it.lang === 'css';
    var ta = isCss ? edCss : edHtml;
    if (isCss) {
      // 在 CSS 区插入时自动切过去，学生能看到插到哪儿了
      var b = $('.ds-tabs button[data-tab="css"]');
      if (b) b.click();
    } else {
      var b2 = $('.ds-tabs button[data-tab="html"]');
      if (b2) b2.click();
    }
    var st = ta.selectionStart, en = ta.selectionEnd;
    var v = ta.value;
    var pre = (st > 0 && v[st - 1] !== '\n') ? '\n' : '';
    var post = (en < v.length && v[en] !== '\n') ? '\n' : '';
    ta.value = v.slice(0, st) + pre + it.code + post + v.slice(en);
    ta.selectionStart = ta.selectionEnd = st + pre.length + it.code.length;
    setDirty(true); paintCount(); renderPreview();
    toast('已插入：' + it.t);
  }
  function bindKb() {
    var panel = $('#kbPanel');
    function open(v) {
      panel.classList.toggle('open', v);
      panel.setAttribute('aria-hidden', v ? 'false' : 'true');
    }
    $('#btnKb').onclick = function () {
      open(!panel.classList.contains('open'));
      if (panel.classList.contains('open')) closeImgPanel();   // 两个抽屉互斥
    };
    $('#kbClose').onclick = function () { open(false); };
    $('#kbSearch').addEventListener('input', function () {
      kbState.q = this.value || '';
      paintKbList();
    });
  }

  /* ---------------- 图片素材（2.0.41） ----------------
     链路：教师端「资料」上传图片 → 下发给本班 → 学生端「资料」页看到
     → 点「加到网页」记进 localStorage → 这里列出并一键插进代码。
     地址统一 /cw/<文件id> 闸门（同源 + 学生会话），导出 PNG 时能内联成 dataURL，
     所以不依赖外网，机房断网也照样出图。 */
  var ASSET_KEY = 'wb-design-assets';
  /* 移除列表（2.0.41）：删素材只影响「我的素材库」，不动物理文件，
     所以用这个键记住「哪些不想再看到」。两端同一套规则。 */
  var ASSET_HIDE = 'wb-design-assets-off';

  function assetHidden() {
    try {
      var m = JSON.parse(localStorage.getItem(ASSET_HIDE) || '{}');
      return (m && typeof m === 'object') ? m : {};
    } catch (e) { return {}; }
  }
  /** 移除一张素材：先从「我加的」删掉，再记进隐藏表。
      返回 true 表示已生效；写不进去（隐私模式）返回 false 让上层提示。 */
  function removeAsset(a) {
    if (!a) return false;
    try {
      var list = assetPicked().filter(function (x) { return String(x.id) !== String(a.id); });
      localStorage.setItem(ASSET_KEY, JSON.stringify(list));
      var m = assetHidden();
      m[String(a.id)] = 1;
      localStorage.setItem(ASSET_HIDE, JSON.stringify(m));
      return true;
    } catch (e) {
      return false;
    }
  }
  /** 删除前确认：走工作台统一弹窗，两端文案一致 */
  function askRemoveAsset(a) {
    var name = (a && a.title) || '素材';
    var msg = '把「' + name + '」从素材里移除？\n\n'
      + '只从这个素材列表移除，不会删除老师资料里的原文件，随时可以从「＋ 从资料中添加文件」再加回来。';
    var doIt = function () {
      if (!removeAsset(a)) {
        toast('移除失败：浏览器不允许写本地存储（可能是隐私模式）', 'err');
        return;
      }
      S.assets = null;
      loadAssets(true).then(function () {
        paintAssetCats();
        paintAssets();
      });
      toast('已移除：' + name, 'ok');
    };
    if (window.WBUI && WBUI.confirm) {
      WBUI.confirm({ title: '移除素材', message: msg, tone: 'warn',
                     confirmText: '移除', cancelText: '取消' })
        .then(function (ok) { if (ok) doIt(); });
    } else if (window.confirm(msg)) {
      doIt();
    }
  }

  /** 学生在「资料」页点过「加到网页」的图片（只用于分组，不影响能否插入） */
  function assetPicked() {
    try {
      var a = JSON.parse(localStorage.getItem(ASSET_KEY) || '[]');
      return Array.isArray(a) ? a : [];
    } catch (e) { return []; }
  }
  window.wbAssetPick = function (id, title, url) {
    var list = assetPicked();
    if (!list.some(function (x) { return String(x.id) === String(id); })) {
      list.unshift({ id: String(id), title: title || '', url: url || '', at: Date.now() });
      try {
        localStorage.setItem(ASSET_KEY, JSON.stringify(list.slice(0, 80)));
        /* 之前移除过的，重新添加时要把「隐藏」标记摘掉，否则加了也看不见 */
        var off = assetHidden();
        if (off[String(id)]) {
          delete off[String(id)];
          localStorage.setItem(ASSET_HIDE, JSON.stringify(off));
        }
      } catch (e) {}
    }
    S.assets = null;
    return true;
  };

  function loadAssets(force) {
    if (S.assets && !force) return Promise.resolve(S.assets);
    return api('/api/v2/design/assets').then(function (j) {
      if (j && j.ok) { S.assets = j.assets || []; return S.assets; }
      S.assets = [];
      return [];
    }).catch(function () { S.assets = []; return []; });
  }

  function assetCats() {
    var rows = S.assets || [];
    var picked = assetPicked();
    var cats = [{ k: 'all', n: '全部 ' + rows.length }];
    if (picked.length) cats.push({ k: 'mine', n: '我加的 ' + picked.length });
    var seen = {};
    rows.forEach(function (a) {
      var c = String(a.course || '').trim();
      if (!c || seen[c]) return;
      seen[c] = 1;
      cats.push({ k: 'c:' + c, n: c });
    });
    return cats;
  }

  function paintAssetCats() {
    var box = $('#imgCats');
    if (!box) return;
    box.innerHTML = assetCats().map(function (c) {
      return '<button type="button" data-acat="' + esc(c.k) + '"' +
        (S.assetCat === c.k ? ' class="on"' : '') + '>' + esc(c.n) + '</button>';
    }).join('');
  }

  function paintAssets() {
    var box = $('#imgList');
    if (!box) return;
    /* 多视图（2.0.41）：网格 / 列表共用同一份 DOM，只切一个 class */
    box.classList.toggle('list', S.assetView === 'list');
    var rows = S.assets;
    if (!rows) {
      box.innerHTML = '<div class="kb-empty" style="grid-column:1/-1">正在读取素材…</div>';
      return;
    }
    var picked = assetPicked();
    /* 兜底：服务端一条都没给（老师还没下发，或接口在老版本上不存在）时，
       把学生自己在资料页点过「加到网页」的那几个列出来 —— 加过却看不到最让人困惑。 */
    if (!rows.length && picked.length) {
      rows = picked.map(function (x) {
        return { id: x.id, title: x.title || '素材', url: x.url || '', course: '' };
      });
    }
    var pickedIds = {};
    picked.forEach(function (x) { pickedIds[String(x.id)] = 1; });
    var q = String(S.assetQ || '').trim().toLowerCase();
    var list = rows.filter(function (a) {
      if (S.assetCat === 'mine' && !pickedIds[String(a.id)]) return false;
      if (S.assetCat.indexOf('c:') === 0 &&
          String(a.course || '').trim() !== S.assetCat.slice(2)) return false;
      if (q && String(a.title || '').toLowerCase().indexOf(q) < 0) return false;
      return true;
    });
    /* 「我加的」排前面：学生刚在资料页点过的，一眼就能找到 */
    list.sort(function (a, b) {
      var pa = pickedIds[String(a.id)] ? 0 : 1, pb = pickedIds[String(b.id)] ? 0 : 1;
      if (pa !== pb) return pa - pb;
      return String(a.title || '').localeCompare(String(b.title || ''));
    });
    /* 移除过的先剔掉（2.0.41）：删除只影响这个列表，原文件还在资料里 */
    var off = assetHidden();
    list = list.filter(function (a) { return !off[String(a.id)]; });
    if (!list.length) {
      /* 教师练习看的是「课件库全部素材」，学生看的是「老师下发的素材」——
         两种情况空态说法不一样，别都写「老师还没下发」（教师端会说错话）。 */
      var isTeacher = !!(S.practice || S.role === 'teacher');
      box.innerHTML = '<div class="kb-empty" style="grid-column:1/-1">' +
        (q ? '没找到这个名字的素材'
           : (rows.length ? '这个分类下还没有素材'
                          : (isTeacher
                             ? '课件库里还没有素材。<br>先去「资料」上传文件，这里就能直接选用。'
                             : (picked.length
                                ? '这里显示的是你加到网页的 ' + picked.length + ' 个素材；老师下发新素材后会一起出现在「全部」里。'
                                : '老师还没下发素材。<br>等老师在「资料」里推送后，这里就有了')))) +
        '</div>';
      return;
    }
    var KN = { html:'网页', image:'图片', audio:'音频', video:'视频',
      css:'样式', script:'脚本', pdf:'PDF', text:'文本', file:'文件' };
    var KI = { html:'HTML', image:'IMG', audio:'AUD', video:'VID',
      css:'CSS', script:'JS', pdf:'PDF', text:'TXT', file:'FILE' };
    box.innerHTML = list.map(function (a, i) {
      var isNew = pickedIds[String(a.id)];
      var kind = quizMatKind(a);
      var thumb = kind === 'image'
        ? '<img class="th" src="' + esc(a.url) + '" alt="' + esc(a.title || '') + '" loading="lazy"' +
          ' onerror="this.classList.add(\'bad\');this.removeAttribute(\'src\')">'
        : '<span class="asset-ic"><b>' + (KI[kind] || 'FILE') + '</b><small>' + (KN[kind] || '文件') + '</small></span>';
      return '<div class="img-card" data-aidx="' + i + '" title="' + esc(a.title || '') + '">' +
        '<div class="bd">' + thumb +
          (isNew ? '<span class="tag-new">已加</span>' : '') +
          '<button type="button" class="img-del" data-del="' + i + '"' +
          ' title="从素材里移除（不删原文件）">×</button>' +
          '<span class="pick">' + (kind === 'html' ? '插入链接' : '插入') + '</span>' +
        '</div>' +
        '<span class="nm">' + esc(a.title || '素材') +
          (a.course ? '<i class="cs">' + esc(a.course) + '</i>' : '') + '</span>' +
        '</div>';
    }).join('');
    box.onclick = function (e) {
      /* 先看是不是点了删除：删除按钮不能顺带把图插进代码里 */
      var del = e.target.closest ? e.target.closest('[data-del]') : null;
      if (del) {
        e.stopPropagation();
        var host = del.closest('[data-aidx]');
        var one = host ? list[Number(host.getAttribute('data-aidx'))] : null;
        if (one) askRemoveAsset(one);
        return;
      }
      var card = e.target.closest('[data-aidx]');
      if (!card) return;
      var a = list[Number(card.getAttribute('data-aidx'))];
      if (a) insertAsset(a);
    };
  }

  /** 点一个素材 → 按素材类型插代码：图片/音频/视频/网页链接/PDF 等，
     CSS 页签下图片插背景图。网页链接用真实 /cw/ 地址，预览里可一层层跳转，
     提交后老师端也能直接打开对应网页文件。 */
  function insertAsset(a) {
    if (!a || !a.url) return;
    var css = (S.tab === 'css');
    var name = String(a.title || '素材').replace(/"/g, '');
    var url = a.url;
    var kind = quizMatKind(a);
    var snippet;
    if (css) {
      snippet = (kind === 'image')
        ? 'background-image: url("' + url + '");\nbackground-size: cover;\nbackground-position: center;'
        : '/* 素材：' + name + ' */';
    } else if (kind === 'image') {
      snippet = '<img src="' + url + '" alt="' + name + '" style="max-width:100%">';
    } else if (kind === 'audio') {
      snippet = '<audio controls src="' + url + '"></audio>';
    } else if (kind === 'video') {
      snippet = '<video controls src="' + url + '" style="max-width:100%"></video>';
    } else if (kind === 'html') {
      snippet = '<a href="' + url + '">打开 ' + name + '</a>';
    } else if (kind === 'css') {
      snippet = '<link rel="stylesheet" href="' + url + '">';
    } else if (kind === 'script') {
      snippet = '<script src="' + url + '"></script>';
    } else {
      snippet = '<a href="' + url + '" target="_blank">查看 ' + name + '</a>';
    }
    var ta = css ? edCss : edHtml;
    var st = ta.selectionStart, en = ta.selectionEnd;
    var v = ta.value;
    var nl = (st > 0 && v[st - 1] !== '\n') ? '\n' : '';
    var nl2 = (en < v.length && v[en] !== '\n') ? '\n' : '';
    ta.value = v.slice(0, st) + nl + snippet + nl2 + v.slice(en);
    ta.selectionStart = ta.selectionEnd = st + nl.length + snippet.length;
    setDirty(true); paintCount(); paintHL(); renderPreview();
    toast(css ? '已插入背景图样式：' + name : '已插入素材：' + name, 'ok');
  }

  function closeImgPanel() {
    var p = $('#imgPanel');
    if (!p) return;
    p.classList.remove('open');
    p.setAttribute('aria-hidden', 'true');
  }

  /* ---------------- 完整代码视图（2.0.41） ----------------
     HTML 页签里现在放的就是完整网页代码，这里保留一个取值入口给状态栏用。 */
  function paintFullCode() {}
  function bindImg() {
    var panel = $('#imgPanel');
    if (!panel) return;
    /* 视图切换（2.0.41）：网格看大图挑图，列表看名字与归属；选择记在本机 */
    var vbar = $('#imgView');
    try { S.assetView = localStorage.getItem('wb-design-imgview') === 'list' ? 'list' : 'grid'; } catch (e) {}
    var paintView = function () {
      $$('#imgView button').forEach(function (b) {
        b.classList.toggle('on', b.getAttribute('data-view') === S.assetView);
      });
    };
    if (vbar) {
      paintView();
      vbar.onclick = function (e) {
        var b = e.target.closest ? e.target.closest('button[data-view]') : null;
        if (!b) return;
        S.assetView = b.getAttribute('data-view') === 'list' ? 'list' : 'grid';
        try { localStorage.setItem('wb-design-imgview', S.assetView); } catch (err) {}
        paintView();
        paintAssets();
      };
    }
    $('#btnImg').onclick = function () {
      var open = !panel.classList.contains('open');
      panel.classList.toggle('open', open);
      panel.setAttribute('aria-hidden', open ? 'false' : 'true');
      if (open) {
        /* 测验网页题：素材来自题目配置，不走「资料」图片库（否则会覆盖本题素材） */
        if (S.quiz) {
          paintQuizMaterials(S.quizMats || []);
          return;
        }
        var kb = $('#kbPanel');
        if (kb && kb.classList.contains('open')) {
          kb.classList.remove('open');
          kb.setAttribute('aria-hidden', 'true');
        }
        var foot = $('#imgFootTip');
        if (foot) {
          foot.textContent = (S.practice || S.role === 'teacher')
            ? '这里列出课件库里的全部素材（图片/网页/音视频等）；「从资料中添加」可收进自己的素材。'
            : '老师下发到「资料」的素材会自动出现在这里；也可以手动添加。';
        }
        paintAssetCats();
        paintAssets();
        loadAssets(true).then(function () { paintAssetCats(); paintAssets(); });
      }
    };
    /* 从资料中添加文件（2.0.41）：把当前可用的资料文件收进「我加的」。
       学生看到的是老师下发的、教师看到的是课件库全部 —— 服务端已按角色分流，
       所以两端这一个按钮的行为天然一致。 */
    var addBtn = $('#btnImgAdd');
    if (addBtn) addBtn.onclick = function () {
      var rows = S.assets || [];
      if (!rows.length) {
        toast((S.practice || S.role === 'teacher')
          ? '课件库里还没有文件，先去「资料」上传'
          : '老师还没有下发资料，等下发后再来添加', 'err');
        return;
      }
      var have = {};
      assetPicked().forEach(function (x) { have[String(x.id)] = 1; });
      var add = rows.filter(function (a) { return !have[String(a.id)]; });
      if (!add.length) { toast('资料里的文件都已经在素材里了'); return; }
      add.forEach(function (a) { wbAssetPick(a.id, a.title, a.url); });
      S.assets = null;
      loadAssets(true).then(function () { paintAssetCats(); paintAssets(); });
      toast('已从资料添加 ' + add.length + ' 个素材', 'ok');
    };
    $('#imgClose').onclick = closeImgPanel;
    $('#imgSearch').addEventListener('input', function () {
      S.assetQ = this.value || '';
      paintAssets();
    });
    $('#imgCats').onclick = function (e) {
      var b = e.target.closest('button[data-acat]');
      if (!b) return;
      S.assetCat = b.getAttribute('data-acat');
      $$('#imgCats button').forEach(function (x) { x.classList.toggle('on', x === b); });
      paintAssets();
    };
  }

  /* ---------------- 保存草稿 ---------------- */
  function saveDraft(manual) {
    if (S.demo) { if (manual) toast('演示模式下不保存，登录学生端后再试'); return Promise.resolve(false); }
    if (S.saving) return Promise.resolve(false);
    S.saving = true;
    // 显示设置一起存：下次进来还是上次那种看法（高亮 / 普通、桌面 / 平板 / 手机）
    var payload = { html: edHtml.value, css: edCss.value,
                    mode: S.mode, width: S.width };
    return api('/api/v2/design/draft', { method: 'POST', body: JSON.stringify(payload) })
      .then(function (j) {
        S.saving = false;
        if (!j.ok) { if (manual) toast(j.msg || '保存失败', 'err'); return false; }
        S.lastSavedAt = j.updated || Math.floor(Date.now() / 1000);
        setDirty(false);
        if (manual) {
          toast(S.practice ? '练习进度已保存，下次进来接着写'
                           : '草稿已保存，换台电脑登录也能接着写', 'ok');
        }
        return true;
      }).catch(function () {
        S.saving = false;
        if (manual) toast('连不上服务器，草稿没保存', 'err');
        return false;
      });
  }

  /* ---------------- 截图 ---------------- */
  function placeholderImg(text) {
    var t = String(text || '图片').slice(0, 12);
    var svg = '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="240">' +
      '<rect width="400" height="240" fill="#eee8df"/>' +
      '<text x="200" y="126" font-size="16" fill="#9a8b7f" text-anchor="middle"' +
      ' font-family="sans-serif">' + escXml(t) + '</text></svg>';
    return 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
  }
  function escXml(s) {
    return String(s || '').replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }

  /* 把网络图片读成 dataURL：同源 / 允许 CORS 的能成功，
     其它（外站没给 CORS 头）换成占位块，绝不能让它污染 canvas。
     2.0.41：老师下发的图片走 /cw/<id> 闸门，**必须带会话 cookie**，
     所以同源地址要用 same-origin 凭证；跨域仍是 omit（带过去也没用，还会被 CORS 拒）。 */
  function toDataUrl(src) {
    if (!src) return Promise.resolve('');
    if (/^data:/i.test(src)) return Promise.resolve(src);
    var abs = src;
    try { abs = new URL(src, location.href).href; } catch (e) {}
    var same = abs.indexOf(location.origin + '/') === 0;
    return fetch(abs, same
        ? { credentials: 'same-origin' }
        : { mode: 'cors', credentials: 'omit' })
      .then(function (r) { if (!r.ok) throw new Error('http ' + r.status); return r.blob(); })
      .then(function (b) {
        if (b && b.type && b.type.indexOf('image/') !== 0) throw new Error('not image');
        return new Promise(function (res, rej) {
          var fr = new FileReader();
          fr.onload = function () { res(String(fr.result || '')); };
          fr.onerror = function () { rej(new Error('read')); };
          fr.readAsDataURL(b);
        });
      });
  }

  function stripExternalUrls(root) {
    // 外链背景图会让 canvas 被「污染」，toDataURL 直接抛 SecurityError。
    // 统一换成 none —— 页面其余部分照常渲染，不会整张图导不出来。
    var bad = /url\(\s*['"]?(?:https?:)?\/\/[^)]*\)/gi;
    root.querySelectorAll('[style]').forEach(function (el) {
      var s = el.getAttribute('style') || '';
      bad.lastIndex = 0;
      if (bad.test(s)) {
        bad.lastIndex = 0;
        el.setAttribute('style', s.replace(bad, 'none'));
      }
    });
    root.querySelectorAll('style').forEach(function (st) {
      var css = st.textContent || '';
      bad.lastIndex = 0;
      if (bad.test(css)) {
        bad.lastIndex = 0;
        st.textContent = css.replace(bad, 'none');
      }
    });
  }

  var PC_EXPORT_W = 1200;
  async function snapshot(scale) {
    var doc = pv.contentDocument;
    if (!doc || !doc.documentElement) throw new Error('预览还没准备好');
    /* 2026-12-21：学生端预览按容器宽度自适应（字体是真实大小），
       但提交/导出的渲染图固定按 PC 页面宽度重排，保证老师看到的是桌面效果。 */
    var restore = null;
    if (S.quiz && S.quiz.pub) {
      restore = { width: S.width, height: S.height, ch: S.contentHeight,
                  cssW: pv.style.width, cssH: pv.style.height };
      pv.style.width = PC_EXPORT_W + 'px';
      pv.style.height = Math.max(900, restore.ch || 900) + 'px';
      await new Promise(function (r) { setTimeout(r, 80); });
      var rd = pv.contentDocument;
      var rh = Math.max(rd && rd.documentElement ? rd.documentElement.scrollHeight : 0,
                        rd && rd.body ? rd.body.scrollHeight : 0);
      S.width = PC_EXPORT_W;
      S.contentHeight = Math.max(360, rh + 2);
      S.height = S.contentHeight;
    }
    try {
      var W = S.width;
      /* 导出用「内容真实高度」，不是撑满预览区的高度：短页面只导它自己那一段，
         不会带一大片白底；长页面照样整页导出。 */
      var H = S.contentHeight || S.height;

      var clone = doc.documentElement.cloneNode(true);
      clone.querySelectorAll('script,noscript,link,meta[http-equiv]').forEach(function (n) { n.remove(); });

      /* 图片：按顺序对应，能内联就内联，拿不到就换占位 */
      var srcImgs = doc.querySelectorAll('img');
      var dstImgs = clone.querySelectorAll('img');
      for (var i = 0; i < dstImgs.length; i++) {
        var s = srcImgs[i];
        var d = dstImgs[i];
        if (!s || !d) continue;
        var src = s.getAttribute('src') || '';
        var alt = s.getAttribute('alt') || '';
        try {
          var data = await toDataUrl(s.src || src);
          if (data) d.setAttribute('src', data);
          else d.setAttribute('src', placeholderImg(alt || '图片'));
        } catch (e) {
          d.setAttribute('src', placeholderImg(alt || '图片'));
        }
        d.removeAttribute('srcset');
        d.removeAttribute('loading');
      }
      stripExternalUrls(clone);

      /* 固定渲染尺寸：否则 foreignObject 里 <html> 没有宽度概念，会挤成一条 */
      clone.setAttribute('style', (clone.getAttribute('style') || '') +
        ';width:' + W + 'px;height:' + H + 'px;margin:0;padding:0;overflow:hidden');
      var body = clone.querySelector('body');
      if (body) {
        body.setAttribute('style', (body.getAttribute('style') || '') +
          ';width:' + W + 'px;min-height:' + H + 'px;margin:0');
      }

      var xml = new XMLSerializer().serializeToString(clone);
      if (xml.indexOf('xmlns="http://www.w3.org/1999/xhtml"') < 0) {
        xml = xml.replace(/^<html/, '<html xmlns="http://www.w3.org/1999/xhtml"');
      }
      var svg = '<svg xmlns="http://www.w3.org/2000/svg" width="' + W + '" height="' + H + '" ' +
        'viewBox="0 0 ' + W + ' ' + H + '">' +
        '<foreignObject x="0" y="0" width="' + W + '" height="' + H + '">' +
        xml + '</foreignObject></svg>';

      var img = new Image();
      await new Promise(function (res, rej) {
        img.onload = res;
        img.onerror = function () { rej(new Error('网页渲染成图片失败')); };
        img.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
      });

      var cv = document.createElement('canvas');
      cv.width = Math.round(W * scale);
      cv.height = Math.round(H * scale);
      var ctx = cv.getContext('2d');
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, cv.width, cv.height);
      ctx.drawImage(img, 0, 0, cv.width, cv.height);
      return cv.toDataURL('image/png');
    } finally {
      if (restore) {
        S.width = restore.width;
        S.height = restore.height;
        S.contentHeight = restore.ch;
        pv.style.width = restore.cssW;
        pv.style.height = restore.cssH;
        try { fit(); } catch (e) {}
      }
    }
  }

  function busy(text) {
    var box = $('#busyBox');
    if (!text) { box.innerHTML = ''; return; }
    box.innerHTML = '<div class="ds-busy"><div class="box"><div class="ring"></div>' +
      '<p>' + esc(text) + '</p></div></div>';
  }

  /* ---------------- 提交 ---------------- */
  /* 还能交几版：-1 = 老师没限次数（2.0.53，与像素画同一套口径） */
  function submitLeft() {
    var lim = Number(S.cfg.max_submit || 0);
    if (!(lim > 0)) return -1;
    return Math.max(0, lim - Number(S.used || 0));
  }

  /* 代码区底部状态条上的额度提示：老师限了次数才出现，交满变红 */
  function paintQuota() {
    var el = $('#stQuota');
    if (!el) return;
    var lim = Number(S.cfg.max_submit || 0);
    if (S.practice || S.demo || lim <= 0) { el.hidden = true; return; }
    var left = submitLeft();
    el.hidden = false;
    el.className = left > 0 ? '' : 'ds-quota-full';
    el.innerHTML = left > 0
      ? '还能交 <b>' + left + '</b> / ' + lim + ' 版'
      : '<b>已交满 ' + lim + ' 版</b>';
  }

  /* 测验网页题的轻量自动保存：只回传 HTML，保留上一次「完成题目」生成的渲染图。
     学生改完直接返回答卷时也不会丢代码；正式渲染图仍以「完成题目」为准。 */
  function quizSaveLight(keepalive) {
    if (!S.quiz || S.quiz.view || S.demo || S.role !== 'student') return;
    if (S.webVoidLocked) return;
    var body = JSON.stringify({
      pub: S.quiz.pub, qid: S.quiz.qid,
      void_ts: Number(S.webVoidBase || 0),
      html: composeDoc(), css: edCss.value,
      title: ((S.quizTask && S.quizTask.question && S.quizTask.question.title) || '网页设计作品'),
      name: ($('#edFileName') ? $('#edFileName').textContent : '网页作品.html'),
      html_only: true
    });
    if (keepalive && navigator.sendBeacon) {
      try {
        /* sendBeacon 不能带 X-WB-Role 头，必须靠 query 让服务端按学生端读 wb_ssid，
           否则离开页面时的自动保存会 401，刷新后又回到模板。 */
        navigator.sendBeacon('/api/v2/quiz/web-draft?role=student',
                             new Blob([body], { type: 'application/json' }));
      } catch (e) {}
      return;
    }
    api('/api/v2/quiz/web-draft', { method: 'POST', body: body, keepalive: true })
      .then(function (j) {
        if (j && j.ok) { S.lastSavedAt = Math.floor(Date.now() / 1000); setDirty(false); }
      })
      .catch(function () {});
  }

  async function submitWork() {
    if (S.submitting) return;
    if (S.demo) { toast('演示模式不能提交，请从学生端进入', 'err'); return; }
    if (S.role !== 'student') { toast('只有学生能提交作品', 'err'); return; }
    if (!S.cfg.enabled) { toast('老师还没有开启网页', 'err'); return; }
    if (!S.cfg.allow_submit) { toast('老师暂未开放提交，先保存草稿留着自己看', 'err'); return; }
    // 次数用完了就别走截图那一大圈：本地先拦，服务端还会再拦一道
    if (submitLeft() === 0) {
      toast('老师设置了每人最多交 ' + Number(S.cfg.max_submit) + ' 版，你已经交满了', 'err');
      return;
    }
    if (!edHtml.value.trim()) { toast('HTML 区还是空的，先写点内容吧', 'err'); return; }

    S.submitting = true;
    busy('正在生成预览图…');
    try {
      await renderPreview();
      await new Promise(function (r) { setTimeout(r, 120); });   // 等一帧，图片解码完
      var png = await snapshot(2);
      // 太大就降到 1 倍重截一次（长页面 / 图片多的情况）
      var est = Math.floor(png.length * 3 / 4);
      if (est > MAX_PNG) {
        busy('页面较长，正在压缩…');
        png = await snapshot(1);
        est = Math.floor(png.length * 3 / 4);
      }
      if (est > MAX_PNG) throw new Error('作品图片超过 8MB，请精简页面（少放几张图 / 缩短页面）');

      busy(S.quiz ? '正在保存作品…' : '正在提交并归档…');
      /* 交上去的是「合成后的完整文件」：占位的 <style> 已经换成 CSS 页签的真样式，
         老师下载回去双击就能看，不依赖平台。 */
      var payload = { html: composeDoc(), css: edCss.value, png: png,
                      title: ((S.quizTask && S.quizTask.question && S.quizTask.question.title) || '网页设计作品') };
      var j;
      if (S.quiz) {
        /* 测验网页题：点「完成题目」只暂存作品（不占提交次数、不归档）；
           真正提交发生在答卷页点「提交答卷」时，服务端把草稿转正为正式文件。 */
        payload.pub = S.quiz.pub;
        payload.qid = S.quiz.qid;
        payload.void_ts = Number(S.webVoidBase || 0);
        payload.name = ($('#edFileName') ? $('#edFileName').textContent : '网页作品.html');
        j = await api('/api/v2/quiz/web-draft', { method: 'POST', body: JSON.stringify(payload) });
        if (j && j.ok) {
          try {
            var _who2 = (((S.me && S.me.student_no) || '') + '|' + ((S.me && S.me.name) || '')) || 'anon';
            localStorage.setItem('wb_web_done_' + S.quiz.pub + '_' + S.quiz.qid + '_' + _who2, String(Date.now()));
          } catch (e) {}
        }
      } else {
        j = await api('/api/v2/design/submit', { method: 'POST', body: JSON.stringify(payload) });
      }
      if (!j.ok) throw new Error(j.msg || '提交失败');
      if (S.quiz) {
        // 暂存不占次数、不改动 used；标记作品已就绪，返回答卷统一提交
        S.lastSavedAt = Math.floor(Date.now() / 1000);
        setDirty(false);
        busy('');
        quizDoneDialog(j);
        return;
      }
      S.last = { at: j.at, url: j.url };
      // 服务端回过 used 就按它算，否则本地 +1
      S.used = (typeof j.used === 'number') ? j.used : (Number(S.used || 0) + 1);
      paintQuota();
      S.lastSavedAt = Math.floor(Date.now() / 1000);
      setDirty(false);
      busy('');
      receipt(j, png);
      toast('作品已提交', 'ok');
    } catch (e) {
      busy('');
      toast((e && e.message) || '提交失败，请重试', 'err');
    } finally {
      S.submitting = false;
    }
  }

  /* 测验网页题提交成功弹窗：返回答卷 / 继续编辑。
     返回答卷时带上 done 标记，答卷页会解锁「提交答卷」按钮。 */
  function quizDoneDialog(j) {
    var msg = '网页作品已完成并暂存（含代码渲染的效果图）。\n\n'
      + '现在返回答卷页，点「提交答卷」后作品会和其它题目一起正式提交。\n'
      + '提交前可以继续回来修改代码，重新点「完成题目」即可覆盖暂存。';
    var goBack = function () {
      var url = '/student/quiz.html?pub=' + encodeURIComponent(S.quiz.pub);
      try { location.replace(url); } catch (e) { location.href = url; }
    };
    if (window.WBUI && WBUI.confirm) {
      WBUI.confirm({ title: '网页题目已完成', message: msg, tone: 'ok',
                     confirmText: '返回提交答卷', cancelText: '继续编辑' })
        .then(function (ok) { if (ok) goBack(); });
    } else if (window.confirm(msg + '\n\n点「确定」返回提交答卷，点「取消」继续编辑。')) {
      goBack();
    }
  }

  function receipt(j, png) {
    var box = $('#busyBox');
    var left = submitLeft();
    var lim = Number(S.cfg.max_submit || 0);
    var quota = (lim > 0)
      ? '<br>' + (left > 0
          ? '还能交 <b>' + left + '</b> 版（每人最多 ' + lim + ' 版）'
          : '<b>这已经是最后一版了</b>（每人最多 ' + lim + ' 版）')
      : '';
    box.innerHTML = '<div class="ds-receipt"><div class="box">' +
      '<div class="big">🎉</div>' +
      '<h3>作品已提交</h3>' +
      '<p>' + esc((S.me && S.me.name) || '') + ' · ' + esc(j.at || '') + '<br>' +
      '已保存为图片并归档到「' + esc(j.course || S.cfg.course) + '」' +
      (j.archived ? '（' + j.archived + ' 个文件）' : '') + '<br>' +
      '老师在大屏选「' + esc(j.course || S.cfg.course) + '」就能看到你的作品' +
      quota + '</p>' +
      '<img src="' + png + '" alt="作品预览">' +
      '<div class="row">' +
      '<button class="btn" id="rcClose">继续修改</button>' +
      (left === 0 ? '' : '<button class="btn primary" id="rcAgain">再交一版</button>') +
      '</div></div></div>';
    $('#rcClose').onclick = function () { box.innerHTML = ''; };
    if ($('#rcAgain')) $('#rcAgain').onclick = function () { box.innerHTML = ''; submitWork(); };
  }

  /* ---------------- 教师练习：导出图片 ----------------
     老师练习不往学生作品库里交，只把当前预览导成 PNG 存到本机下载夹，
     方便放进课件 / 打印 / 当示例发给学生。 */
  async function exportPng() {
    if (S.submitting) return;
    S.submitting = true;
    busy('正在生成图片…');
    try {
      await renderPreview();
      await new Promise(function (r) { setTimeout(r, 120); });
      var png = await snapshot(2);
      var est = Math.floor(png.length * 3 / 4);
      if (est > MAX_PNG) png = await snapshot(1);
      var d = new Date();
      var pad = function (n) { return ('0' + n).slice(-2); };
      var name = '网页设计练习-' + d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate()) +
        '-' + pad(d.getHours()) + pad(d.getMinutes()) + '.png';
      var a = document.createElement('a');
      a.href = png;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      busy('');
      toast('图片已保存到下载文件夹：' + name, 'ok');
    } catch (e) {
      busy('');
      toast((e && e.message) || '导出失败，请重试', 'err');
    } finally {
      S.submitting = false;
    }
  }

  /* ---------------- 启动 ---------------- */
  function applyCfg(cfg) {
    if (!cfg) return;
    S.cfg = Object.assign(S.cfg, cfg);
    var intro = $('#intro');
    if (intro && !S.quiz) intro.textContent = S.cfg.intro || '';  // quiz 模式用 applyQuizUi 的文案
  }

  /* 2.0.55：老师改「网页」开关 / 提交次数后，外壳会 postMessage 一条 wb-design-cfg。
     这里只重拉配置与额度，绝不重建编辑器 / 动草稿 —— 学生正在写代码时也不受影响。 */
  function refreshCfgOnly() {
    if (S.practice || S.demo) return;
    /* 测验网页题：配置来自 web-task（_web_cfg 已 enabled:true / allow_submit:true），
       且开放时间已由 web-task/web-submit 接口校验。不能再被普通「网页」功能的开关
       （design/me，老师可能没单独开网页）覆盖，否则提交时误报「老师还没有开启网页」。 */
    if (S.quiz) return;
    api('/api/v2/design/me').then(function (j) {
      if (!j.ok) return;               // 功能被关时外壳会把学生踢回今日页
      applyCfg(j.cfg);
      S.used = (typeof j.used === 'number') ? j.used : 0;
      paintQuota();
      paintStateBar();
    }).catch(function () {});
  }
  window.addEventListener('message', function (e) {
    if (e && e.data && e.data.type === 'wb-design-cfg') refreshCfgOnly();
  });
  /* SSE 漏投 / 消息丢时的兜底：仅页面可见才拉，且只更新配置 */
  setInterval(function () {
    if (document.visibilityState === 'visible') refreshCfgOnly();
  }, 12000);

  function paintStateBar() {
    var t = $('#stTitle');
    if (!t) return;
    var who = (S.me && S.me.name) ? (S.me.name + (S.me.student_no ? '　' + S.me.student_no : '')) : '';
    var parts = [];
    if (S.practice) {
      parts.push('教师练习');
      parts.push(S.lastSavedAt ? '上次保存 ' + fmtTime(S.lastSavedAt) : '还没保存过');
    } else {
      if (who) parts.push(who);
      if (S.last && S.last.at) parts.push('上次提交 ' + S.last.at.slice(5, 16));
      else parts.push('还没提交过');
    }
    t.textContent = parts.join(' · ');
  }

  function paintQuizFileName(name) {
    var el = $('#edFileName'); if (!el) return;
    var nm = String(name || '网页作品.html').split('/').pop();
    el.textContent = nm;
    el.title = '当前编辑的网页文件：' + nm + '（提交后归档为 网页作品.html）';
  }

  /* ---------------- 测验网页题引导（2026-12-18） ----------------
     学生从测验「去网页完成」进入 ?pub=&qid=：
       · 配置（大屏名 / 提交次数 / 归档目录）由测验同步，不在本页另配；
       · 题目模板自动填进代码区，素材以只读链接列在「知识库/图片」面板提示里；
       · 提交次数、文件上限都按该测验设置，提交走 quiz/web-submit。 */
  function bootQuiz() {
    /* 2026-12-21：刷新后偶发「显示成普通模板」的根因是 web-task 首次失败
       直接掉进最外层 catch，而 catch 会灌入 TPL.home（张三示例）。改为：
       ① 最多重试 3 次（会话/时序类偶发失败多为瞬时）；② 彻底失败也不灌普通模板。 */
    var attempt = 0;
    function run() {
      attempt++;
      return bootQuizOnce().catch(function (e) {
        if (attempt < 3) {
          return new Promise(function (r) { setTimeout(r, 400 * attempt); })
            .then(function () { return run(); });
        }
        throw e;
      });
    }
    return run().catch(function (e) {
      S.demo = true; S.role = 'guest';
      edHtml.value = '<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="UTF-8">'
        + '<title>题目加载失败</title></head><body style="font-family:sans-serif;padding:32px;color:#b23c2e">'
        + '<h2>测验题目加载失败</h2><p>' + esc(String((e && e.message) || '请刷新重试'))
        + '</p><p>请点页面右上角的「重新加载题目」按钮重试。</p></body></html>';
      edCss.value = ''; applyMode('plain');
      if ($('#btnSubmit')) $('#btnSubmit').disabled = true;
      if ($('#btnSave')) $('#btnSave').disabled = true;
      var bt = $('#btnSubmit');
      if (bt) { bt.disabled = false; bt.textContent = '重新加载题目'; bt.onclick = function () { location.reload(); }; }
      paintStateBar(); renderPreview();
      toast('测验题目加载失败，请点「重新加载题目」重试', 'err');
    });
  }

  function bootQuizOnce() {
    var q = '/api/v2/quiz/web-task?pub=' + encodeURIComponent(S.quiz.pub)
          + '&qid=' + encodeURIComponent(S.quiz.qid);
    return api(q).then(function (j) {
      if (!j.ok) throw new Error(j.msg || '读取测验题目失败');
      S.quizTask = j;
      S.role = 'student';
      /* 2026-12-21 23:15：防重交锁——记下老师最后一次作废时间基准。
         老师删除提交后 void_ts 会变大；自动保存前比对，发现变大即锁定不再回写。 */
      S.webVoidBase = Number(j.void_ts || 0);
      S.webVoidLocked = false;
      applyCfg(j.cfg || {});                    // 同步后的配置
      S.used = Number(j.used || 0);
      S.me = { name: (j.student && j.student.name) || '',
               student_no: (j.student && j.student.no) || '' };
      /* 2026-12-18：按学生身份隔离「已完成」标记。同一台电脑换账号登录时，
         新的学号/姓名会算出不同的 key，绝不会读到上一位学生的完成态。 */
      try {
        var _who = ((S.me.student_no || '') + '|' + (S.me.name || '')) || 'anon';
        var _pref = 'wb_web_done_' + S.quiz.pub + '_' + S.quiz.qid + '_';
        Object.keys(localStorage).forEach(function (k) {
          if (k.indexOf('wb_web_done_' + S.quiz.pub + '_' + S.quiz.qid) === 0
              && k !== _pref + _who) {
            try { localStorage.removeItem(k); } catch (e) {}
          }
        });
      } catch (e) {}
      var pub = j.pub || {}, question = j.question || {};
      /* 2026-12-21：题目内容只写进吸顶卡片 #introText 一处（可折叠/滚动/吸顶）。
         顶栏 brandSub 只留简短测验名，避免同一题目显示两遍。 */
      var qt = String(question.title || '').trim();
      var sub = $('#brandSub');
      if (sub) sub.textContent = pub.title || '测验网页题';
      var it = $('#introText');
      if (it) {
        it.textContent = (S.quiz && S.quiz.view)
          ? '提交后查看：这是你已提交的网页作品，可点右侧素材查看页面，不能修改。'
          : (qt ? ('题目内容：\n' + qt)
                : '网页设计题：完成代码后点右侧「完成题目」，按本测验的次数限制提交。');
      }
      // 载入模板：优先用题目模板 URL 拉取真实 HTML
      var tpl = question.web_template || {};
      var tplUrl = quizMatUrl(tpl.url || '');
      var start = null;
      if (tplUrl) {
        /* 2026-12-18：必须带学生端角色头，否则 /web-material 按教师 cookie 读到
           别人的会话 → 401 → 模板加载失败（截图「进入后没有自动加载模板」）。 */
        start = fetch(tplUrl, { credentials: 'same-origin',
                                headers: { 'X-WB-Role': 'student' } })
          .then(function (r) {
            if (!r.ok) return null;
            var ct = r.headers.get('content-type') || '';
            // 服务端 404/错误会返回 JSON（如 {"ok":false,"msg":"素材不存在"}），
            // 绝不能把它当成模板塞进代码区。
            if (/application\/json/.test(ct)) return null;
            return r.text();
          })
          .then(function (txt) {
            if (!txt || !String(txt).trim()) return null;
            var t = String(txt).trim();
            if (t.charAt(0) === '{' || t.charAt(0) === '[') {
              try { var o = JSON.parse(t); if (o && typeof o.ok === 'boolean') return null; }
              catch (e) {}
            }
            return txt;
          })
          .catch(function () { return null; });
      }
      return Promise.resolve(start)
        .then(function (tplHtml) {
          /* 提交后只读查看：读自己已提交的网页作品 HTML */
          if (S.quiz && S.quiz.view && j.submitted && j.submitted.url) {
            return fetch(quizMatUrl(j.submitted.url), { credentials: 'same-origin',
                                            headers: { 'X-WB-Role': 'student' } })
              .then(function (r) { return r.ok ? r.text() : ''; })
              .catch(function () { return ''; })
              .then(function (txt) {
                return { html: txt, name: j.submitted.name, from: 'submitted' };
              });
          }
          /* 提交前再进入：优先回读「完成题目」暂存的内容，而不是重新灌模板 */
          return api('/api/v2/quiz/web-draft?pub=' + encodeURIComponent(S.quiz.pub)
                     + '&qid=' + encodeURIComponent(S.quiz.qid))
            .then(function (d) {
              var dr = (d && d.draft) || null;
              if (dr && String(dr.html || '').trim()) {
                return { html: dr.html, name: dr.name, from: 'draft' };
              }
              return { html: tplHtml, name: '', from: 'template' };
            })
            .catch(function () { return { html: tplHtml, name: '', from: 'template' }; });
        })
        .then(function (loaded) {
          if (loaded.html && String(loaded.html).trim()) {
            edHtml.value = loaded.html;
          } else if (!edHtml.value.trim()) {
            // 没有模板（或模板读取失败）：给一份干净的空页面骨架，不显示错误 JSON
            edHtml.value = docOf(TPL.blank.html || '', TPL.blank.css || '');
            if (!String(edHtml.value).trim()) edHtml.value = '<!DOCTYPE html>\n<html>\n<head>\n    <meta charset="utf-8">\n    <title>我的网页</title>\n    <style>\n\n    </style>\n</head>\n<body>\n\n</body>\n</html>';
          }
          edCss.value = '';
          applyMode('plain');
          /* 文件名：已提交/草稿带回原名；第一次进入用题目模板名，再兜底 网页作品.html */
          var nm = loaded.name || '网页作品.html';
          if (loaded.from === 'template' && tpl && tpl.name && /\.(html?|htm)$/i.test(tpl.name)) {
            nm = String(tpl.name).split('/').pop();
          }
          paintQuizFileName(nm);
          // 素材：列进「素材」面板并自动打开；图片可插入代码，网页文件可超链接渲染
          var _mats = quizNormMats((question.web_materials || []).concat(
            (tpl && (tpl.url || tpl.path)) ? [Object.assign({}, tpl, { _isTpl: true })] : []));
          paintQuizMaterials(_mats);
          S.quizMaterials = _mats;
          openQuizMaterialPanel();
          paintQuota();
          paintStateBar();
          paintCount();
          setDirty(false);
          renderPreview();
          if (loaded.from === 'draft' && !S.quiz.view) {
            toast('已恢复上次暂存的内容，可继续修改', 'ok');
          }
          /* 2026-12-21 22:50：服务端没有草稿（老师删了提交/草稿）= 真正回到初始状态。
             清掉本机「已完成」标记，答卷页不再把网页题显示成已作答。 */
          if (loaded.from === 'template' && S.quiz && !S.quiz.view) {
            try {
              var _w = ((S.me && S.me.student_no) || '') + '|' + ((S.me && S.me.name) || '') || 'anon';
              localStorage.removeItem('wb_web_done_' + S.quiz.pub + '_' + S.quiz.qid + '_' + _w);
            } catch (e) {}
          }
        });
    });
  }

  /* 测验网页题素材 → 「素材」面板（2026-12-19 扩展为多类型）。
     图片插入 <img>，音视频插入对应标签，CSS/JS 插入引用，其它插入查看链接；
     每项都有「预览」按钮，HTML 素材点开仍直接进代码区（保持原有习惯）。 */
  function quizMatKind(m) {
    if (!m) return 'file';
    if (m.kind && /^(image|html|audio|video|css|script|pdf|text|file)$/.test(m.kind)) return m.kind;
    var nm = String(m.name || m.title || m.ext || '');
    var ext = (m.ext && !String(m.ext).includes('/')) ? String(m.ext).toLowerCase() : nm.split('.').pop().toLowerCase();
    if (ext === 'html' || ext === 'htm') return 'html';
    if (/^(png|jpe?g|gif|svg|webp|bmp|avif|ico)$/.test(ext)) return 'image';
    if (/^(mp3|wav|ogg|oga|m4a|flac)$/.test(ext)) return 'audio';
    if (/^(mp4|webm|mov|ogv|m4v)$/.test(ext)) return 'video';
    if (ext === 'css') return 'css';
    if (/^(js|mjs)$/.test(ext)) return 'script';
    if (ext === 'pdf') return 'pdf';
    if (/^(txt|md|csv|json|xml|log)$/.test(ext)) return 'text';
    return 'file';
  }
  function quizFmtSize(n) {
    n = Number(n) || 0;
    if (!n) return '';
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
    return (n / 1024 / 1024).toFixed(1) + ' MB';
  }
  function paintQuizMaterials(mats) {
    var list = $('#imgList');
    if (!list) return;
    var panel = $('#imgPanel');
    if (panel) {
      var vbar = $('#imgView'), cats = $('#imgCats'), foot = $('#imgFoot');
      if (vbar) vbar.style.display = 'none';
      if (cats) cats.style.display = 'none';
      if (foot) foot.style.display = 'none';
      var head = panel.querySelector('.kb-head b');
      if (head) head.textContent = '本题素材';
      var tip = $('#imgFootTip');
      if (tip) tip.textContent = '点素材「预览」查看内容；点「引用」才把代码插入网页';
    }
    mats = mats || [];
    S.quizMats = mats;
    if (!mats.length) {
      list.innerHTML = '<div class="ds-kb-empty">这道题还没有上传素材<br><span style="font-size:12px">可直接写代码，或联系老师添加素材</span></div>';
      return;
    }
    var badges = { html:'网页', image:'图片', audio:'音频', video:'视频',
      css:'样式', script:'脚本', pdf:'PDF', text:'文本', file:'文件' };
    var icons = { html:'HTML', image:'IMG', audio:'AUD', video:'VID',
      css:'CSS', script:'JS', pdf:'PDF', text:'TXT', file:'DOC' };
    list.innerHTML = mats.map(function (m, i) {
      var full = String(m.name || ('素材' + (i + 1)));
      /* 2026-12-21：面板只显示文件名，鼠标悬停看完整路径；
         学生写代码引用时只写文件名，不需要写「学生素材/xxx」这样的路径。 */
      var name = full.replace(/\\/g, '/').split('/').pop() || full;
      var kind = quizMatKind(m);
      var badge = m.type === 'tpl' ? '模板' : (badges[kind] || '文件');
      var size = m.size ? quizFmtSize(m.size) : '';
      var tip = full + (size ? ' · ' + size : '');
      var thumb = kind === 'image'
        ? '<img src="' + esc(m.url || '') + '" alt="' + esc(name) + '">'
        : '<span class="qm-ic">' + (icons[kind] || 'DOC') + '</span>';
      return '<div class="qm-item" data-qmi="' + i + '" role="button" tabindex="0" title="' + esc(tip) + '">'
        + '<span class="qm-thumb">' + thumb + '</span>'
        + '<span class="qm-meta"><b>' + esc(name) + '</b><small>' + badge + (size ? ' · ' + size : '') + '</small></span>'
        + '<span class="qm-acts">'
        + '<button type="button" class="qm-mini-act" data-qprev="' + i + '" title="预览 / 查看">预览</button>'
        + ((S.quiz && S.quiz.view) ? '' : '<button type="button" class="qm-mini-act" data-qref="' + i + '" title="插入引用代码">引用</button>')
        + '</span></div>';
    }).join('');
    Array.prototype.forEach.call(list.querySelectorAll('[data-qmi]'), function (b) {
      var idx = Number(b.getAttribute('data-qmi'));
      /* 2026-12-19：整行点击只做「预览」，不再直接改代码 / 插入引用。
         插入代码必须显式点「引用」按钮，避免误触把 TXT/网页链接写进页面。 */
      b.onclick = function (e) {
        if (e.target && e.target.closest && e.target.closest('.qm-mini-act')) return;
        quizMaterialPreview(idx);
      };
      b.onkeydown = function (e) {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); quizMaterialPreview(idx); }
      };
    });
    Array.prototype.forEach.call(list.querySelectorAll('[data-qprev]'), function (b) {
      b.onclick = function (e) { e.stopPropagation(); quizMaterialPreview(Number(b.getAttribute('data-qprev'))); };
    });
    Array.prototype.forEach.call(list.querySelectorAll('[data-qref]'), function (b) {
      b.onclick = function (e) { e.stopPropagation(); quizInsertMaterialRef(Number(b.getAttribute('data-qref'))); };
    });
  }
  function quizMatSnippet(m) {
    var full = String((m && m.name) || '素材');
    /* 学生只写文件名即可；预览/提交时由映射表按文件名找到真实素材。 */
    var ref = full.replace(/\\/g, '/').split('/').pop() || full;
    var label = ref;
    var kind = quizMatKind(m);
    if (kind === 'image') return '<img src="' + esc(ref) + '" alt="' + esc(label) + '" style="max-width:100%">';
    if (kind === 'audio') return '<audio controls src="' + esc(ref) + '"></audio>';
    if (kind === 'video') return '<video controls src="' + esc(ref) + '" style="max-width:100%"></video>';
    if (kind === 'css') return '<link rel="stylesheet" href="' + esc(ref) + '">';
    if (kind === 'script') return '<script src="' + esc(ref) + '"></script>';
    if (kind === 'html') return '<a href="' + esc(ref) + '">打开 ' + esc(label) + '</a>';
    return '<a href="' + esc(ref) + '" target="_blank">查看 ' + esc(label) + '</a>';
  }
  function quizInsertSnippet(snippet, name) {
    var ta = edHtml;
    var st = ta.selectionStart, en = ta.selectionEnd;
    ta.value = ta.value.slice(0, st) + snippet + ta.value.slice(en);
    ta.selectionStart = ta.selectionEnd = st + snippet.length;
    setDirty(true); paintCount(); paintHL(); renderPreview();
    toast('已插入引用：' + (name || '素材') + '（预览里按文件名自动加载）', 'ok');
  }
  function quizInsertMaterial(i) {
    var m = (S.quizMats || [])[i];
    if (!m) return;
    var file = String(m.name || '素材').replace(/\\/g, '/').split('/').pop() || '素材';
    var name = file;
    var kind = quizMatKind(m);
    /* 网页素材点一下 = 直接打开它的代码并渲染（保持 12-18 的交互）。 */
    if (kind === 'html' && m.url) {
      quizOpenFile({ url: m.url, name: file }, !!(S.quiz && S.quiz.view));
      closeImgPanel();
      return;
    }
    /* 提交后只读查看：素材只用来预览，不往代码里插。 */
    if (S.quiz && S.quiz.view) { quizMaterialPreview(i); return; }
    quizInsertSnippet(quizMatSnippet(m), name);
    closeImgPanel();
  }
  function quizInsertMaterialRef(i) {
    var m = (S.quizMats || [])[i];
    if (!m) return;
    if (S.quiz && S.quiz.view) { toast('只读查看模式不能修改网页内容', 'err'); return; }
    quizInsertSnippet(quizMatSnippet(m), m.name || '素材');
  }
  /* 素材预览浮层：图片 / 网页 / PDF / 音视频 / 文本/代码 / 其它文件统一查看。 */
  function quizMaterialPreview(i) {
    var m = typeof i === 'number' ? (S.quizMats || [])[i] : i;
    if (!m || !m.url) return;
    var old = document.getElementById('wbMatPreview');
    if (old) old.remove();
    var name = String(m.name || '素材');
    var kind = quizMatKind(m);
    var wrap = document.createElement('div');
    wrap.id = 'wbMatPreview';
    wrap.className = 'qm-preview-mask';
    wrap.innerHTML = '<div class="qm-preview-box">'
      + '<div class="qm-preview-head"><b>' + esc(name) + '</b>'
      + '<a href="' + esc(m.url) + '" target="_blank" rel="noopener">新窗口 / 下载</a>'
      + '<button type="button" data-qmclose>关闭</button></div>'
      + '<div class="qm-preview-body"></div></div>';
    document.body.appendChild(wrap);
    var body = wrap.querySelector('.qm-preview-body');
    if (kind === 'image') {
      body.innerHTML = '<img src="' + esc(m.url) + '" alt="' + esc(name) + '">';
    } else if (kind === 'html') {
      /* 2026-12-19：网页素材不能直接 iframe src=素材URL —— 素材 HTML 里的相对路径
         （如 <img src="02.png">）会以接口 URL 为基准解析而裂图/空白。改为和主预览
         一致：父页带学生身份 fetch 原文 → quizResolveMaterialRefs 映射素材引用 → srcdoc。 */
      body.innerHTML = '<iframe title="' + esc(name) + '" sandbox="allow-same-origin"></iframe>';
      var _fr = body.querySelector('iframe');
      fetch(m.url, { credentials:'same-origin', headers:{ 'X-WB-Role':'student' } })
        .then(function (r) { return r.ok ? r.text() : '（读取失败）'; })
        .then(function (txt) {
          var doc = quizFontAutoMatch(quizResolveMaterialRefs(String(txt || '')));
          /* 2026-12-23：与主预览一致，把素材图片在父页取回转 blob URL，
             否则 sandbox srcdoc 里的 <img src="/api/..."> 带不上学生态 → 裂图。 */
          return Promise.resolve(S.quiz ? inlineQuizImages(doc) : doc)
            .then(function (d) { if (_fr) _fr.srcdoc = d; })
            .catch(function () { if (_fr) _fr.srcdoc = doc; });
        })
        .catch(function () {
          if (_fr) _fr.srcdoc = '<div style="padding:24px;color:#c33">读取失败，请点右上角「新窗口 / 下载」查看</div>';
        });
    } else if (kind === 'pdf') {
      body.innerHTML = '<iframe src="' + esc(m.url) + '" title="' + esc(name) + '"></iframe>';
    } else if (kind === 'audio') {
      body.innerHTML = '<audio controls style="width:100%" src="' + esc(m.url) + '"></audio>';
    } else if (kind === 'video') {
      body.innerHTML = '<video controls style="max-width:100%;max-height:70vh" src="' + esc(m.url) + '"></video>';
    } else if (kind === 'text' || kind === 'css' || kind === 'script') {
      body.innerHTML = '<pre>加载中…</pre>';
      fetch(m.url, { credentials:'same-origin', headers:{ 'X-WB-Role':'student' } })
        .then(function (r) { return r.ok ? r.text() : '（读取失败）'; })
        .then(function (txt) { var pre = body.querySelector('pre'); if (pre) pre.textContent = txt; })
        .catch(function () { var pre = body.querySelector('pre'); if (pre) pre.textContent = '（读取失败，请点新窗口查看）'; });
    } else {
      body.innerHTML = '<div class="qm-preview-note">该格式通常不直接在浏览器内预览。<br>'
        + '可点右上角「新窗口 / 下载」查看或保存到本地。</div>';
    }
    function close() {
      document.removeEventListener('keydown', onKey);
      if (wrap.parentNode) wrap.parentNode.removeChild(wrap);
    }
    function onKey(e) { if (e.key === 'Escape') close(); }
    wrap.querySelector('[data-qmclose]').onclick = close;
    wrap.onclick = function (e) { if (e.target === wrap) close(); };
    document.addEventListener('keydown', onKey);
  }

  /* 2026-12-19：打开某个网页素材 —— 只在预览区渲染它，绝不改动左边代码。
     早期版本把素材代码读进编辑器、返回时再恢复，一旦连续打开几个网页或中途
     发生重渲染，恢复出来的就是「不知道哪里来的页面代码」。现在改成纯预览：
     编辑器永远是学生自己的作品，点「返回主页面」重新 renderPreview 即可。 */
  function quizOpenFile(target, readonly) {
    if (!target || !target.url) return;
    var seq = ++renderSeq;
    fetch(target.url, { credentials: 'same-origin',
                        headers: { 'X-WB-Role': 'student' } })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        var ct = r.headers.get('content-type') || '';
        if (/application\/json/.test(ct)) throw new Error('素材不存在');
        return r.text();
      })
      .then(function (txt) {
        if (seq !== renderSeq) return null;
        var doc = quizFontAutoMatch(quizResolveMaterialRefs(String(txt || '')));
        return inlineQuizImages(doc).then(function (d) { return d; });
      })
      .then(function (doc) {
        if (doc == null || seq !== renderSeq) return;
        var shown = target.name || '网页素材.html';
        S.pvFile = shown;
        /* 只换预览 iframe 的 srcdoc，不碰 edHtml / edCss / 文件名标签 */
        var done = false;
        function fin() {
          if (done || seq !== renderSeq) return;
          done = true;
          pv.removeEventListener('load', fin);
          try { hookPreview(); } catch (e) {}
          measure();
        }
        pv.addEventListener('load', fin);
        pv.srcdoc = doc;
        setTimeout(fin, 1800);
        /* 地址栏 / 当前文件标签显示正在预览的素材 */
        var cf = $('#pvCurFile');
        if (cf) { cf.textContent = '📄 ' + shown; cf.className = 'pv-cur-file on';
                  cf.title = '当前预览的网页素材：' + shown; }
        var back = $('#pvBack');
        if (back) back.className = 'btn ghost sm on';
        var urlTxt = $('#pvUrlTxt');
        if (urlTxt) urlTxt.textContent = '本地预览 · ' + String(shown).split('/').pop();
        var urlBox = $('#pvUrl');
        if (urlBox) urlBox.title = '当前预览：' + shown + '（不是你的作品代码，点「返回主页面」继续编辑）';
      })
      .catch(function (e) {
        toast('打开网页素材失败：' + ((e && e.message) || '请重试'), 'err');
      });
  }
  function openQuizMaterialPanel() {
    var panel = $('#imgPanel');
    if (!panel || panel.classList.contains('open')) return;
    panel.classList.add('open');
    panel.setAttribute('aria-hidden', 'false');
    var kb = $('#kbPanel');
    if (kb && kb.classList.contains('open')) {
      kb.classList.remove('open');
      kb.setAttribute('aria-hidden', 'true');
    }
  }

  function boot() {
    initPvHead();
    syncTheme();
    watchTheme();
    /* 教师练习模式（2.0.40）：/design/student.html?mode=teacher&practice=1
       顶栏多一个「返回设置」，提交按钮换成「导出图片」，进度存教师自己的草稿。
       进练习页时还要告诉外层把 iframe 恢复成视口高度（设置页会把它撑长）。 */
    /* 测验网页题入口：?pub=<发布号>&qid=<题号> */
    var _pub = (new URLSearchParams(location.search || '')).get('pub');
    var _qid = (new URLSearchParams(location.search || '')).get('qid');
    var _view = (new URLSearchParams(location.search || '')).get('view');
    if (_pub && _qid) {
      S.quiz = { pub: _pub, qid: _qid,
                 view: String(_view || '') === '1' };
      applyQuizUi();   // 测验网页题：隐藏无关功能，按钮改「素材 / 完成题目」
      var bs = $('#brandSub');
      if (bs) bs.textContent = S.quiz.view
        ? '测验网页题 · 提交后只读查看'
        : '测验网页题 · 完成代码后点「完成题目」';
    }
    S.practice = /[?&]practice=1/.test(location.search || '') && !S.quiz;
    if (S.practice) {
      var back = $('#btnBack');
      if (back) {
        back.hidden = false;
        back.onclick = function () { location.href = '/design/teacher.html'; };
      }
      var sub = $('#brandSub');
      if (sub) sub.textContent = '教师练习 · 进度自动保存';
      var bt = $('#btnSubmit');
      if (bt) {
        bt.textContent = '导出图片';
        bt.title = '把当前预览导成 PNG 存到下载文件夹';
      }
      try {
        if (window.parent && window.parent !== window) {
          window.parent.postMessage({ type: 'wb-design-fit' }, '*');
        }
      } catch (e) {}
    }
    fillTemplates();
    bindEditors();
    bindPreviewSync();
    loadSplit();
    bindSplit();
    bindKb();
    kbRender();
    bindImg();
    $('#btnKb').classList.add('ghost');

    $('#btnSave').onclick = function () { saveDraft(true); };
    $('#btnSubmit').onclick = function () { (S.practice ? exportPng() : submitWork()); };
    /* 测验网页题：编辑过程中每 15 秒 / 离开页面时轻量回传 HTML，
       保证「返回答卷再回来」看到的是最新内容（渲染图仍以完成题目为准）。 */
    if (S.quiz && !S.quiz.view) {
      setInterval(function () {
        if (!S.dirty || S.demo || S.role !== 'student' || S.webVoidLocked) return;
        /* 防重交锁：先问服务端有没有新的作废时间戳，有就锁定、清标记、回模板。 */
        api('/api/v2/quiz/web-void?pub=' + encodeURIComponent(S.quiz.pub)
            + '&qid=' + encodeURIComponent(S.quiz.qid))
          .then(function (v) {
            if (v && v.ok && Number(v.void_ts || 0) > Number(S.webVoidBase || 0)) {
              S.webVoidLocked = true;
              try {
                var _w = ((S.me && S.me.student_no)||'') + '|' + ((S.me && S.me.name)||'') || 'anon';
                localStorage.removeItem('wb_web_done_' + S.quiz.pub + '_' + S.quiz.qid + '_' + _w);
              } catch (e) {}
              try { toast('老师已删除本次提交，请返回答卷页重新进入测验', 'err'); } catch (e) {}
              return;
            }
            quizSaveLight(false);
          })
          .catch(function () { quizSaveLight(false); });
      }, 15000);
      window.addEventListener('pagehide', function () {
        if (S.dirty && !S.demo && S.role === 'student') quizSaveLight(true);
      });
    }

    /* 窗口变化时两头都要重算：宽度决定缩放，高度决定「画布至少撑多高」。
       只调 fit() 不重算撑满高度，拖窗口后下沿会留着一条空白。 */
    window.addEventListener('resize', function () {
      var d = pv.contentDocument;
      if (d && d.body) measure();
      else fit();
    });
    /* 不做 beforeunload 拦截：每次刷新预览都会换掉 iframe 文档，
       个别浏览器会因此弹「是否离开」——学生每打几个字就被问一次，很烦。
       改为「每 90 秒静默存一次」，真丢了也只丢一小段。 */
    /* 每 90 秒静默存一次：机房电脑说关就关，别让一节课白写 */
    S.autoTimer = setInterval(function () {
      if (S.dirty && !S.demo) saveDraft(false);
    }, 90000);

    if (S.quiz) { bootQuiz(); return; }   // 测验网页题：走测验同步引导
    api('/api/v2/design/me' + (S.practice ? '?practice=1' : '')).then(function (j) {
      if (!j.ok) throw new Error(j.msg || '读取失败');
      applyCfg(j.cfg);
      S.role = j.role || null;
      /* 学生 = 自己的草稿；教师练习 = 教师自己的草稿。两条路共用同一段恢复逻辑 */
      if (j.role === 'student' || j.practice) {
        S.me = j.me || null;
        S.draft = j.draft || null;
        S.last = j.last || null;
        S.used = (typeof j.used === 'number') ? j.used : 0;   // 已交几版（2.0.53）
        var d = j.draft || {};
        if ((d.html || '').trim() || (d.css || '').trim()) {
          edHtml.value = docOf(d.html, d.css);
          /* 老草稿的 css 已经被 docOf 并进 <style>，隐藏框清空，别让同一份样式存两遍 */
          edCss.value = /<!DOCTYPE|<html[\s>]/i.test(String(d.html || '')) ? '' : (d.css || '');
        } else {
          edHtml.value = docOf(TPL.blank.html, TPL.blank.css);
          edCss.value = '';
        }
        /* 显示设置：老师练习默认高亮（看得清结构），学生默认普通文本 */
        applyMode(d.mode || (S.practice ? 'hl' : 'plain'));
        if (d.width) { S.width = Number(d.width) || S.width; paintDevSeg(); }
        /* 草稿里带了保存时间：恢复后状态栏直接显示「已保存 HH:MM」，
           而不是「未保存」——学生/老师看到会有「我上次白写了」的错觉。 */
        if (d.updated) S.lastSavedAt = Number(d.updated) || 0;
        paintQuota();
        if (S.practice) {
          toast('练习模式：改完自动保存，下次进来接着写');
        } else if (!S.cfg.enabled) {
          toast('老师还没有开启网页，可以先自己练练', 'err');
        } else if (!S.cfg.allow_submit) {
          toast('老师暂未开放提交，先写并保存草稿');
        }
      } else {
        // 教师预览 / 未登录：给一份示例，能看能玩，不保存不提交
        S.demo = true;
        S.role = S.role || 'guest';
        edHtml.value = docOf(TPL.blank.html, TPL.blank.css);
        edCss.value = '';   // 样式已在 docOf 里写进 <style>，这里不再重复
        applyMode(j.role === 'teacher' ? 'hl' : 'plain');
        $('#btnSubmit').disabled = true;
        $('#btnSave').disabled = true;
        setTimeout(function () {
          toast(j.role === 'teacher' ? '这是学生端的样子（教师预览，不保存不提交）'
                                     : '请从学生端登录后使用');
        }, 400);
      }
      paintStateBar();
      setDirty(false);
      paintCount();
      renderPreview();
      /* 预载「资料」素材表：让代码里手写的素材文件名、多网页链接在首次渲染时就能映射 */
      if (!S.quiz) loadAssets().then(function (arr) {
        if (arr && arr.length) renderPreview();
      });
    }).catch(function () {
      S.demo = true;
      S.role = 'guest';
      edHtml.value = docOf(TPL.blank.html, TPL.blank.css);
      edCss.value = '';
      applyMode('plain');
      $('#btnSubmit').disabled = true;
      $('#btnSave').disabled = true;
      paintStateBar();
      renderPreview();
      toast('连不上服务器，当前是本地练习模式', 'err');
    });

    paintHL();
    renderFoldGutter();
    // 预览区第一次量尺寸（iframe 还没内容时也要有个底）
    measure();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
