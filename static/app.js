/* ============================================================
   Recipe Annotator – Shared JavaScript
   ============================================================ */

function escHtml(str) {
  const div = document.createElement('div');
  div.textContent = String(str);
  return div.innerHTML;
}

function openModal(id) {
  document.getElementById(id).classList.add('active');
}

function closeModal(id) {
  document.getElementById(id).classList.remove('active');
}

// Close modals on overlay click
document.addEventListener('click', (e) => {
  if (e.target.classList.contains('modal-overlay')) {
    e.target.classList.remove('active');
  }
});

// Close modals on Escape
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    document.querySelectorAll('.modal-overlay.active').forEach(m => m.classList.remove('active'));
  }
});

// Toast notifications
function toast(msg, duration = 3000) {
  const container = document.getElementById('toasts');
  const el = document.createElement('div');
  el.className = 'toast';
  el.textContent = msg;
  container.appendChild(el);
  setTimeout(() => { el.remove(); }, duration);
}

// Import recipe from URL
async function doImport() {
  const url = document.getElementById('importUrl').value.trim();
  if (!url) { toast('Please enter a URL.'); return; }

  const btn = document.getElementById('importBtn');
  const status = document.getElementById('importStatus');
  btn.disabled = true;
  btn.textContent = 'Importing...';
  status.style.display = 'block';
  status.innerHTML = '<span style="color:var(--text-muted);">Fetching recipe data...</span>';

  try {
    const res = await fetch(window.APP_BASE + '/api/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url }),
    });
    const data = await res.json();

    if (!res.ok) {
      status.innerHTML = `<span style="color:#c0392b;">${escHtml(data.error)}</span>`;
      btn.disabled = false;
      btn.textContent = 'Import Recipe';
      return;
    }

    // Save the recipe
    const saveRes = await fetch(window.APP_BASE + '/api/recipes', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    });
    const saved = await saveRes.json();
    closeModal('importModal');
    document.getElementById('importUrl').value = '';
    status.style.display = 'none';
    toast('Recipe imported!');
    window.location.href = window.APP_BASE + `/recipe/${saved.id}`;
  } catch (err) {
    status.innerHTML = `<span style="color:#c0392b;">Error: ${escHtml(err.message)}</span>`;
  }

  btn.disabled = false;
  btn.textContent = 'Import Recipe';
}

// Manual add
async function doManualAdd() {
  const title = document.getElementById('manualTitle').value.trim();
  const ingredientsRaw = document.getElementById('manualIngredients').value.trim();
  const instructionsRaw = document.getElementById('manualInstructions').value.trim();

  if (!title) { toast('Please enter a title.'); return; }
  if (!ingredientsRaw) { toast('Please enter ingredients.'); return; }
  if (!instructionsRaw) { toast('Please enter instructions.'); return; }

  const ingredients = ingredientsRaw.split('\n').map(s => s.trim()).filter(Boolean);
  const instructions = instructionsRaw.split('\n').map(s => s.trim()).filter(Boolean);
  const tags = document.getElementById('manualTags').value.split(',').map(s => s.trim()).filter(Boolean);

  const data = {
    title,
    author: document.getElementById('manualAuthor').value.trim(),
    source_url: document.getElementById('manualSource').value.trim(),
    yield_amount: document.getElementById('manualYield').value.trim(),
    total_time: document.getElementById('manualTime').value.trim(),
    description: document.getElementById('manualDesc').value.trim(),
    image_url: '',
    ingredients,
    instructions,
    tags,
  };

  const res = await fetch(window.APP_BASE + '/api/recipes', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  const saved = await res.json();
  closeModal('manualModal');
  toast('Recipe added!');
  window.location.href = window.APP_BASE + `/recipe/${saved.id}`;
}

function openImportModal() {
  document.getElementById('importUrl').value = '';
  document.getElementById('importStatus').style.display = 'none';
  openModal('importModal');
}

function openManualModal() {
  document.getElementById('manualTitle').value = '';
  document.getElementById('manualAuthor').value = '';
  document.getElementById('manualSource').value = '';
  document.getElementById('manualYield').value = '';
  document.getElementById('manualTime').value = '';
  document.getElementById('manualDesc').value = '';
  document.getElementById('manualIngredients').value = '';
  document.getElementById('manualInstructions').value = '';
  document.getElementById('manualTags').value = '';
  openModal('manualModal');
}
