/* SGQIA v0.9.8.44 — melhora exclusivamente a seleção/apresentação das atividades. */
(function(){
  'use strict';
  function init(){
    var region=document.getElementById('sgq44-activities');
    if(!region)return;
    var cards=Array.prototype.slice.call(region.querySelectorAll('[data-sgq44-activity]'));
    var search=document.getElementById('sgq44-search');
    var count=document.getElementById('sgq44-count');
    var empty=document.getElementById('sgq44-empty-filter');
    function normal(s){return (s||'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().trim()}
    function findCard(id){return cards.find(function(c){return c.getAttribute('data-sgq44-activity')===String(id)})}
    function apply(){
      var term=normal(search ? search.value : ''), n=0;
      cards.forEach(function(c){var show=!term||normal(c.getAttribute('data-sgq44-search')).indexOf(term)>=0;c.hidden=!show;if(show)n++});
      if(empty)empty.hidden=n!==0||!cards.length;
      if(count)count.textContent=n+' atividade(s) encontrada(s)';
    }
    if(search)search.addEventListener('input',apply);
    // Usa somente o ID que ja consta entre as atividades autorizadas pelo servidor.
    // Nunca envia requisicoes nem modifica permissoes de acesso.
    var params=new URLSearchParams(window.location.search);
    var activityId=params.get('atividade');
    var card=activityId ? findCard(activityId) : null;
    if(card){
      cards.forEach(function(c){c.open=(c===card)});
      // Vinda do painel: selecionar a atividade em formularios pertinentes.
      var paneName=location.hash ? decodeURIComponent(location.hash.substring(1)) : '';
      var pane=document.getElementById(paneName);
      var area=document.getElementById('sgq41-workarea');
      if(pane&&area&&area.contains(pane)){
        area.open=true;
        pane.querySelectorAll('select[name="activity_id"]').forEach(function(sel){
          if(Array.prototype.some.call(sel.options,function(opt){return opt.value===activityId}))sel.value=activityId;
        });
        var action=paneName==='avaliacoes' ? '/evaluations' : paneName==='treinamentos' ? '/trainings' : null;
        if(action)pane.querySelectorAll('details').forEach(function(d){
          if(d.querySelector('form[action$="'+action+'"]'))d.open=true;
        });
      }else{
        // No acesso direto a ficha, revelar a atividade, sem abrir formularios.
        requestAnimationFrame(function(){card.scrollIntoView({block:'nearest'})});
      }
    }
    cards.forEach(function(c){
      c.addEventListener('toggle',function(){
        if(!c.open)return;
        // Um conjunto de informacoes aberto por vez reduz a poluicao visual.
        cards.forEach(function(other){if(other!==c)other.open=false});
      });
    });
    apply();
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);
  else init();
})();
