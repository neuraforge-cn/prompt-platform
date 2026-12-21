const note = document.querySelector('.copy-note') || Object.assign(document.body.appendChild(document.createElement('output')), { className: 'copy-note', role: 'status' });
let timer;

async function copyText(text, status = note) {
  clearTimeout(timer);
  note.textContent = '';
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const field = document.createElement('textarea');
      const focus = document.activeElement;
      field.style.cssText = 'position:fixed;opacity:0';
      field.value = text;
      document.body.append(field);
      try {
        field.select();
        if (!document.execCommand('copy')) throw new Error('copy');
      } finally {
        field.remove();
        focus?.focus();
      }
    }
    status.textContent = '已复制正文';
  } catch {
    status.textContent = '复制失败，请手动选中正文复制';
  }
  timer = setTimeout(() => { status.textContent = ''; }, 3000);
}

document.querySelectorAll('[data-copy-from]').forEach(button => {
  button.hidden = false;
  button.addEventListener('click', () => {
    const source = document.querySelector(button.dataset.copyFrom);
    copyText(source?.textContent || '', button.parentElement.querySelector('output') || note);
  });
});

document.documentElement.classList.add('js-ready');
const tabs = document.querySelector('.tabs');
if (tabs) {
  const buttons = [...tabs.querySelectorAll('[data-tab]')];
  const panels = [...document.querySelectorAll('[data-panel]')];
  const show = name => {
    buttons.forEach(button => button.setAttribute('aria-selected', button.dataset.tab === name));
    panels.forEach(panel => { panel.hidden = panel.dataset.panel !== name; });
    history.replaceState(null, '', '#' + name);
  };
  tabs.addEventListener('click', event => {
    const button = event.target.closest('[data-tab]');
    if (button) show(button.dataset.tab);
  });
  show(location.hash.slice(1) || buttons[0].dataset.tab);
}

document.querySelectorAll('[data-count]').forEach(field => {
  const output = document.querySelector(field.dataset.count);
  const update = () => { output.textContent = field.value.length + ' 字'; };
  field.addEventListener('input', update);
  update();
});

const editor = document.querySelector('[data-unsaved]');
if (editor) {
  let dirty = false;
  editor.addEventListener('input', () => { dirty = true; });
  editor.addEventListener('submit', () => { dirty = false; });
  addEventListener('beforeunload', event => {
    if (!dirty) return;
    event.preventDefault();
    event.returnValue = '';
  });
}

const search = document.querySelector('[data-filter-rows]');
if (search) {
  search.addEventListener('input', () => {
    const q = search.value.trim().toLowerCase();
    document.querySelectorAll(search.dataset.filterRows).forEach(row => {
      const text = [...row.cells].slice(0, 2).map(cell => cell.textContent).join(" ").toLowerCase();
      row.hidden = Boolean(q) && !text.includes(q);
    });
  });
}

document.querySelectorAll('form[data-busy]').forEach(form => {
  form.addEventListener('submit', () => {
    const button = form.querySelector('button[type=submit]');
    if (!button || button.disabled) return;
    button.disabled = true;
    button.textContent = form.dataset.busy;
  });
});

window.promptCopy = copyText;
