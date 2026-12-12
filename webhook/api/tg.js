// Приёмник Telegram для бота тендеров (Vercel). Мгновенно отвечает на нажатие кнопки, кладёт само нажатие
// зашифрованным в ветку inbox репозитория и запускает короткий прогон бота (режим cmd), который обновляет карточку.
// В main ничего не пишет. Пока бот не переключён режимом webhook, Telegram сюда ничего не шлёт.
const crypto = require("crypto");

const REPO = process.env.GITHUB_REPO || "Lewandovski09/Solaris-tenders";

function gh(path, method, body) {
  return fetch("https://api.github.com/repos/" + REPO + path, {
    method,
    headers: {
      Authorization: "Bearer " + process.env.GITHUB_TOKEN,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
      "User-Agent": "solaris-tenders-webhook",
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

// Файл inbox: iv (hex), base64 (AES-256-CBC, ключ sha256(INBOX_KEY)), HMAC-SHA256 от «iv\nbase64» (ключ sha256("mac:"+INBOX_KEY)).
// Читает tenders.py: read_inbox.
function encode(obj, key) {
  const iv = crypto.randomBytes(16).toString("hex");
  const c = crypto.createCipheriv("aes-256-cbc", crypto.createHash("sha256").update(key).digest(), Buffer.from(iv, "hex"));
  const body = Buffer.concat([c.update(JSON.stringify(obj), "utf8"), c.final()]).toString("base64");
  const mac = crypto.createHmac("sha256", crypto.createHash("sha256").update("mac:" + key).digest())
    .update(iv + "\n" + body).digest("hex");
  return iv + "\n" + body + "\n" + mac + "\n";
}

// Не больше 30 событий в минуту с одного чата (память тёплого экземпляра Vercel, примерно)
const seenAt = new Map();
function flooding(chat) {
  const now = Date.now();
  const list = (seenAt.get(chat) || []).filter((x) => now - x < 60000);
  list.push(now);
  seenAt.set(chat, list);
  if (seenAt.size > 5000) seenAt.clear();
  return list.length > 30;
}

// Что передаём боту. Каждое событие стоит коммита в ветку inbox и запуска на GitHub, поэтому только то,
// на что бот реально отвечает: кнопки и сообщения группы сотрудников (команды, ответы файлом на карточку) и /id.
function wanted(upd, staffChat) {
  const cq = upd.callback_query;
  const msg = upd.message || {};
  const chat = String(cq ? ((cq.message || {}).chat || {}).id : (msg.chat || {}).id);
  const text = String(msg.text || "").trim();
  if (cq) return chat === staffChat ? chat : null;
  if (/^\/id(@\S+)?$/.test(text)) return chat;
  if (chat !== staffChat) return null;
  if (text.startsWith("/") && text.length <= 300) return chat;
  if (msg.document && msg.reply_to_message) return chat;
  return null;
}

async function waiting() {
  for (const status of ["pending", "queued", "waiting"]) {
    try {
      const r = await gh("/actions/workflows/tenders.yml/runs?per_page=1&status=" + status, "GET");
      if (r.ok && ((await r.json()).total_count || 0) > 0) return true;
    } catch (e) { /* не знаем — запускаем */ }
  }
  return false;
}

module.exports = async (req, res) => {
  if (req.method !== "POST") return res.status(200).send("ok");
  const key = process.env.INBOX_KEY || "";
  if (!key || !process.env.GITHUB_TOKEN) return res.status(500).send("not configured");
  const want = crypto.createHash("sha256").update("tg:" + key).digest("hex");
  const got = String(req.headers["x-telegram-bot-api-secret-token"] || "");
  if (got.length !== want.length || !crypto.timingSafeEqual(Buffer.from(got), Buffer.from(want)))
    return res.status(403).send("forbidden");

  const upd = req.body || {};
  if (!Number.isInteger(upd.update_id)) return res.status(200).send("skip");
  const cq = upd.callback_query;
  const chat = wanted(upd, String(process.env.TELEGRAM_CHAT_ID || ""));
  if (!chat) return res.status(200).send("skip");
  if (flooding(chat)) {
    return cq ? res.status(200).json({ method: "answerCallbackQuery", callback_query_id: cq.id, text: "Слишком часто, попробуйте через минуту" })
              : res.status(200).send("skip: flood");
  }

  const put = await gh("/contents/inbox/" + upd.update_id + ".txt", "PUT", {
    message: "inbox",
    branch: "inbox",
    content: Buffer.from(encode(upd, key)).toString("base64"),
  });
  // 422 — такой файл уже есть (Telegram повторил то же событие)
  if (!put.ok && put.status !== 422) return res.status(502).send("store failed " + put.status);
  // Уже есть запуск в очереди — он сам прочитает inbox. Новый запуск вытеснил бы его из очереди
  // (GitHub держит в группе concurrency только один ожидающий), а это может быть обычная проверка по расписанию.
  if (!(await waiting())) {
    const run = await gh("/actions/workflows/tenders.yml/dispatches", "POST", { ref: "main", inputs: { mode: "cmd" } });
    if (!run.ok) return res.status(502).send("dispatch failed " + run.status);
  }
  // Telegram разрешает ответить на webhook одним вызовом API: сразу убираем «часики» на кнопке
  if (cq) {
    const vote = /^v:/.test(String(cq.data || ""));
    return res.status(200).json({ method: "answerCallbackQuery", callback_query_id: cq.id,
                                  text: vote ? "Голос принят, обновлю карточку за минуту" : "⏳ Секунду…" });
  }
  return res.status(200).send("ok");
};
module.exports.encode = encode;
module.exports.wanted = wanted;
module.exports.waiting = waiting;
