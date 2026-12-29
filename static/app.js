'use strict';

const $ = selector => document.querySelector(selector);
const form = $('#lookup');
const url = $('#url');
const find = $('#find');
const result = $('#result');
const quality = $('#quality');
let output = '';
const tabs = [...document.querySelectorAll('.settings-tabs button')];
function switchTab(tab) {
  for (const item of tabs) {
    item.setAttribute('aria-selected', String(item === tab));
    item.tabIndex = item === tab ? 0 : -1;
    $('#' + item.getAttribute('aria-controls')).hidden = item !== tab;
  }
  updateSelection();
}
for (const tab of tabs) {
  tab.onclick = () => switchTab(tab);
  tab.onkeydown = event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const next = event.key === 'Home' ? tabs[0] : event.key === 'End' ? tabs[1] : tabs.find(t => t !== tab);
    switchTab(next);
    next.focus();
  };
}
function updateSelection() {
  const source = analysis.formats[quality.selectedIndex];
  const target = output || source.ext;
  $('#chosen-quality').textContent = resolution(source);
  $('#chosen-format').textContent = target;
  for (const item of $('#outputs').children) {
    item.setAttribute('aria-pressed', String(item.value === target));
  }
  message('#format-note', target !== source.ext
    ? 'Исходный формат — ' + source.ext + '. После преобразования в ' + target + ' размер файла может измениться.'
    : $('#format-panel').hidden ? '' : 'Исходный формат · без дополнительной конвертации');
}
const download = $('#download');
const cover = $('#cover');
const save = $('#save');
const historyKey = 'universal-download:history';
let analysis = null;
let search = null;
let active = null;
let expiryTimer;
let records = readHistory();

function message(selector, text = '') {
  const block = $(selector);
  block.hidden = !text;
  block.textContent = text;
}

async function request(path, data, signal) {
  if (location.protocol === 'file:') {
    throw new Error('Для поиска видео запустите start.bat и откройте сайт в появившейся вкладке.');
  }
  let response;
  try {
    const params = data === undefined ? {} : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data)
    };
    response = await fetch('/api/' + path, { ...params, signal, cache: 'no-store' });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new Error('Нет связи с локальным сервером. Запустите start.bat и повторите попытку.');
  }
  if (response.status === 204) return;
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || 'Сервер не ответил. Повторите попытку.');
  return body;
}

function duration(seconds) {
  const digits = n => String(n).padStart(2, '0');
  return (seconds >= 3600 ? Math.floor(seconds / 3600) + ':' : '') +
    digits(Math.floor(seconds / 60) % 60) + ':' + digits(seconds % 60);
}

function size(format) {
  const mb = format.size / 1048576;
  const number = mb >= 1024 ? mb / 1024 : mb < 1 ? mb * 1024 : mb;
  const unit = mb >= 1024 ? ' ГБ' : mb < 1 ? ' КБ' : ' МБ';
  return (format.approximate ? '≈ ' : '') +
    number.toLocaleString('ru-RU', { maximumFractionDigits: number < 10 ? 2 : 1 }) + unit;
}

function resolution(f) {
  return f.quality ? f.quality + 'p' : 'Исходное';
}

function renderVideo(info) {
  analysis = info;
  $('#source').textContent = info.source;
  $('#author').textContent = info.author;
  $('#video-title').textContent = info.title;
  $('#video-title').title = info.title;
  message('#duration', info.duration ? duration(info.duration) : '');
  cover.hidden = true;
  cover.removeAttribute('src');
  if (info.thumbnail) cover.src = info.thumbnail;
  quality.replaceChildren(...info.formats.map(f => {
    const label = [resolution(f), f.ext];
    if (!f.sound) label.push('без звука');
    if (f.fps >= 50) label.push(f.fps + ' fps');
    if (f.size) label.push(size(f));
    const option = new Option(label.join(' · '), f.id);
    if (f.width && f.height) option.title = f.width + ' × ' + f.height;
    return option;
  }));
  output = '';
  $('#outputs').replaceChildren(...(info.outputs || [...new Set(info.formats.map(f => f.ext))]).map(ext => {
    const button = document.createElement('button');
    button.value = ext.toUpperCase();
    button.textContent = button.value === 'WEBM' ? 'WebM' : button.value;
    button.onclick = () => {
      output = button.value;
      resetResult();
      updateSelection();
    };
    return button;
  }));
  switchTab(tabs[0]);
  result.hidden = false;
  $('#status').textContent = info.title + '. Выберите качество видео.';
  quality.focus({ preventScroll: true });
  requestAnimationFrame(() => result.scrollIntoView({ block: 'nearest' }));
}
cover.onload = () => { cover.hidden = false; };
cover.onerror = () => { cover.hidden = true; };

function setSearching(enabled) {
  find.disabled = enabled;
  find.querySelector('span').textContent = enabled ? 'Ищем видео' : 'Найти видео';
  form.setAttribute('aria-busy', String(enabled));
}

function resetResult() {
  clearTimeout(expiryTimer);
  $('#ready').hidden = true;
  message('#issue');
  save.removeAttribute('href');
}

function edit() {
  search?.abort();
  search = null;
  analysis = null;
  setSearching(false);
  resetResult();
  message('#message');
  $('#status').textContent = '';
  url.removeAttribute('aria-invalid');
  result.hidden = true;
  $('#paste').hidden = !!url.value;
  $('#clear').hidden = !url.value;
}

url.addEventListener('input', edit);
$('#clear').onclick = () => {
  url.value = '';
  edit();
  url.focus();
};

$('#paste').onclick = async () => {
  try {
    const text = (await navigator.clipboard.readText()).trim();
    if (url.value || active) return;
    if (text) {
      url.value = text;
      edit();
    } else message('#message', 'В буфере обмена нет текста. Скопируйте ссылку на видео.');
  } catch {
    message('#message', matchMedia('(pointer: coarse)').matches ?
      'Нажмите и удерживайте поле, затем выберите «Вставить».' :
      'Вставьте ссылку с клавиатуры с помощью Ctrl + V или ⌘ + V.');
  }
  url.focus();
};

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (active || search) return;
  url.value = url.value.trim();
  edit();
  if (!url.value) {
    message('#message', 'Вставьте ссылку на видео с YouTube, X или TikTok.');
    url.setAttribute('aria-invalid', 'true');
    url.focus();
    return;
  }
  const task = new AbortController();
  search = task;
  setSearching(true);
  $('#status').textContent = 'Проверяем ссылку и доступные форматы.';
  try {
    const info = await request('inspect', { url: url.value }, task.signal);
    if (search === task) renderVideo(info);
  } catch (error) {
    if (search !== task) return;
    message('#message', error.message);
    $('#status').textContent = '';
    url.setAttribute('aria-invalid', 'true');
    url.focus();
  } finally {
    if (search === task) {
      search = null;
      setSearching(false);
    }
  }
});

quality.addEventListener('change', () => { resetResult(); updateSelection(); });
const steps = {
  waiting: 'Ожидаем своей очереди…',
  preparing: 'Подключаемся к площадке…',
  downloading: 'Загружаем видео',
  converting: 'Преобразуем видео…',
  finishing: 'Собираем файл…'
};

function progress(stage, percent) {
  const meter = $('progress');
  if (percent == null) meter.removeAttribute('value');
  else meter.value = percent;
  $('#stage').textContent = steps[stage] + (percent == null ? '' : ' · ' + percent + '%');
  if ($('#status').textContent !== steps[stage]) $('#status').textContent = steps[stage];
}

function setBusy(busy) {
  for (const control of [quality, download, url, find, $('#clear'), ...$('#outputs').children]) control.disabled = busy;
  download.querySelector('span').textContent = busy ? 'Готовим' : 'Скачать';
  $('#progress').hidden = !busy;
  $('#recent').disabled = busy;
  if (busy) {
    progress('preparing', null);
    $('#cancel').focus({ preventScroll: true });
    result.scrollIntoView({ block: 'nearest' });
  }
}

function cancelJob(id) {
  if (id) request('jobs/' + id + '/cancel', {}).catch(() => {});
}

$('#cancel').onclick = () => {
  if (!active) return;
  cancelJob(active.id);
  active = null;
  setBusy(false);
  $('#status').textContent = 'Подготовка отменена.';
  download.focus();
};

download.addEventListener('click', async () => {
  if (!analysis || active) return;
  const task = {};
  active = task;
  resetResult();
  setBusy(true);
  const format = analysis.formats.find(f => f.id === quality.value);
  try {
    const created = await request('jobs', { id: analysis.id, format: format.id, output: (output || format.ext).toLowerCase() });
    task.id = created.id;
    if (active !== task) return cancelJob(task.id);
    while (active === task) {
      const current = await request('jobs/' + task.id);
      if (active !== task) return;
      if (current.error) throw new Error(current.error);
      if (current.streaming && current.stage === 'downloading' && !task.streaming) {
        task.streaming = true;
        save.href = '/api/files/' + task.id;
        save.click();
      }
      if (current.stage === 'ready') {
        save.href = '/api/files/' + task.id;
        $('#file-info').textContent = 'Файл готов (' + size(current) + ').';
        $('#ready').hidden = false;
        expiryTimer = setTimeout(resetResult, 15 * 60 * 1000);
        $('#status').textContent = 'Файл готов к скачиванию.';
        if (!task.streaming) save.click();
        remember(analysis, format);
        break;
      }
      progress(current.stage, current.percent);
      await new Promise(resolve => setTimeout(resolve, task.streaming ? 750 : 300));
    }
  } catch (error) {
    if (active === task) {
      message('#issue', error.message);
      $('#status').textContent = '';
    }
  } finally {
    if (active === task) {
      active = null;
      setBusy(false);
      download.focus({ preventScroll: true });
      result.scrollIntoView({ block: 'nearest' });
    }
  }
});

function readHistory() {
  try {
    const data = JSON.parse(localStorage.getItem(historyKey) || '[]');
    return data.filter(item => item && typeof item.url === 'string').slice(0, 20);
  } catch { return []; }
}

function remember(info, format) {
  records = records.filter(record => record.url !== info.url);
  records.unshift({ title: info.title, url: info.url, source: info.source, resolution: resolution(format) + ' · ' + (output || format.ext) });
  records = records.slice(0, 20);
  try { localStorage.setItem(historyKey, JSON.stringify(records)); } catch {}
}

function renderHistory() {
  $('#empty').hidden = !!records.length;
  $('#forget').hidden = !records.length;
  $('#entries').replaceChildren(...records.map(item => {
    const entry = document.createElement('button');
    entry.className = 'entry';
    const title = document.createElement('strong');
    title.textContent = item.title;
    const description = document.createElement('small');
    description.textContent = item.source + ' · ' + item.resolution + ' · Найти снова';
    entry.append(title, description);
    entry.onclick = () => {
      $('#history').close();
      url.value = item.url;
      edit();
      form.requestSubmit();
    };
    return entry;
  }));
}

$('#forget').onclick = () => {
  records = [];
  try { localStorage.removeItem(historyKey); } catch {}
  renderHistory();
  $('#history .close').focus();
};

window.addEventListener('storage', event => {
  if (event.key === historyKey || event.key === null) {
    records = readHistory();
    renderHistory();
  }
});
$('#how').onclick = () => $('#guide').showModal();
$('#privacy').onclick = () => $('#policy').showModal();
$('#recent').onclick = () => {
  renderHistory();
  $('#history').showModal();
};
for (const modal of document.querySelectorAll('dialog')) {
  modal.querySelector('.close').onclick = () => modal.close();
  modal.onclick = event => {
    const { left, right, top, bottom } = modal.getBoundingClientRect();
    if (event.target === modal && (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom)) modal.close();
  };
}
edit();
