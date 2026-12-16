(()=>{
 const q=(s,el=document)=>el.querySelector(s), qa=(s,el=document)=>Array.from(el.querySelectorAll(s));
 const form=q('#cy40-qualification');
 if(form){
  const train=q('#cy40-train'), auto=q('#cy40-auto'), all=q('#cy40-all'), people=qa('.cy40-person',form), docs=q('#cy40-doc');
  const selected=()=>new Set(qa('[name=activity_ids]:checked',form).map(x=>x.value));
  function update(){const ids=selected();let trained=0,evals=0,authorized=0,pending=0;
   q('#cy40-training-fields').hidden=!train.checked;
   if(docs){q('#cy40-doc-wrap').hidden=!train.checked;docs.disabled=!train.checked;}
   for(const p of people){const chk=q('.cy40-person-check',p);const pairs=qa('.cy40-pair',p);const active=pairs.filter(x=>ids.has(x.dataset.aid));const eligible=ids.size>0&&(train.checked?active.every(x=>x.dataset.train==='1'):active.some(x=>x.dataset.evaluate==='1'));
    chk.disabled=!eligible;if(!eligible)chk.checked=false;
    let n=0,ok=0;const personResults=[];
    for(const pair of pairs){const s=q('.cy40-result',pair);const enabled=ids.has(pair.dataset.aid)&&chk.checked&&pair.dataset.evaluate==='1';pair.hidden=!ids.has(pair.dataset.aid);s.disabled=!enabled;if(!enabled)s.value='pending';if(enabled)personResults.push(s.value);if(s.value!=='pending'){n++;evals++;if(s.value==='demonstrated'){ok++;if(auto.checked&&pair.dataset.authorize==='1')authorized++;else pending++;}}}
    const general=q('.cy40-person-result',p);general.disabled=!chk.checked||!personResults.length;general.value=personResults.length&&personResults.every(v=>v===personResults[0])?personResults[0]:personResults.length?'mixed':'pending';
    if(chk.checked&&train.checked)trained++;
    q('.cy40-person-status',p).textContent=!eligible?'Fora do escopo':!chk.checked?'Não selecionado':n?`${ok}/${n} aptas`:'Não avaliado';
   }
   q('#cy40-eval-fields').hidden=!evals;q('#cy40-reason').hidden=!(auto.checked&&authorized>0);
   const t=q('[name=training_details]',form),inst=q('[name=instructor]',form),f=q('[name=findings]',form),reason=q('[name=reason]',form);t.required=inst.required=train.checked;t.minLength=12;inst.minLength=2;f.required=evals>0;f.minLength=15;reason.required=auto.checked&&authorized>0;reason.minLength=10;q('#cy40-summary').textContent=`${trained} participantes · ${evals} avaliações · ${authorized} a autorizar · ${pending} autorização(ões) pendente(s)`;
  }
  for(const p of people){q('.cy40-person-result',p).addEventListener('change',e=>{if(e.target.value==='mixed')return;for(const s of qa('.cy40-result',p))if(!s.disabled)s.value=e.target.value;update();});}
  form.addEventListener('change',update);all.addEventListener('change',()=>{for(const p of people){const x=q('.cy40-person-check',p);if(!x.disabled)x.checked=all.checked;}update();});
  q('#cy40-apply').addEventListener('click',()=>{for(const s of qa('.cy40-result',form))if(!s.disabled)s.value=q('#cy40-bulk').value;update();});
  form.addEventListener('submit',e=>{const ids=selected(),out=[];for(const p of people){if(!q('.cy40-person-check',p).checked)continue;const results={};for(const pair of qa('.cy40-pair',p))if(ids.has(pair.dataset.aid))results[pair.dataset.aid]=q('.cy40-result',pair).value;out.push({person_id:Number(p.dataset.person),results,notes:q('.cy40-individual',p).value,limits:q('.cy40-limits',p).value});}if(!ids.size||!out.length){e.preventDefault();q('#cy40-error').textContent='Selecione atividades e participantes.';return;}q('#cy40-rows').value=JSON.stringify(out);});update();
 }
 const ff=q('#cy40-followup');if(ff){const rows=qa('.cy40-follow-row',ff),filter=q('#cy40-filter');filter.addEventListener('change',()=>{for(const r of rows)r.hidden=filter.value!=='all'&&(filter.value==='due'?r.dataset.urgent!=='1':r.dataset.kind!==filter.value);});ff.addEventListener('submit',e=>{const selected=rows.filter(r=>q('.cy40-follow-check',r).checked).map(r=>({key:r.dataset.key,due:r.dataset.due,outcome:q('.cy40-follow-result',r).value}));if(!selected.length||selected.some(r=>!r.outcome)){e.preventDefault();q('#cy40-error').textContent='Selecione os acompanhamentos e informe seus resultados.';return;}q('#cy40-rows').value=JSON.stringify(selected);});}
})();
