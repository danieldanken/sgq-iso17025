/* SGQIA 0.9.8.43 - agrupamento por colaborador e filtros locais e abertura de formularios existentes. */
(function () {
  'use strict';
  function init(){
    // Filtragem local (somente linhas ja autorizadas pelo servidor).
    var search=document.getElementById('sgq42-search');
    var filter=document.getElementById('sgq42-filter');
    if(search && filter){
      var cards=Array.prototype.slice.call(document.querySelectorAll('[data-sgq42-person]'));
      var sort=document.getElementById('sgq43-sort');
      var clear=document.getElementById('sgq43-clear');
      var list=document.getElementById('sgq42-person-list');
      var empty=document.getElementById('sgq42-no-results');
      var counter=document.getElementById('sgq42-count');
      function normalized(value){return (value||'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().trim()}
      function sortCards(){
        if(!list || !sort)return;
        var mode=sort.value;
        cards.slice().sort(function(a,b){
          var nameDiff=normalized(a.getAttribute('data-sgq43-name')).localeCompare(normalized(b.getAttribute('data-sgq43-name')),'pt-BR');
          if(mode==='name')return nameDiff;
          var key=mode==='actionable'?'data-sgq43-actions':'data-sgq42-follow-up';
          var diff=(Number(b.getAttribute(key))||0)-(Number(a.getAttribute(key))||0);
          return diff || nameDiff;
        }).forEach(function(card){list.appendChild(card)});
      }
      function apply(){
        var q=normalized(search.value),status=filter.value,shown=0,shownActivities=0;
        cards.forEach(function(card){
          var nameMatches=!!q && normalized(card.getAttribute('data-sgq42-person-text')).indexOf(q)>=0;
          var lines=Array.prototype.slice.call(card.querySelectorAll('[data-sgq42-activity]'));
          var hasAny=lines.length>0;
          var filtered=0;
          lines.forEach(function(line){
            var stage=line.getAttribute('data-sgq42-stage');
            var matchesText=!q || nameMatches || normalized(line.getAttribute('data-sgq42-activity-text')).indexOf(q)>=0;
            var matchesStatus=(status==='all'||
              status==='attention'&&stage!=='authorized'&&stage!=='inactive'||
              status==='actionable'&&line.getAttribute('data-sgq43-actionable')==='yes'||
              status===stage);
            var visible=matchesText&&matchesStatus&&status!=='unplanned';
            line.hidden=!visible;
            if(visible)filtered++;
          });
          var matchesUnplanned=status==='unplanned'&&!hasAny&&(!q||nameMatches);
          var matchesEmptyName=status==='all'&&!hasAny&&(!q||nameMatches);
          var matchesCard=filtered>0||matchesUnplanned||matchesEmptyName;
          card.hidden=!matchesCard;
          if(matchesCard){
            shown++;
            shownActivities+=filtered;
            // Pesquisa por atividade ou situação abre automaticamente o detalhamento.
            if(status!=='all'||q&&!nameMatches)card.open=true;
          }
          var message=card.querySelector('[data-sgq42-no-activity]');
          if(message)message.hidden=!(hasAny&&filtered===0);
        });
        if(empty){
          empty.hidden=!!shown||!cards.length;
          empty.textContent=status==='actionable' ?
            'Nenhuma ação disponível para seu perfil nesta seleção. Outras etapas podem depender de responsáveis designados.' :
            'Nenhum colaborador ou atividade corresponde à pesquisa. Tente outro termo ou filtro.';
        }
        if(counter)counter.textContent=shown+' colaborador(es) · '+shownActivities+' atividade(s) nesta seleção';
      }
      search.addEventListener('input',apply);
      filter.addEventListener('change',apply);
      if(sort)sort.addEventListener('change',function(){sortCards();apply()});
      if(clear)clear.addEventListener('click',function(){
        search.value='';filter.value='all';if(sort)sort.value='followup';
        sortCards();apply();search.focus();
      });
      var expand=document.getElementById('sgq42-expand-all');
      var collapse=document.getElementById('sgq42-collapse-all');
      if(expand)expand.addEventListener('click',function(){cards.forEach(function(card){if(!card.hidden)card.open=true})});
      if(collapse)collapse.addEventListener('click',function(){cards.forEach(function(card){card.open=false})});
      sortCards();apply();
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
