/* Incremental colorized log renderer shared by the task page and job detail page. */
(function (global) {
  'use strict';

  const LEVEL_RE = /\[(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|CRIT|FATAL)\s*\]/;
  const LEVEL_CLASS = {
    DEBUG: 'debug', INFO: 'info', WARN: 'warn', WARNING: 'warn',
    ERROR: 'error', FATAL: 'crit', CRIT: 'crit', CRITICAL: 'crit',
  };
  const SEPARATOR_RE = /^[\s=~*_#\-–—]+$/;
  // 行首连续的 [模块] 标签，用于加粗突出，颜色仍跟随所在行的级别
  const LEAD_TAG_RE = /^(?:\[[^\[\]]*\]\s*)+/;
  // Strip terminal ANSI escape codes (some task logs carry SGR color codes like \x1b[32m...\x1b[0m)
  const ANSI_RE = /\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x00-\x08\x0b-\x1a\x1c-\x1f\x7f]/g;
  function stripANSI(text) { return text.replace(ANSI_RE, ''); }
  const TITLE_SEP_RE = /^([=~*_#\-]{2,})\s+(.+?)\s+\1$/;
  const HARD_ERROR_RE = /(Traceback \(most recent call last\)|Exception:|\w*Error:|错误|失败)/;
  const WARNING_HINT_RE = /(?:^|\s)\w*(?:Warning|Warning):/;

  // 任务子进程的进度标记行（shared/utils/progress.py 输出）：不进日志流，
  // 交给页面回调 LogTail.onProgress(data) 更新标题栏计数。
  const PROGRESS_PREFIX = '##PROGRESS##';
  const PROGRESS_RE = /^##PROGRESS##\s*(\{.*\})\s*$/;

  function parseProgress(text) {
    const m = PROGRESS_RE.exec(text);
    if (!m) return null;
    try { return JSON.parse(m[1]); } catch (_) { return null; }
  }

  function span(cls, text) {
    const el = document.createElement('span');
    if (cls) el.className = cls;
    el.textContent = text;
    return el;
  }

  function colorInto(container, text) {
    container.className = 'log-line';
    text = stripANSI(text);
    container.replaceChildren();
    if (!text) return;
    const match = LEVEL_RE.exec(text);
    if (match) {
      const cls = LEVEL_CLASS[match[1].trim()] || 'info';
      container.classList.add('log-line-' + cls);
      const start = text.indexOf(match[0]);
      if (start > 0) container.appendChild(span('log-dim', text.slice(0, start)));
      container.appendChild(span('log-level log-level-' + cls, match[0]));
      const rest = text.slice(start + match[0].length);
      if (rest) appendMessage(container, rest);
      return;
    }
    if (SEPARATOR_RE.test(text)) {
      container.classList.add('log-line-sep');
      container.appendChild(span('log-dim', text));
      return;
    }
    const titleSep = TITLE_SEP_RE.exec(text);
    if (titleSep) {
      container.classList.add('log-line-sep');
      container.appendChild(span('log-dim', titleSep[1] + ' '));
      container.appendChild(span('log-msg', titleSep[2]));
      container.appendChild(span('log-dim', ' ' + titleSep[1]));
      return;
    }
    if (WARNING_HINT_RE.test(text)) {
      container.classList.add('log-line-warn');
      container.appendChild(span('log-msg', text));
      return;
    }
    if (HARD_ERROR_RE.test(text)) {
      container.classList.add('log-line-error');
      container.appendChild(span('log-msg', text));
      return;
    }
    container.appendChild(span('log-msg', text));
  }

  function appendMessage(container, rest) {
    // 级别后的前缀是 "<通道> <文件名>:<行号> - "，文件名段可选（旧日志只有通道）。
    const chan = /^(\s*\S+)(\s+\S+\.\w+:\d+)?\s-\s([\s\S]*)$/.exec(rest);
    let msg = rest;
    if (chan) {
      container.appendChild(span('log-dim', chan[1]));
      // 出问题时最先要看的就是文件和行号，比通道名亮一档，方便扫。
      if (chan[2]) container.appendChild(span('log-src', chan[2]));
      container.appendChild(span('log-dim', ' - '));
      msg = chan[3];
    }
    const indent = /^\s+/.exec(msg);
    if (indent) {
      container.appendChild(span('log-msg', indent[0]));
      msg = msg.slice(indent[0].length);
    }
    // \u6b63\u6587\u989c\u8272\u4e00\u5f8b\u7531\u6240\u5728\u884c\u7684\u65e5\u5fd7\u7ea7\u522b\u51b3\u5b9a\uff0c\u53ea\u628a\u884c\u9996 [\u6a21\u5757] \u52a0\u7c97\u3002
    // \u65e9\u5148\u6309\u5173\u952e\u8bcd\uff08\u6210\u529f/\u5931\u8d25/URL/[n/m]\uff09\u9010\u4e2a\u67d3\u8272\uff0c\u4e00\u884c\u80fd\u51fa\u73b0\u56db\u4e94\u79cd\u989c\u8272\uff0c\u53cd\u800c\u770b\u4e0d\u51fa\u8f7b\u91cd\u3002
    const tag = LEAD_TAG_RE.exec(msg);
    if (tag) {
      container.appendChild(span('log-tag', tag[0]));
      msg = msg.slice(tag[0].length);
    }
    if (msg) container.appendChild(span(indent && !tag ? 'log-msg log-sub' : 'log-msg', msg));
  }

  function stateFor(pre) {
    if (!pre._logTailState) pre._logTailState = {buf: '', open: null};
    return pre._logTailState;
  }

  function appendLine(pre, text) {
    const el = span('log-line', '');
    colorInto(el, text);
    pre.appendChild(el);
    pre.appendChild(document.createTextNode('\n'));
  }

  function append(pre, chunk) {
    if (!chunk) return;
    const s = stateFor(pre);
    const segs = (s.buf + chunk).split('\n');
    s.buf = segs.pop();
    segs.forEach((line) => {
      const progress = parseProgress(line);
      if (progress !== null) {
        // 半截标记行可能已临时渲染，先移除占位。
        if (s.open) { s.open.remove(); s.open = null; }
        if (typeof global.LogTail.onProgress === 'function') global.LogTail.onProgress(progress);
        return;
      }
      if (s.open) {
        colorInto(s.open, line);
        s.open.insertAdjacentText('afterend', '\n');
        s.open = null;
      } else {
        appendLine(pre, line);
      }
    });
    const whole = parseProgress(s.buf);
    if (whole !== null) {
      // 日志尾部不带换行（eof）时，完整的进度标记行也要触发回调。
      if (s.open) { s.open.remove(); s.open = null; }
      s.buf = '';
      if (typeof global.LogTail.onProgress === 'function') global.LogTail.onProgress(whole);
      return;
    }
    if (s.buf.startsWith(PROGRESS_PREFIX)) {
      // 半截进度标记：不渲染占位，等下一块补全后再统一处理。
      if (s.open) { s.open.remove(); s.open = null; }
      return;
    }
    if (s.open) colorInto(s.open, s.buf);
    else if (s.buf !== '') {
      s.open = span('log-line', '');
      pre.appendChild(s.open);
      colorInto(s.open, s.buf);
    }
  }

  function clear(pre) {
    const s = stateFor(pre);
    s.buf = '';
    s.open = null;
    pre.replaceChildren();
  }

  global.LogTail = {append, clear, onProgress: null};
})(window);
