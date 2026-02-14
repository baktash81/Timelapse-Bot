(function () {
  if (window.location.origin !== 'https://yt-login.baktashans.com') return;

  window.addEventListener('message', function (ev) {
    if (ev.source !== window || ev.data?.type !== 'TIMELAPSE_BOT_SEND_COOKIES') return;
    var token = ev.data.token;
    if (!token) {
      window.postMessage({ type: 'TIMELAPSE_BOT_COOKIES_RESULT', ok: false, error: 'Missing token' }, window.location.origin);
      return;
    }
    chrome.runtime.sendMessage({ action: 'SEND_COOKIES', token: token }, function (response) {
      if (chrome.runtime.lastError) {
        window.postMessage({
          type: 'TIMELAPSE_BOT_COOKIES_RESULT',
          ok: false,
          error: 'Extension error. Try reloading the extension or see install instructions.',
        }, window.location.origin);
        return;
      }
      window.postMessage({
        type: 'TIMELAPSE_BOT_COOKIES_RESULT',
        ok: response && response.ok,
        error: response && response.error,
      }, window.location.origin);
    });
  });
})();
