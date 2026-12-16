/* SGQIA — aprimoramento progressivo. Sem JS, formulários completos permanecem visíveis. */
(function(){
  function init(){
    document.querySelectorAll('[data-sgqf-wizard]').forEach(function(form){
      var steps=Array.from(form.querySelectorAll('[data-sgqf-step]'));
      var indicators=Array.from(form.querySelectorAll('[data-sgqf-indicator]'));
      var at=0;
      if (!steps.length) return;
      function draw(){
        steps.forEach(function(el,i){el.hidden=i!==at;});
        indicators.forEach(function(el,i){el.classList.toggle('is-active',i===at);el.classList.toggle('is-done',i<at)});
      }
      function checked(){return form.querySelectorAll('input[type="checkbox"]:checked').length;}
      function validate(){
        var error=steps[at].querySelector('[data-sgqf-error]');
        if (error) error.hidden=true;
        if (form.dataset.sgqfWizard==='create' && at===0){
          var name=form.querySelector('[name="name"]');
          if(name && !name.reportValidity()) return false;
        }
        if ((form.dataset.sgqfWizard==='create' && at===1) || (form.dataset.sgqfWizard==='apply' && at===0)) {
          if(checked()===0){if(error)error.hidden=false;return false;}
        }
        return true;
      }
      function updateSummary(){
        var el=form.querySelector('[data-sgqf-summary-count]');
        if(el) el.textContent=checked()+' '+(form.dataset.sgqfWizard==='create'?'atividade(s) selecionada(s)':'colaborador(es) selecionado(s)');
        var label=form.querySelector('[data-sgqf-summary-name]');
        var name=form.querySelector('[name="name"]');
        if(label&&name)label.textContent=name.value.trim();
      }
      form.querySelectorAll('[data-sgqf-next]').forEach(function(btn){btn.addEventListener('click',function(){if(validate() && at<steps.length-1){at++;updateSummary();draw();}})});
      form.querySelectorAll('[data-sgqf-prev]').forEach(function(btn){btn.addEventListener('click',function(){at=Math.max(0,at-1);draw();})});
      form.addEventListener('submit',function(event){if(!checked()){event.preventDefault();at=form.dataset.sgqfWizard==='create'?1:0;draw();var err=steps[at].querySelector('[data-sgqf-error]');if(err)err.hidden=false;return;}if(form.dataset.sgqfWizard==='apply' && !window.confirm('Confirmar vínculos de planejamento? Não serão concedidas autorizações técnicas.'))event.preventDefault();});
      draw();
    });
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);else init();
})();
