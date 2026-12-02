'use strict';
const find = selector => document.querySelector(selector);
const all = selector => [...document.querySelectorAll(selector)];
const csrf = find('meta[name=csrf-token]').content;
const products = new Map(all('[data-product]').map(node => [node.dataset.product, node.dataset]));
const currency = value => new Intl.NumberFormat('en-IN', {style:'currency', currency:'INR', minimumFractionDigits:0}).format(value / 100);
const checkout = find('#checkout-form');
let cart;
try { cart = JSON.parse(localStorage.getItem('mit-bite-cart') || '{}'); } catch { cart = {}; }
if (!cart || typeof cart !== 'object' || Array.isArray(cart)) cart = {};
for (const [id, qty] of Object.entries(cart)) {
  if (!/^\d+$/.test(id) || !Number.isInteger(qty) || qty < 1 || qty > 20) delete cart[id];
}

function node(tag, text, cls) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

function updateCart() {
  localStorage.setItem('mit-bite-cart', JSON.stringify(cart));
  const entries = Object.entries(cart);
  const count = entries.reduce((sum, [,qty]) => sum + qty, 0);
  const total = entries.reduce((sum, [id,qty]) => sum + Number(products.get(id)?.price || 0) * qty, 0);
  all('[data-cart-count]').forEach(el => el.textContent = count);
  all('[data-cart-total]').forEach(el => el.textContent = currency(total));
  all('[data-mobile-cart]').forEach(el => el.hidden = !count);
  all('[data-cart-lines]').forEach(el => {
    el.replaceChildren();
    if (!count) el.append(node('p', 'Your cart is empty. Add food from the menu.', 'empty'));
    for (const [id,qty] of entries) {
      const product = products.get(id);
      const row = node('div','','cart-line');
      row.append(node('strong', product?.name || 'Archived item'), node('span',currency(qty * (product?.price || 0))));
      const ops = node('div','','cart-ops');
      for (const [label,change] of [['−',-1], [qty,null], ['+',1], ['Remove',-qty]]) {
        const button = node(change===null?'span':'button', label);
        if (change!==null) {
          button.type = 'button';
          button.disabled = change===1 && qty >= Math.min(20,Number(product?.stock || 0));
          button.setAttribute('aria-label',label+' '+(product?.name || 'item'));
          button.addEventListener('click', () => {
            if (qty+change) cart[id] = qty+change;
            else delete cart[id];
            updateCart();
          });
        }
        ops.append(button);
      }
      row.append(ops);
      if (!product || qty>Number(product.stock)) row.append(node('small','Unavailable quantity. Reduce or remove this item.'));
      el.append(row);
    }
  });
  if (checkout) refreshSlots();
}

all('[data-add]').forEach(button => button.addEventListener('click', () => {
  const id=button.dataset.add, input=button.closest('[data-food]').querySelector('[data-quantity]');
  if (!input.reportValidity()) return;
  const qty=(cart[id] || 0)+Number(input.value);
  const allowed=qty <= Math.min(20,Number(products.get(id).stock));
  if (allowed) { cart[id]=qty; updateCart(); }
  const message=allowed?'Added':'Quantity limit';
  button.textContent=message;
  find('#cart-feedback').textContent=products.get(id).name+' · '+message;
  setTimeout(()=>button.textContent='Add',1200);
}));

if (find('#filters')) {
  const cards=all('[data-food]');
  function filter() {
    const query=find('#food-search').value.trim().toLowerCase();
    const category=find('#food-category').value, sort=find('#food-sort').value;
    const ordered=sort?[...cards].sort((a,b)=>(a.dataset.price-b.dataset.price)*(sort==='asc'?1:-1)):cards;
    let count=0;
    for (const card of ordered) {
      const p=card.dataset;
      card.hidden=!(p.name+' '+p.description).toLowerCase().includes(query) ||
        Boolean(category && category!==p.category) || (find('#food-veg').checked && p.dietary==='Non-vegetarian');
      if (!card.hidden) count++;
      find('#menu-grid').append(card);
    }
    find('#no-food').hidden=Boolean(count);
    find('#food-count').textContent=count+' items';
  }
  find('#filters').addEventListener('input',filter);
  filter();
}

let slotVersion=0, submitting=false;
async function refreshSlots() {
  const version=++slotVersion, select=find('#pickup-slot'), submit=checkout.querySelector('[type=submit]');
  const previous=select.value;
  select.disabled=true; submit.disabled=true;
  const ids=Object.keys(cart);
  if (!ids.length || ids.some(id=>cart[id]>Number(products.get(id)?.stock || 0))) {
    select.replaceChildren(new Option('Update your cart to select a time',''));
    return;
  }
  try {
    const prep=Math.max(...ids.map(id=>Number(products.get(id).prep)));
    const response=await fetch('/api/slots?prep='+prep);
    if (!response.ok) throw new Error();
    const data=await response.json();
    if (version!==slotVersion) return;
    select.replaceChildren(new Option(data.slots.length?'Select pickup date and time':'No pickup slots available',''));
    data.slots.forEach(slot=>select.add(new Option(slot.label, slot.value)));
    if (data.slots.some(slot=>slot.value===previous)) select.value=previous;
    find('#pickup-note').textContent='Estimated preparation time: '+data.prep+' minutes.';
    select.disabled=!data.slots.length || submitting;
    submit.disabled=select.disabled;
  } catch { find('#pickup-note').textContent='Unable to load pickup times. Reload to retry.'; }
}

if (checkout) checkout.addEventListener('submit', async event=>{
  event.preventDefault();
  if (submitting) return;
  submitting=true;
  const submit=checkout.querySelector('[type=submit]'), error=find('#order-error');
  submit.disabled=true; error.hidden=true;
  const payload={...Object.fromEntries(new FormData(checkout)),items:cart,key:checkout.dataset.key};
  try {
    const response=await fetch('/api/orders',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},body:JSON.stringify(payload)});
    const result=await response.json();
    if (!response.ok) throw new Error(result.error);
    localStorage.removeItem('mit-bite-cart');
    location.assign(result.url);
  } catch (failure) {
    error.textContent=failure.message+' Your cart has been kept.';
    error.hidden=false; submitting=false; refreshSlots();
  }
});

find('[data-print]')?.addEventListener('click',()=>window.print());
const tracking=find('[data-track]');
if (tracking) setInterval(async()=>{
  try {
    const response=await fetch(tracking.dataset.track,{cache:'no-store'});
    if (!response.ok) throw new Error();
    const data=await response.json();
    const status={Placed:'Order Placed', Ready:'Ready for Pickup'}[data.status] || data.status;
    if (find('#track-status').textContent.trim()!==status) location.reload();
    find('#poll-error').hidden=true;
  } catch { find('#poll-error').hidden=false; }
},4000);
if (find('#kitchen-board')) setInterval(()=>{
  if (!document.hidden && document.activeElement===document.body) location.reload();
},15000);
updateCart();
window.addEventListener('pageshow',event=>{if(event.persisted) location.reload();});
