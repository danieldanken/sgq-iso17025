/* SGQIA v0.9.8.26: comportamento de apresentacao, sem alteracao de formularios. */
(function(){
  'use strict';
  function ready(){
    var profile=document.querySelector('[data-sgqp-profile]');
    if(profile){
      var panes=Array.prototype.slice.call(profile.querySelectorAll('[data-sgqp-pane]'));
      var links=Array.prototype.slice.call(profile.querySelectorAll('[data-sgqp-target]'));
      var ids=panes.map(function(p){return p.id;});
      function activate(id,scroll){
        if(ids.indexOf(id)<0)return false;
        panes.forEach(function(p){p.hidden=p.id!==id;});
        links.forEach(function(a){
          if(a.getAttribute('data-sgqp-target')===id)a.setAttribute('aria-current','location');
          else a.removeAttribute('aria-current');
        });
        if(scroll){
          var target=document.getElementById(id);
          if(target)target.scrollIntoView({block:'start',behavior:'auto'});
        }
        return true;
      }
      function fromHash(){
        var raw=location.hash ? decodeURIComponent(location.hash.substring(1)):'';
        if(!raw){activate('atividades',false);return;}
        var element=document.getElementById(raw);
        if(!element){activate('atividades',false);return;}
        var pane=element.closest('[data-sgqp-pane]');
        if(!pane){activate('atividades',false);return;}
        activate(pane.id,false);
        var node=element;
        while(node&&node!==pane){if(node.tagName==='DETAILS')node.open=true;node=node.parentElement;}
        // Deep links from Meu SGQ must reveal their section before navigating.
        requestAnimationFrame(function(){element.scrollIntoView({block:'start'});});
      }
      links.forEach(function(a){a.addEventListener('click',function(e){
        var target=a.getAttribute('data-sgqp-target');
        if(!target||ids.indexOf(target)<0)return;
        e.preventDefault();
        if(location.hash.substring(1)===target){activate(target,true);}
        else{location.hash=target;}
      });});
      window.addEventListener('hashchange',fromHash);
      fromHash();
    }
    var search=document.querySelector('[data-sgqp-search]');
    if(search){
      var cards=Array.prototype.slice.call(document.querySelectorAll('[data-sgqp-person-card]'));
      var empty=document.querySelector('[data-sgqp-search-empty]');
      search.addEventListener('input',function(){
        var term=search.value.normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().trim();
        var visible=0;
        cards.forEach(function(card){
          var hay=card.textContent.normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase();
          var show=!term||hay.indexOf(term)!==-1;
          card.hidden=!show;
          if(show)visible++;
        });
        if(empty)empty.hidden=visible>0;
      });
    }
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',ready);
  else ready();
})();
