"""xAI（Grok）注册页 DOM 交互脚本。

集中存放注入页面的 JS。**这里的脚本只负责「找元素」和「判状态」，不负责
「填值」和「点击」**——那两件事交给 :mod:`shared.browser.human_input`
用真实键鼠事件完成。JS 赋值（`setValue` + 手工派发 InputEvent）虽然能骗过
React 受控组件，但没有 keydown/keyup 序列、鼠标也从不移动，是风控的强特征。

约定：``FIND_*`` 脚本一律返回 ``{node, text, state}`` 形状的对象（字段缺省为
null / 空串），由 Python 侧用 ``page.evaluate_handle`` 取回 ElementHandle。
判定类脚本仍返回基本类型。选择器优先级与状态字符串沿用参考项目
（grok-register-panel），便于对照排查。
"""

from __future__ import annotations

_VISIBLE = """
function isVisible(node) {
  if (!node) return false;
  const style = window.getComputedStyle(node);
  if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
  const rect = node.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
}
function usable(node) {
  return isVisible(node) && !node.disabled && !node.readOnly;
}
function actionable(node) {
  return isVisible(node) && !node.disabled && node.getAttribute('aria-disabled') !== 'true';
}
function labelOf(node) {
  return [
    node.innerText, node.textContent,
    node.getAttribute('aria-label'), node.getAttribute('title'),
    node.getAttribute('placeholder'), node.getAttribute('data-testid'),
    node.getAttribute('name'), node.getAttribute('id'),
    node.getAttribute('autocomplete'),
  ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
}
function found(node, text, state) {
  return { node: node || null, text: text || '', state: state || '' };
}
"""

EMAIL_SELECTOR = (
    'input[data-testid="email"], input[name="email"], input[type="email"],'
    ' input[autocomplete="email"], input[placeholder*="mail" i], input[aria-label*="mail" i]'
)
_TURNSTILE_PRESENT = (
    "document.querySelector('input[name=\"cf-turnstile-response\"]')"
    " || document.querySelector('iframe[src*=\"turnstile\"], div.cf-turnstile,"
    " [data-sitekey], script[src*=\"turnstile\"]')"
)

# Turnstile token 只写回隐藏 input，页面自行随表单提交；长度 < 80 视为未通过。
TOKEN = """() => {
  try {
    const byInput = String((document.querySelector(
      'input[name="cf-turnstile-response"]') || {}).value || '').trim();
    if (byInput) return byInput;
    if (window.turnstile && typeof turnstile.getResponse === 'function') {
      return String(turnstile.getResponse() || '').trim();
    }
  } catch (e) {}
  return '';
}"""

FIND_COOKIE_DISMISS = "() => {" + _VISIBLE + """
  const oneTrust = document.querySelector(
    '#onetrust-accept-btn-handler, #accept-recommended-btn-handler');
  if (oneTrust) return found(oneTrust, 'OneTrust');
  for (const b of document.querySelectorAll('button, a, [role="button"]')) {
    const t = (b.innerText || b.textContent || '').trim().toLowerCase();
    if (t === 'accept all' || t === 'accept' || t === 'agree'
        || t === 'allow all' || t === '同意' || t === '全部接受' || t === '接受') {
      return found(b, 'generic:' + t);
    }
  }
  return found(null);
}"""

HAS_EMAIL_FORM = "() => {" + _VISIBLE + """
  return Array.from(document.querySelectorAll('""" + EMAIL_SELECTOR + """')).some(usable);
}"""

SHELL_READY = "() => {" + _VISIBLE + """
  const inputs = Array.from(document.querySelectorAll('input, textarea')).filter(isVisible);
  const actions = Array.from(document.querySelectorAll('button, a, [role="button"]')).filter(actionable);
  return inputs.length + actions.length > 0;
}"""

HAS_PROFILE_FORM = "() => {" + _VISIBLE + """
  const given = document.querySelector('input[data-testid="givenName"], input[name="givenName"], input[autocomplete="given-name"]');
  const family = document.querySelector('input[data-testid="familyName"], input[name="familyName"], input[autocomplete="family-name"]');
  const secret = document.querySelector('input[data-testid="password"], input[name="password"], input[type="password"]');
  return !!(given && family && secret);
}"""

# 注册首页的「使用邮箱注册」入口。data-testid 不随页面语言变化，优先级最高。
FIND_EMAIL_ENTRY = "() => {" + _VISIBLE + """
  function score(node) {
    const testid = (node.getAttribute('data-testid') || '').toLowerCase();
    if (testid.includes('email') && (testid.includes('signup') || testid.includes('continue') || testid.includes('register'))) return 100;
    const compact = labelOf(node).replace(/\\s+/g, '');
    const lower = compact.toLowerCase();
    if (compact.includes('使用邮箱注册') || compact.includes('メールで登録')) return 100;
    if (lower.includes('signupwithemail')) return 95;
    if (lower.includes('continuewithemail')) return 90;
    if (lower.includes('registrateconcorreo') || lower.includes('regístrateconcorreo')) return 95;
    if (lower.includes('inscrireavecl')) return 95;
    if (lower.includes('mite-mailregistrieren') || lower.includes('mitemailregistrieren')) return 95;
    if (lower.includes('inscreversecomemail') || lower.includes('inscrever-secomemail')) return 95;
    if (lower.includes('registraticonemail')) return 95;
    if (lower.includes('email') && /sign|continue|use|with|registr|inscr|regíst|regist/.test(lower)) return 80;
    if (lower.includes('correo') && /registr|regíst/.test(lower)) return 80;
    if (lower === 'email' || lower.includes('邮箱')) return 70;
    return 0;
  }
  const best = Array.from(document.querySelectorAll('button, a, [role="button"]'))
    .filter(actionable)
    .map((node) => ({ node, score: score(node), text: labelOf(node) }))
    .filter((item) => item.score > 0)
    .sort((a, b) => b.score - a.score)[0];
  if (!best) return found(null);
  return found(best.node, best.text || 'clicked');
}"""

# state: '' 找到输入框 / 'not-ready' 页面有交互元素但没输入框 / 'blank' 页面壳是空的
FIND_EMAIL_INPUT = "() => {" + _VISIBLE + """
  function candidates() {
    const list = Array.from(document.querySelectorAll('""" + EMAIL_SELECTOR + """'));
    for (const node of document.querySelectorAll('input, textarea')) {
      const type = (node.getAttribute('type') || '').toLowerCase();
      if (['hidden', 'submit', 'button', 'checkbox', 'radio', 'file', 'search'].includes(type)) continue;
      const meta = labelOf(node).toLowerCase();
      if (/email|e-mail|mail|邮箱|电子邮件/.test(meta)) list.push(node);
    }
    return Array.from(new Set(list));
  }
  const input = candidates().find(usable) || null;
  if (input) return found(input, labelOf(input));
  const shell = Array.from(document.querySelectorAll('button, a, [role="button"]')).filter(actionable);
  return found(null, '', shell.length ? 'not-ready' : 'blank');
}"""

# 邮箱框内容是否已被浏览器接受（type=email 时还要过 checkValidity）
EMAIL_VALUE_OK = "(email) => {" + _VISIBLE + """
  const input = Array.from(document.querySelectorAll('""" + EMAIL_SELECTOR + """')).find(usable);
  if (!input) return false;
  if (String(input.value || '').trim() !== String(email || '').trim()) return false;
  const type = (input.getAttribute('type') || '').toLowerCase();
  return type !== 'email' || input.checkValidity();
}"""

# state: '' 找到提交按钮 / 'no-input' 邮箱框还没填 / 'fallback' 没有按钮，需走表单提交
FIND_EMAIL_SUBMIT = "() => {" + _VISIBLE + """
  const input = Array.from(document.querySelectorAll('""" + EMAIL_SELECTOR + """')).find(usable);
  if (!input || !String(input.value || '').trim()) return found(null, '', 'no-input');
  const button = Array.from(document.querySelectorAll(
    'button[type="submit"], button, [role="button"], input[type="submit"]'))
    .filter(actionable)
    .find((node) => {
      const text = labelOf(node).replace(/\\s+/g, '');
      const lower = text.toLowerCase();
      return /注册|继续|下一步|确认|登録/.test(text)
        || /signup|sign up|continue|next|createaccount|submit|registr|inscr/.test(lower);
    });
  if (button) return found(button, labelOf(button) || 'clicked');
  return found(null, '', 'fallback');
}"""

# 页面上没有可点的提交按钮时的兜底：直接触发表单 submit 或补一次 Enter。
SUBMIT_EMAIL_FALLBACK = "() => {" + _VISIBLE + """
  const input = Array.from(document.querySelectorAll('""" + EMAIL_SELECTOR + """')).find(usable);
  if (!input) return '';
  const form = input.closest('form');
  if (form) {
    if (form.requestSubmit) form.requestSubmit();
    else form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    return 'form-submit';
  }
  input.focus();
  for (const kind of ['keydown', 'keyup']) {
    input.dispatchEvent(new KeyboardEvent(kind, { key: 'Enter', code: 'Enter', bubbles: true, cancelable: true }));
  }
  return 'enter';
}"""

# 点击注册按钮 != 表单真正提交：CF 未过或页面卡住时点击无效果，邮件不会发出，
# 后续会空等验证码。必须确认页面已离开邮箱输入阶段。
EMAIL_PAGE_ADVANCED = "() => {" + _VISIBLE + """
  const codeInput = Array.from(document.querySelectorAll('input')).find((node) => {
    if (!isVisible(node)) return false;
    const type = (node.getAttribute('type') || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'checkbox', 'radio', 'file'].includes(type)) return false;
    const meta = labelOf(node).toLowerCase();
    return /code|otp|verif|验证|one-time/.test(meta)
      || (node.getAttribute('inputmode') || '').toLowerCase() === 'numeric'
      || node.getAttribute('autocomplete') === 'one-time-code';
  });
  if (codeInput) return true;
  return !Array.from(document.querySelectorAll('""" + EMAIL_SELECTOR + """')).some(usable);
}"""

# 验证码框有两种形态：单个聚合框，或每位一格的 OTP 分格框。
# 两种都只返回**第一个**待输入的框——分格框会在敲键后自动跳格，逐字符敲下去即可。
#
# 注意 `input.maxLength` 在缺省 maxlength 属性时返回 **-1**（HTML 规范里这个
# IDL 属性限定为非负数，缺省值是 -1），不是 0。写成 `node.maxLength || 6` 会
# 因为 -1 是真值而拿到 -1，把没有 maxlength 的聚合框整个否掉。
_CODE_HELPERS = """
function codeInputs() {
  return Array.from(document.querySelectorAll('input')).filter(usable);
}
function isOtpBox(node) {
  return Number(node.maxLength) === 1;
}
function looksLikeCodeField(node) {
  const type = String(node.getAttribute('type') || '').toLowerCase();
  if (['hidden', 'submit', 'button', 'checkbox', 'radio', 'file', 'email', 'password'].includes(type)) {
    return false;
  }
  const meta = labelOf(node).toLowerCase();
  const mode = String(node.getAttribute('inputmode') || '').toLowerCase();
  return /code|otp|verif|验证|one-time|コード|認証/.test(meta)
    || mode === 'numeric' || mode === 'text'
    || node.getAttribute('autocomplete') === 'one-time-code'
    || node.getAttribute('data-input-otp') === 'true'
    || node.getAttribute('name') === 'code';
}
function pickCodeInputs(length) {
  const inputs = codeInputs();
  const boxes = inputs.filter(isOtpBox);
  if (boxes.length >= (Number(length) || 1)) return { mode: 'boxes', nodes: boxes };
  const aggregate = inputs.find((node) => !isOtpBox(node) && looksLikeCodeField(node));
  if (aggregate) return { mode: 'aggregate', nodes: [aggregate] };
  return { mode: 'not-ready', nodes: [] };
}
"""

# state: 'aggregate' | 'boxes' | 'not-ready'
FIND_CODE_INPUT = "(length) => {" + _VISIBLE + _CODE_HELPERS + """
  const picked = pickCodeInputs(length);
  if (picked.mode === 'not-ready') return found(null, '', 'not-ready');
  return found(picked.nodes[0], labelOf(picked.nodes[0]), picked.mode);
}"""

CODE_VALUE = "(length) => {" + _VISIBLE + _CODE_HELPERS + """
  const picked = pickCodeInputs(length);
  return picked.nodes.map((x) => String(x.value || '')).join('').replace(/\\s+/g, '');
}"""

# 只在定位失败时调用：把页面上所有可见输入框的关键属性拍平成一行，
# 用来判断到底是选择器没覆盖，还是页面压根没渲染出验证码步骤。
DESCRIBE_INPUTS = "() => {" + _VISIBLE + """
  return Array.from(document.querySelectorAll('input')).map((node) => [
    'type=' + (node.getAttribute('type') || ''),
    'maxLength=' + node.maxLength,
    'inputmode=' + (node.getAttribute('inputmode') || ''),
    'autocomplete=' + (node.getAttribute('autocomplete') || ''),
    'name=' + (node.getAttribute('name') || ''),
    'visible=' + isVisible(node),
    'disabled=' + !!node.disabled,
    'readOnly=' + !!node.readOnly,
    'label=' + labelOf(node).slice(0, 40),
  ].join(' ')).join(' | ') || '(页面没有任何 input)';
}"""

FIND_CODE_SUBMIT = "() => {" + _VISIBLE + """
  const button = Array.from(document.querySelectorAll('button[type="submit"], button, [role="button"]'))
    .filter(actionable)
    .find((node) => {
      const text = labelOf(node).replace(/\\s+/g, '');
      const lower = text.toLowerCase();
      return /确认邮箱|继续|下一步|確認/.test(text)
        || /confirm|continue|next|confirmar|confirmer|bestätigen/.test(lower);
    });
  if (!button) return found(null, '', 'no-button');
  return found(button, labelOf(button) || 'clicked');
}"""

FIND_RESEND_CODE = "() => {" + _VISIBLE + """
  const button = Array.from(document.querySelectorAll('button, a, [role="button"]'))
    .filter(actionable)
    .find((node) => {
      const text = labelOf(node).replace(/\\s+/g, '');
      const lower = text.toLowerCase();
      return /重新发送|再次发送|再送/.test(text)
        || /resend|reenviar|renvoyer|erneut senden/.test(lower);
    });
  if (!button) return found(null);
  return found(button, labelOf(button) || 'resend');
}"""

# 三个字段一起返回：缺任意一个都算 not-ready，避免填一半就被判定成功。
FIND_PROFILE_FIELDS = "() => {" + _VISIBLE + """
  function pick(selector) {
    return Array.from(document.querySelectorAll(selector)).find(usable) || null;
  }
  const given = pick('input[data-testid="givenName"], input[name="givenName"], input[autocomplete="given-name"], input[aria-label*="名"]');
  const family = pick('input[data-testid="familyName"], input[name="familyName"], input[autocomplete="family-name"], input[aria-label*="姓"]');
  const secret = pick('input[data-testid="password"], input[name="password"], input[type="password"], input[autocomplete="new-password"]');
  if (!given || !family || !secret) return { given: null, family: null, secret: null, state: 'not-ready' };
  return { given, family, secret, state: '' };
}"""

# 资料页/最终页共用：Turnstile 未通过就不提交，否则会白点一次且表单被重置。
# state: '' 可提交 / 'wait-cloudflare:<token长度>' / 'no-submit'
FIND_PROFILE_SUBMIT = "() => {" + _VISIBLE + """
  const cfInput = document.querySelector('input[name="cf-turnstile-response"]');
  const present = """ + _TURNSTILE_PRESENT + """;
  if (present) {
    const token = String((cfInput && cfInput.value) || '').trim();
    if (token.length < 80) return found(null, '', 'wait-cloudflare:' + token.length);
  }
  const button = Array.from(document.querySelectorAll(
    'button[type="submit"], button, [role="button"], input[type="submit"]'))
    .filter(actionable)
    .find((node) => {
      const testid = (node.getAttribute('data-testid') || '').toLowerCase();
      if (/submit|signup|register|continue/.test(testid)) return true;
      const text = labelOf(node).replace(/\\s+/g, '');
      const lower = text.toLowerCase();
      return /完成注册|创建账户|登録/.test(text)
        || /signup|createaccount|registr|inscr|finalizar/.test(lower);
    });
  if (!button) return found(null, '', 'no-submit');
  return found(button, labelOf(button) || 'clicked');
}"""

# 资料提交后页面进入 redirect / Set-Cookie 链，此时导航会打断登录，必须只等不跳。
SIGNING_IN = """() => {
  const text = ((document.body && document.body.innerText) || '').replace(/\\s+/g, '');
  const lower = text.toLowerCase();
  return text.includes('您正在登录') || text.includes('正在登录')
    || lower.includes('signingyouin') || lower.includes('signingin')
    || lower.includes('logging in') || lower.includes('redirecting');
}"""

IS_FINAL_SIGNUP_PAGE = """() => {
  return Array.from(document.querySelectorAll('h1, h2, div, span')).some((el) => {
    const text = (el.textContent || '').replace(/\\s+/g, '');
    const lower = text.toLowerCase();
    return text.includes('完成注册') || lower.includes('completeyoursignup') || lower.includes('completesignup');
  });
}"""

# 只认「登录」密码表单：注册资料页也有 password 框，误判会把注册流程带偏。
HAS_SIGNIN_FORM = "() => {" + _VISIBLE + """
  const profileHint = Array.from(document.querySelectorAll(
    'input[data-testid="givenName"], input[name="givenName"], input[autocomplete="given-name"],'
    + ' input[data-testid="familyName"], input[name="familyName"], input[autocomplete="family-name"],'
    + ' input[autocomplete="new-password"]')).some(isVisible);
  if (profileHint) return false;
  const body = ((document.body && document.body.innerText) || '').slice(0, 1200).toLowerCase();
  if (/完成注册|complete your sign|create your account|sign up/.test(body)) return false;
  return !!Array.from(document.querySelectorAll(
    'input[type="password"], input[name="password"], input[autocomplete="current-password"]')).find(isVisible);
}"""

FIND_SIGNIN_FIELDS = "() => {" + _VISIBLE + """
  const email = Array.from(document.querySelectorAll('""" + EMAIL_SELECTOR + """')).find(usable) || null;
  const secret = Array.from(document.querySelectorAll(
    'input[type="password"], input[name="password"], input[autocomplete="current-password"]')).find(usable) || null;
  if (!secret) return { email: null, secret: null, button: null, state: 'not-ready' };
  const button = Array.from(document.querySelectorAll(
    'button[type="submit"], button, [role="button"], input[type="submit"]'))
    .filter(actionable)
    .find((node) => {
      const text = labelOf(node).replace(/\\s+/g, '');
      const lower = text.toLowerCase();
      return /登录|登入|继续|下一步/.test(text) || /signin|sign in|login|continue|next/.test(lower);
    }) || null;
  const emailFilled = !!(email && String(email.value || '').trim());
  return { email, secret, button, state: button ? (emailFilled ? 'email-filled' : '') : 'no-submit' };
}"""
