const API_ORIGIN = 'https://yt-login.baktashans.com';

function cookiesToNetscape(cookies) {
  const lines = ['# Netscape HTTP Cookie File'];
  for (const c of cookies) {
    const domain = c.domain.startsWith('.') ? c.domain.slice(1) : c.domain;
    const flag = 'TRUE';
    const path = c.path || '/';
    const secure = c.secure ? 'TRUE' : 'FALSE';
    const exp = c.expirationDate ? Math.floor(c.expirationDate) : 0;
    const name = c.name;
    const value = c.value || '';
    lines.push([domain, flag, path, secure, exp, name, value].join('\t'));
  }
  return lines.join('\n');
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.action !== 'SEND_COOKIES') {
    sendResponse({ ok: false, error: 'unknown action' });
    return true;
  }
  const token = msg.token;
  if (!token) {
    sendResponse({ ok: false, error: 'missing token' });
    return true;
  }
  chrome.cookies.getAll({ domain: '.youtube.com' }, (cookies) => {
    if (!cookies || cookies.length === 0) {
      sendResponse({ ok: false, error: 'No YouTube cookies found. Log in at youtube.com in this browser first.' });
      return;
    }
    const netscape = cookiesToNetscape(cookies);
    fetch(`${API_ORIGIN}/api/yt-cookies`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token, cookies: netscape }),
    })
      .then(function (r) {
        return r.text().then(function (text) {
          var trimmed = text.trim();
          if (trimmed.charAt(0) === '<') {
            var msg = 'Server returned an error page (status ' + r.status + '). ';
            if (r.status === 520) msg += '520 = Cloudflare could not reach your server. Restart the bot on the server and try again.';
            else msg += 'Is the bot running? Restart the bot and try again.';
            return { ok: false, error: msg };
          }
          if (!r.ok) {
            if (trimmed.charAt(0) === '{') {
              try {
                var d = JSON.parse(text);
                return { ok: false, error: d.error || ('Error ' + r.status) };
              } catch (e) {
                return { ok: false, error: 'Server error ' + r.status + '.' };
              }
            }
            return { ok: false, error: 'Server error ' + r.status + '. Is the bot running?' };
          }
          if (trimmed.charAt(0) !== '{') {
            return { ok: false, error: 'Server sent invalid response. Is the bot running?' };
          }
          try {
            return JSON.parse(text);
          } catch (e) {
            return { ok: false, error: 'Invalid server response. Try again or use paste in the bot.' };
          }
        });
      })
      .then(function (data) {
        try {
          if (data && data.ok) sendResponse({ ok: true });
          else sendResponse({ ok: false, error: (data && data.error) || 'Server error' });
        } catch (e) {
          sendResponse({ ok: false, error: 'Something went wrong. Try reinstalling the extension.' });
        }
      })
      .catch(function (err) {
        var msg = err && err.message ? err.message : 'Network error.';
        if (msg.indexOf('Unexpected token') !== -1) {
          msg = 'Server returned HTML instead of JSON. Is the bot running? Remove and reinstall the extension (see install page).';
        }
        sendResponse({ ok: false, error: msg });
      });
  });
  return true;
});
