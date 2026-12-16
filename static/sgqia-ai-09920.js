'use strict';
if (!window.sgqiaAIInitialized) {
  window.sgqiaAIInitialized = true;
  const response = document.getElementById('ai-response');
  if(response) window.addEventListener('load',()=>{response.scrollIntoView({block:'start',behavior:'instant'});}, {once:true});
  document.querySelectorAll('.ai-copy').forEach(button => {
    button.addEventListener('click', async () => {
      const text = document.getElementById(button.dataset.copy);
      if (!text) return;
      try { await navigator.clipboard.writeText(text.textContent); button.textContent = 'Copiado'; }
      catch (_) { button.textContent = 'Selecione e copie o texto'; }
    });
  });
  document.querySelectorAll('form.ai-send').forEach(form => {
    form.addEventListener('submit', event => {
      if (form.dataset.sending) { event.preventDefault(); return; }
      form.dataset.sending = 'true';
      const button = form.querySelector('button[type="submit"], button');
      if (button) { button.disabled = true; button.textContent = 'Processando…'; }
      const status = form.querySelector('.ai-processing'); if(status) status.hidden = false;
    });
  });
  document.querySelectorAll('input[name="mode"][type="radio"]').forEach(radio=>radio.addEventListener('change',()=>{const accept=radio.form.querySelector('input[name="accept"]'); if(accept)accept.checked=false;}));
}
// Deliberate per-field assistance. No data is copied to or sent by the assistant automatically.
if (document.querySelector('[data-ai-nc], [data-ai-risk]')) {
  const mapping = {description:'nc_description', containment:'nc_containment',risk:'nc_scope',impact:'nc_result_impact',analysis:'nc_analysis',similar:'nc_similar',risk_update:'nc_risk_update',criteria:'nc_criteria',eff_method:'nc_effectiveness'};
  let pending = null;
  const topicFor=field=>{
    if(field.closest('[data-ai-nc]'))return mapping[field.name];
    const form=field.form, root=field.closest('[data-ai-risk]');
    const kind=form.querySelector('[name=kind]')?.value || root.dataset.aiRisk;
    const op=form.querySelector('[name=op]')?.value;
    if(field.name==='description')return kind==='opportunity'?'opportunity_description':'risk_description';
    if(field.name==='controls')return kind==='opportunity'?'opportunity_conditions':'risk_controls';
    if(field.name==='detail' && op==='review')return kind==='opportunity'?'opportunity_basis':'risk_basis';
    if(field.name==='impartiality' && op==='review')return 'risk_impartiality';
    if(field.name==='criteria' && ['action','action_edit'].includes(op))return 'risk_criteria';
  };
  document.querySelectorAll('[data-ai-nc] form.nc-form textarea, [data-ai-risk] form.nc-form textarea').forEach(field=>{
    if(!topicFor(field) || field.disabled || field.readOnly) return;
    const button=document.createElement('button');button.type='button';button.className='btn secondary small ai-field-help';button.textContent='✧ Auxílio da IA';
    button.addEventListener('click',()=>{
      const topic=topicFor(field); if(!topic)return;
      const popup=window.open('/ai/assist?topic='+encodeURIComponent(topic)+'&apply=true','sgqia-assistente-campo','popup,width=1100,height=850');
      if(!popup){alert('Permita a abertura da janela do assistente neste site.');return;}
      pending={popup,field,topic};popup.focus();
    });
    field.insertAdjacentElement('afterend',button);
  });
  window.addEventListener('message',event=>{
    if(!pending || event.origin!==location.origin || event.source!==pending.popup || !event.data || event.data.type!=='sgqia-ai-apply' || event.data.topic!==pending.topic || typeof event.data.text!=='string')return;
    const {field,popup}=pending;const text=event.data.text.trim();
    if(topicFor(field)!==pending.topic || !text || !field.isConnected || field.disabled || field.readOnly || (field.maxLength>=0 && text.length>field.maxLength)) {popup.postMessage({type:'sgqia-ai-result',ok:false},location.origin);return;}
    if(!confirm(field.value.trim()?'Substituir o texto atual por esta sugestão? Revise antes de salvar.':'Inserir a sugestão no campo? Revise antes de salvar.')){popup.postMessage({type:'sgqia-ai-result',ok:false},location.origin);return;}
    field.value=text;field.dispatchEvent(new Event('input',{bubbles:true}));field.focus();popup.postMessage({type:'sgqia-ai-result',ok:true},location.origin);window.focus();
  });
}
if (window.opener) {
  document.querySelectorAll('.ai-apply').forEach(button=>button.addEventListener('click',()=>{
    const text=document.getElementById(button.dataset.apply);const topic=document.querySelector('form.ai-send input[name="topic"]');
    if(!text || !topic)return;
    window.opener.postMessage({type:'sgqia-ai-apply',topic:topic.value,text:text.textContent},location.origin);
    button.textContent='Solicitado — confirme na ficha';
  }));
  window.addEventListener('message',event=>{if(event.origin===location.origin && event.source===window.opener && event.data?.type==='sgqia-ai-result'){alert(event.data.ok?'Sugestão inserida como rascunho. Revise e salve na ficha.':'Não foi possível aplicar. Você pode copiar o texto manualmente.');}});
}
