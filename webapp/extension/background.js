// Собирает cookies Avito (включая HttpOnly — иначе не переносится вход
// в аккаунт) и отправляет их парсеру. Раз в 15 минут сам, плюс по кнопке.
import { ADMIN_URL, TOKEN } from './config.js';

const SYNC_PERIOD_MINUTES = 15;

async function collectCookies() {
  // getAll по домену возвращает и HttpOnly — обычной странице они не видны
  const cookies = await chrome.cookies.getAll({ domain: 'avito.ru' });
  return cookies.map((c) => ({
    name: c.name,
    value: c.value,
    domain: c.domain,
    path: c.path,
    secure: c.secure,
    httpOnly: c.httpOnly,
    sameSite: c.sameSite,
    expirationDate: c.expirationDate,
  }));
}

export async function syncSession() {
  let result;
  try {
    const cookies = await collectCookies();
    if (!cookies.length) {
      result = { ok: false, message: 'В браузере нет cookies Avito — открой avito.ru' };
    } else {
      const response = await fetch(`${ADMIN_URL}/api/session/import`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          token: TOKEN,
          source: 'extension',
          user_agent: navigator.userAgent,
          cookies,
        }),
      });
      const data = await response.json().catch(() => ({}));
      result = {
        ok: response.ok && data.ok !== false,
        message: data.message || (response.ok ? 'Сессия отправлена' : `Ошибка ${response.status}`),
        info: data.info || null,
      };
    }
  } catch (error) {
    // самая частая причина — не поднят ssh-туннель до сервера
    result = { ok: false, message: `Парсер недоступен: ${error.message}` };
  }

  result.at = new Date().toISOString();
  await chrome.storage.local.set({ lastSync: result });
  chrome.action.setBadgeText({ text: result.ok ? '✓' : '!' });
  chrome.action.setBadgeBackgroundColor({ color: result.ok ? '#2e7d32' : '#c62828' });
  return result;
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create('sync', { periodInMinutes: SYNC_PERIOD_MINUTES, when: Date.now() + 1000 });
  syncSession();
});

chrome.runtime.onStartup.addListener(() => {
  syncSession();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === 'sync') syncSession();
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message === 'sync-now') {
    syncSession().then(sendResponse);
    return true;   // ответ придёт асинхронно
  }
  return false;
});
