/* SGQIA acabamento final: atalho opcional de retorno ao topo.
   Nao le dados de formularios, nao altera rotas, nao envia requisicoes. */
(function () {
  'use strict';
  function init() {
    if (!document.querySelector('.platform-content, .owner-content')) return;
    if (document.querySelector('.sgqf-top-button')) return;
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'sgqf-top-button';
    btn.hidden = true;
    btn.setAttribute('aria-label', 'Voltar ao topo da página');
    btn.innerHTML = '<span aria-hidden="true">↑</span><span class="sgqf-top-label"> Voltar ao topo</span>';
    document.body.appendChild(btn);
    btn.addEventListener('click', function () {
      var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      window.scrollTo({top: 0, behavior: reduce ? 'auto' : 'smooth'});
    });
    var pending = false;
    function update() {
      pending = false;
      btn.hidden = window.scrollY < 650;
    }
    window.addEventListener('scroll', function () {
      if (!pending) {
        pending = true;
        window.requestAnimationFrame(update);
      }
    }, {passive:true});
    update();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
