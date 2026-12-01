// Cloudflare Worker: прозрачный прокси к Bot API Telegram.
// Запрос https://<worker>.workers.dev/bot<TOKEN>/<method> → api.telegram.org.
// Токен передаётся только в пути URL и нигде не сохраняется.
export default {
  async fetch(request) {
    const url = new URL(request.url);
    // Разрешаем только пути Bot API: /bot... и /file/bot...
    if (!url.pathname.startsWith("/bot") && !url.pathname.startsWith("/file/bot")) {
      return new Response("ok", { status: 200 });
    }
    const target = "https://api.telegram.org" + url.pathname + url.search;
    return fetch(new Request(target, request));
  },
};
