const results = document.querySelector('.results');
const preview = document.querySelector('.preview');
const body = preview.querySelector('pre');
const note = document.querySelector('.copy-note');
let timer;

function showPreview(row) {
  const title = row.querySelector('.cell-title');
  preview.querySelector('h2').textContent = title.textContent;
  preview.querySelector('a').href = title.href;
  preview.querySelector('p').textContent = [2, 3, 4].map(i => row.cells[i].textContent).join(' · ');
  body.textContent = row.querySelector('template').content.textContent;
  preview.querySelector('output').textContent = '';
  preview.showModal();
  preview.scrollTop = 0;
}

async function copy(text) {
  const status = preview.open ? preview.querySelector('output') : note;
  if (window.promptCopy) return window.promptCopy(text, status);
  status.textContent = '复制失败，请在预览中选中正文手动复制';
}

results.querySelectorAll('.tools button').forEach(button => { button.hidden = false; });
results.addEventListener('click', event => {
  const row = event.target.closest('tbody tr');
  if (!row) return;
  if (event.target.matches('[data-copy]')) return copy(row.querySelector('template').content.textContent);
  if (event.target.matches('[data-preview], .cell-title') && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
    event.preventDefault();
    showPreview(row);
  }
});
preview.querySelector('[data-copy]').addEventListener('click', () => copy(body.textContent));
