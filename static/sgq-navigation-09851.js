/* SGQIA 0.9.8.51: histórico da navegação dentro do laboratório, sem enviar URLs a terceiros. */
(function () {
  'use strict';
  const key = 'sgqia:nav:v1';
  const here = location.pathname + location.search;
  function internal(url) {
    try { const u = new URL(url,location.href); return u.origin===location.origin && /^https?:$/.test(u.protocol) ? u.pathname+u.search+u.hash : null; }
    catch (_) { return null; }
  }
  let stack = [];
  try { const stored=JSON.parse(sessionStorage.getItem(key)||'[]'); if(Array.isArray(stored)) stack=stored.filter(x=>typeof x==='string'&&x[0]==='/' && !x.startsWith('//') && internal(x)!==null).slice(-30); } catch(_) {}
  let from= document.referrer ? internal(document.referrer) : null;
  if (!stack.length && from && from!==here) stack=[from];
  if (stack[stack.length-1]!==here) stack.push(here);
  if (stack.length>30) stack=stack.slice(-30);
  try { sessionStorage.setItem(key,JSON.stringify(stack)); } catch(_) {}
  function eligible(a) {
    if (a.hasAttribute('data-sgq-no-back')) return false;
    if (a.hasAttribute('data-sgq-back')) return true;
    if (a.classList.contains('sgq-context-home')) return true;
    const label=(a.textContent||'').replace(/\s+/g,' ').trim();
    if (/^Voltar (aos? disponíveis|aos? modelos|à equipe ativa|ao início)/i.test(label)) return false;
    return /^←\s*(Voltar\b|Consultar registros\b|Inventário\b|Painel (?:da|de|do)\b)/i.test(label) || /^Voltar à consulta\b/i.test(label);
  }
  document.querySelectorAll('a[href]').forEach(function(a){
    if(!eligible(a) || !internal(a.href) || a.target==='_blank') return;
    a.setAttribute('data-sgq-back','');
    a.addEventListener('click',function(event){
      if(event.defaultPrevented || event.button!==0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      const fallback=internal(a.href);
      let dest=null;
      const curr=location.pathname+location.search;
      if(stack.length && stack[stack.length-1]!==curr) stack.push(curr);
      if(stack.length>1) {stack.pop();dest=stack[stack.length-1];}
      else if(from && from!==curr) dest=from;
      if(!dest || dest===curr) dest=fallback;
      dest=dest && internal(dest);
      if(!dest || dest===curr) return;
      event.preventDefault();
      try { sessionStorage.setItem(key,JSON.stringify(stack)); } catch(_) {}
      location.replace(dest);
    });
  });
})();
