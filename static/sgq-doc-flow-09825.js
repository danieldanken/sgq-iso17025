/* Expande uma secao documental apenas quando o usuario escolhe a acao. */
document.addEventListener('click', function (event) {
  const link = event.target.closest('a[data-sgqd-open]');
  if (!link) return;
  const id = link.getAttribute('data-sgqd-open');
  if (!id || !/^[a-zA-Z][a-zA-Z0-9-]*$/.test(id)) return;
  const target = document.getElementById(id);
  if (!target) return;
  if (target.tagName.toLowerCase() === 'details') target.open = true;
  const anchor = target.closest('details');
  if (anchor) anchor.open = true;
  // Do not cancel default anchor navigation; it works with or without JS.
});

// Links recebidos do Meu SGQ também devem abrir a seção recolhida.
function sgqdOpenDeepLink() {
  const hash = decodeURIComponent(window.location.hash.slice(1));
  if (!/^[a-zA-Z][a-zA-Z0-9-]*$/.test(hash)) return;
  const target = document.getElementById(hash);
  if (!target) return;
  if (target.tagName.toLowerCase() === 'details') target.open = true;
  let parent = target.parentElement;
  while (parent) {
    if (parent.tagName.toLowerCase() === 'details') parent.open = true;
    parent = parent.parentElement;
  }
}
window.addEventListener('DOMContentLoaded', sgqdOpenDeepLink);
window.addEventListener('hashchange', sgqdOpenDeepLink);
