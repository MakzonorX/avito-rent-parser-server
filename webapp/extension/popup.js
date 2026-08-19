const button = document.getElementById('sync');
const status = document.getElementById('status');

function render(result) {
  if (!result) {
    status.textContent = 'Ещё не синхронизировали';
    status.className = 'status';
    return;
  }
  const time = result.at ? new Date(result.at).toLocaleTimeString('ru-RU') : '';
  let text = `${result.message}${time ? ` · ${time}` : ''}`;
  const info = result.info;
  if (info) {
    text += `\nCookies: ${info.count}`;
    if (info.ft_hours_left !== null && info.ft_hours_left !== undefined) {
      text += ` · ft ещё ${info.ft_hours_left} ч.`;
    }
    text += info.authenticated ? '\n✓ вход в аккаунт перенесён' : '\nсессия без входа в аккаунт';
  }
  status.textContent = text;
  status.style.whiteSpace = 'pre-line';
  status.className = `status ${result.ok ? 'ok' : 'fail'}`;
}

chrome.storage.local.get('lastSync').then((data) => render(data.lastSync));

button.addEventListener('click', async () => {
  button.disabled = true;
  status.textContent = 'Отправляю...';
  status.className = 'status';
  try {
    render(await chrome.runtime.sendMessage('sync-now'));
  } finally {
    button.disabled = false;
  }
});
