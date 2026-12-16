/* SGQIA 0.9.8.41 - filtros locais e abertura de formularios existentes. */
(function () {
  'use strict';
  function init(){
    var search=document.getElementById('sgq41-search');
    var filter=document.getElementById('sgq41-filter');
    if(search && filter){
      var rows=Array.prototype.slice.call(document.querySelectorAll('[data-sgq41-row]'));
      var empty=document.getElementById('sgq41-no-results');
      function normalized(value){return (value||'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().trim()}
      function apply(){var q=normalized(search.value),status=filter.value,n=0;
        rows.forEach(function(r){var ok=(!q||normalized(r.getAttribute('data-sgq41-text')).indexOf(q)>=0)&&(status==='all'||r.getAttribute('data-sgq41-stage')===status);r.hidden=!ok;if(ok)n++});
        if(empty)empty.hidden=!!n||!rows.length;
      }
      search.addEventListener('input',apply);filter.addEventListener('change',apply);
    }
    var workarea=document.getElementById('sgq41-workarea');
    if(workarea){
      function reveal(){
        var target=location.hash ? document.getElementById(decodeURIComponent(location.hash.slice(1))):null;
        if(target && workarea.contains(target)){workarea.open=true;}
      }
      document.querySelectorAll('[data-sgq41-open-workarea]').forEach(function(link){
        link.addEventListener('click',function(){
          workarea.open=true;
          var id=link.getAttribute('data-sgq41-activity');
          if(!id)return;
          var pane=document.getElementById((link.getAttribute('href')||'').slice(1));
          if(!pane)return;
          var fields=pane.querySelectorAll('select[name="activity_id"]');
          fields.forEach(function(select){
            var exists=Array.prototype.some.call(select.options,function(op){return op.value===id});
            if(exists)select.value=id;
          });
          var step=link.getAttribute('data-sgq41-step');
          var targetAction=(step==='evaluation' ? '/evaluations' :
                           (step==='preparation'||step==='development') ? '/trainings' : null);
          if(targetAction){
            pane.querySelectorAll('details').forEach(function(box){
              var form=box.querySelector('form[action$="'+targetAction+'"]');
              if(form){box.open=true;}
            });
          }
        });
      });
      window.addEventListener('hashchange',reveal);
      reveal();
      // Espera a navegacao automatica do modulo antigo selecionar a aba.
      if(location.hash)requestAnimationFrame(reveal);
    }
    var add=document.getElementById('sgq-add-person');
    if(add && location.hash==='#sgq-add-person'){
      var parent=add.closest('details');if(parent)parent.open=true;
      requestAnimationFrame(function(){add.scrollIntoView({block:'start'})});
    }
    var rosterSearch=document.getElementById('sgqp-team-search');
    if(rosterSearch){
      var roster=rosterSearch.closest('details');
      if(roster && rosterSearch===document.activeElement)roster.open=true;
    }
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);
  else init();
})();
