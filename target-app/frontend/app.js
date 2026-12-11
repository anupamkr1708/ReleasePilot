import { displayAmount } from './price.js';
import { DESKS } from './variants.js';

const form = document.querySelector('form');
const tier = document.querySelector('select');
const button = document.querySelector('button');
const result = document.querySelector('#result');
const params = new URLSearchParams(location.search);
const variant = params.get('ui');
const KEY = /^[A-Za-z0-9_-]{16,64}$/;

// Idempotency key policy. A caller that owns the journey (the QA runner) supplies
// ?rid=KEY and it is reused for every submission on this page load, so a repeated
// click is the same logical request. Without it the page mints its own key: it is
// kept while an outcome is unknown or the server failed (5xx) and for the same
// customer, and dropped once the server gave a definite 2xx/4xx answer, so the next
// request is a new one.
const urlKey = KEY.test(params.get('rid') || '') ? params.get('rid') : null;
let pending = null;
function freshKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}
function keyFor(customer) {
  if (urlKey) return urlKey;
  if (!pending || pending.customer !== customer) pending = { customer, key: freshKey() };
  return pending.key;
}
function settle() { pending = null; }

if (variant === 'wording') {
  button.textContent = 'Calculate price';
  document.querySelector('label').textContent = 'Account category';
}
if (variant === 'layout') {
  tier.insertBefore(tier.options[2], tier.options[1]);
  form.prepend(button);
}

async function preview() {
  const customer = tier.value;
  if (!customer) return;
  result.textContent = 'Request pending';
  try {
    const response = await fetch('/api/estimate?customer=' + encodeURIComponent(customer));
    if (!response.ok) {
      result.textContent = `Estimate failed | ${customer} | HTTP ${response.status}`;
      return;
    }
    const estimate = await response.json();
    result.textContent = `Estimate | ${estimate.customer} | INR ${displayAmount(estimate)} | HTTP ${response.status}`;
  } catch {
    result.textContent = 'Estimate outcome unknown';
  }
}

const desk = variant ? DESKS[variant] : null;
if (variant && variant !== 'wording' && variant !== 'layout' && !desk) {
  // An unknown variant must not silently behave like the default page.
  form.hidden = true;
  result.textContent = 'Unsupported page variant';
} else if (desk) {
  document.querySelector('label').textContent = desk.tier;
  button.textContent = desk.final;
  const previewButton = document.createElement('button');
  previewButton.type = 'button';
  previewButton.textContent = desk.preview;
  previewButton.addEventListener('click', preview);
  const parts = { preview: previewButton, final: button };
  for (const name of desk.order) form.append(parts[name]);
  if (desk.note) {
    const note = document.createElement('p');
    note.textContent = desk.note;
    form.after(note);
  }
}

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (button.disabled) return;
  button.disabled = true;
  const customer = tier.value;
  result.textContent = 'Request pending';
  try {
    const response = await fetch('/api/quotes', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': keyFor(customer) },
      body: JSON.stringify({ customer }),
    });
    if (!response.ok) {
      result.textContent = `Request failed | ${customer} | HTTP ${response.status}`;
      if (response.status < 500) settle();
      return;
    }
    const quote = await response.json();
    result.textContent = `Quote ${quote.id} | ${quote.customer} | INR ${displayAmount(quote)} | HTTP ${response.status}`;
    settle();
  } catch {
    result.textContent = 'Request outcome unknown';
  } finally {
    button.disabled = false;
  }
});
