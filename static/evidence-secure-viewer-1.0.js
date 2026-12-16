(()=>{'use strict';const root=document.getElementById('secureviewer');if(!root)return;
const base=root.dataset.pageBase,count=Number(root.dataset.pageCount),pdf=root.dataset.isPdf==='1';
let page=1;const img=document.getElementById('secpage'),label=document.getElementById('seccounter'),
prev=document.getElementById('secprev'),next=document.getElementById('secnext'),res=document.getElementById('secresults');
function show(n){page=Math.max(1,Math.min(count,n));img.src=`${base}/page/${page}`;img.alt=`Página ${page} de ${count}`;
label.textContent=`Página ${page} de ${count}`;prev.disabled=page===1;next.disabled=page===count;}
prev.addEventListener('click',()=>show(page-1));next.addEventListener('click',()=>show(page+1));
if(pdf){document.getElementById('secsearch').addEventListener('submit',async ev=>{ev.preventDefault();
const q=document.getElementById('secquery').value.trim().slice(0,80);
if(q.length<2){res.textContent='Digite pelo menos duas letras.';return;}res.textContent='Pesquisando...';
try{const r=await fetch(`${base}/search?q=${encodeURIComponent(q)}`,{credentials:'same-origin',cache:'no-store'});
if(!r.ok)throw Error('Busca falhou');const data=await r.json();res.replaceChildren();
if(!data.pages.length){res.textContent='Nenhuma ocorrência localizada.';return;}
const info=document.createElement('span');info.textContent=`Encontrado em ${data.pages.length} página(s): `;res.append(info);
for(const n of data.pages.slice(0,30)){const btn=document.createElement('button');btn.type='button';
btn.className='btn small secondary';btn.textContent=String(n);btn.addEventListener('click',()=>show(n));res.append(btn);}show(data.pages[0]);
}catch(_){res.textContent='Não foi possível pesquisar agora.';}});}
})();
