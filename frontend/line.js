// LINE 登入，給需要知道「你是誰」的頁面共用。要先載入 /config.js。
//
//   const s = await FOMO_LINE.start();
//   s.status："off"（本機預覽或沒設定 LIFF）、"guest"（還沒登入）、"in"（已登入，有 name、picture）、"error"
//   FOMO_LINE.start({ autoLogin: false })  沒登入也不自動跳去登入（不登入也能用的頁面）
//   FOMO_LINE.init()                       只初始化 LIFF，不要求登入（網站首頁轉址用）
//   FOMO_LINE.login()                      去 LINE 登入，回來後停在同一頁
//   FOMO_LINE.request(method, path, body)  帶著登入身分呼叫 API；失敗丟出 Error（有 status）
//
// 名字和頭像只拿來顯示；伺服器只相信 ID token，不相信頁面自己說的身分。
window.FOMO_LINE = (() => {
  const { apiBase = "", liffId = "" } = window.FOMOLESS_CONFIG || {};
  const TRIED = "fomoless-login-tried";   // 自動登入只試一次，取消登入才不會一直被帶回登入頁

  function loadSdk() {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = "https://static.line-scdn.net/liff/edge/2/sdk.js";
      s.onload = resolve;
      s.onerror = () => reject(new Error("LIFF SDK 載入失敗"));
      document.head.append(s);
    });
  }

  function login() {
    liff.login({ redirectUri: location.href });
  }

  async function init() {
    await loadSdk();
    await liff.init({ liffId });
  }

  async function start({ autoLogin = true } = {}) {
    if (!apiBase || !liffId) return { status: "off" };
    try {
      await init();
      if (!liff.isLoggedIn()) {
        // 在 LINE 裡打開就直接登入；一般瀏覽器等使用者按按鈕
        if (autoLogin && /\bLine\//.test(navigator.userAgent) && !sessionStorage.getItem(TRIED)) {
          sessionStorage.setItem(TRIED, "1");
          login();
        }
        return { status: "guest" };
      }
      sessionStorage.removeItem(TRIED);
      const user = liff.getDecodedIDToken();
      if (!user) return { status: "error" };   // LIFF 沒有開 openid 權限
      return { status: "in", name: user.name || "", picture: user.picture || "" };
    } catch (e) {
      return { status: "error" };
    }
  }

  async function request(method, path, body) {
    const res = await fetch(apiBase + path, {
      method,
      headers: { Authorization: "Bearer " + liff.getIDToken(), ...(body && { "Content-Type": "application/json" }) },
      body: body && JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok) return data;
    // 登入一小時後過期。一般瀏覽器要先登出，下次登入才會拿到新的 token；LINE 裡重新打開頁面就會更新
    if (res.status === 401 && !liff.isInClient()) liff.logout();
    throw Object.assign(new Error(data.error?.message || "連線失敗，請稍後再試"), { status: res.status });
  }

  return { enabled: Boolean(liffId), init, start, login, request };
})();
